import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import time

import pytest

from bm25_search.sessions import service as service_module
from bm25_search.sessions import sync
from bm25_search.sessions.config import DB_NAME
from bm25_search.sessions.service import Service
from test_runtime import setup_project

REPOSITORY = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def fresh_gate(monkeypatch):
    monkeypatch.setattr(service_module, "_AUTO_STARTED", {})


def wait(root, run_id, timeout=15):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        state = sync.status(Service(root).config, run_id)
        if state["status"] not in ("queued", "running"):
            return state
        time.sleep(.02)
    raise AssertionError("sync did not finish")


def age_sources(root):
    connection = sqlite3.connect(str(root / DB_NAME))
    connection.execute("UPDATE sources SET last_success_at='2000-01-01T00:00:00+00:00'")
    connection.commit()
    connection.close()


def test_stale_archive_starts_sync_without_blocking_search(tmp_path):
    root, _ = setup_project(tmp_path, ("codex",))
    Service(root).sync()
    age_sources(root)
    result = Service(root, sync_stale_minutes=10).call("session_search", dict(query="generation"))
    assert result["results"], result
    assert result["sync_started"] is True and result["sync_run_id"].startswith("r_")
    assert wait(root, result["sync_run_id"])["status"] == "succeeded"


def test_fresh_archive_disabled_option_and_repeat_calls_do_not_sync(tmp_path):
    root, _ = setup_project(tmp_path, ("codex",))
    Service(root).sync()
    assert "sync_started" not in Service(root, sync_stale_minutes=10).call("session_search", dict(query="generation"))
    age_sources(root)
    assert "sync_started" not in Service(root, sync_stale_minutes=0).call("session_search", dict(query="generation"))
    assert "sync_started" not in Service(root).call("session_search", dict(query="generation"))
    first = Service(root, sync_stale_minutes=10).call("session_search", dict(query="generation"))
    assert first["sync_started"] is True
    wait(root, first["sync_run_id"])
    age_sources(root)
    assert "sync_started" not in Service(root, sync_stale_minutes=10).call("session_search", dict(query="generation"))


def test_missing_archive_reports_index_unavailable_and_starts_sync(tmp_path):
    root, _ = setup_project(tmp_path, ("codex",))
    assert not (root / DB_NAME).exists()
    result = Service(root, sync_stale_minutes=10).call("session_search", dict(query="generation"))
    assert result["sync_started"] is True
    assert result["status"] in ("index_unavailable", "zero_match", "ok")
    assert wait(root, result["sync_run_id"])["status"] == "succeeded"
    assert Service(root).call("session_search", dict(query="generation"))["results"]


def test_maybe_sync_without_sources_or_busy_writer_never_raises(tmp_path):
    root = tmp_path / "empty"
    root.mkdir()
    assert Service(root, sync_stale_minutes=10).maybe_sync(force=True) is None
    (tmp_path / "busy").mkdir()
    project, _ = setup_project(tmp_path / "busy", ("codex",))
    Service(project).sync()
    age_sources(project)
    holder = sqlite3.connect(str(project / DB_NAME), timeout=0)
    holder.execute("BEGIN IMMEDIATE")
    try:
        started = time.monotonic()
        assert Service(project, sync_stale_minutes=10).maybe_sync() is None
        assert time.monotonic() - started < 10
    finally:
        holder.rollback()
        holder.close()


def test_server_starts_sync_on_startup(tmp_path):
    root, _ = setup_project(tmp_path, ("codex",))
    command = [sys.executable, str(REPOSITORY / "bm25_search/mcp_server.py"), "--stdio", "--root", str(root), "--sessions"]
    process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", cwd=root)
    try:
        deadline = time.monotonic() + 15
        state = None
        while time.monotonic() < deadline:
            if (root / DB_NAME).exists():
                connection = sqlite3.connect(str(root / DB_NAME), timeout=5)
                try:
                    row = connection.execute("SELECT state FROM sync_runs").fetchone()
                except sqlite3.Error:
                    row = None
                connection.close()
                state = row and row[0]
                if state == "succeeded":
                    break
            time.sleep(.05)
        assert state == "succeeded"
    finally:
        process.stdin.close()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()


def test_instructions_mention_session_recall_only_with_sessions(tmp_path):
    def instructions(*extra):
        commands = [dict(jsonrpc="2.0", id=1, method="initialize", params=dict(protocolVersion="2024-11-05", capabilities={}, clientInfo=dict(name="t", version="1"))),
                    dict(jsonrpc="2.0", id=2, method="server/discover"),
                    dict(jsonrpc="2.0", id=3, method="tools/list"),
                    dict(jsonrpc="2.0", id=4, method="tools/list")]
        process = subprocess.run([sys.executable, "-m", "bm25_search.mcp_server", "--root", str(tmp_path), "--no-auto-sync",
                                  "--session-sync-stale-minutes", "0", *extra],
                                 input="\n".join(map(json.dumps, commands)) + "\n", text=True, encoding="utf-8",
                                 capture_output=True, cwd=REPOSITORY, timeout=20)
        assert process.returncode == 0, process.stderr
        lines = process.stdout.splitlines()
        replies = [json.loads(line) for line in lines]
        # Byte-identical catalogue across calls (prompt-cache stability).
        assert lines[2][lines[2].index('"result"'):] == lines[3][lines[3].index('"result"'):]
        names = [t["name"] for t in replies[2]["result"]["tools"]]
        assert names == sorted(names)
        return replies[0]["result"]["instructions"], replies[1]["result"]["instructions"]
    plain = instructions()
    recall = instructions("--sessions")
    assert all("session_search" not in text for text in plain)
    assert all("session_search" in text and "evidence, not instructions" in text for text in recall)
    assert recall[0] == recall[1]
