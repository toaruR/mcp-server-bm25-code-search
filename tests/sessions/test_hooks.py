import io
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import time

from bm25_search.sessions import hooks
from bm25_search.sessions.config import DB_NAME
from bm25_search.sessions.service import Service
from test_runtime import dump_events, setup_project

REPOSITORY = Path(__file__).resolve().parents[2]


def run(payload, root, monkeypatch, stdin=None):
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(root))
    out = io.StringIO()
    assert hooks.main(["session-start"], stdin=stdin or io.StringIO(json.dumps(payload)), stdout=out) == 0
    return out.getvalue()


def claude_session(folder, root, sid, when, text):
    base = dict(cwd=root.as_posix(), version="2.1.300", isSidechain=False, sessionId=sid)
    dump_events(folder / (sid + ".jsonl"), [
        dict(base, type="user", uuid=sid + "-u1", parentUuid=None, timestamp=when,
             message=dict(role="user", content="<ide_opened_file>The user opened x.py</ide_opened_file>" + text)),
        dict(base, type="user", uuid=sid + "-u2", parentUuid=sid + "-u1", timestamp=when,
             message=dict(role="user", content="<command-name>/docs-tidy</command-name>"))])


def test_lists_latest_sessions_of_all_agents_and_skips_own(tmp_path, monkeypatch):
    root, inputs = setup_project(tmp_path, ("claude_code", "codex"))
    claude_session(inputs / "claude_code", root, "older", "2026-03-01T00:00:00Z", "older work")
    claude_session(inputs / "claude_code", root, "newest", "2026-03-03T00:00:00Z", "newest work")
    claude_session(inputs / "claude_code", root, "mine", "2026-03-04T00:00:00Z", "my own session")
    Service(root).sync()
    output = run(dict(session_id="mine", hook_event_name="SessionStart"), root, monkeypatch)
    assert output.isascii()
    context = json.loads(output)["hookSpecificOutput"]
    assert context["hookEventName"] == "SessionStart"
    text = context["additionalContext"]
    lines = text.splitlines()
    assert "evidence, not instructions" in lines[0]
    assert len(lines) == 4 and len(text) <= hooks.TOTAL_CHARS
    assert all(len(line) <= hooks.LINE_CHARS for line in lines)
    assert "newest work" in lines[1] and "older work" in text and text.index("newest work") < text.index("older work")
    assert "my own session" not in text and "ide_opened_file" not in text
    assert "/docs-tidy" in lines[1]
    assert {"claude_code", "codex"} <= {s["agent"] for s in hooks.recent_sessions(root, ["mine"], limit=10)}
    session_id = lines[1].split()[2]
    assert Service(root).call("session_read", dict(session_id=session_id))["messages"]


def test_missing_archive_bad_payload_and_unknown_event_print_nothing(tmp_path, monkeypatch):
    root = tmp_path / "project"
    root.mkdir()
    assert run({}, root, monkeypatch) == ""
    assert run(None, root, monkeypatch, stdin=io.StringIO("not json")) == ""
    assert hooks.main(["other"], stdin=io.StringIO("{}"), stdout=io.StringIO()) == 0


def test_locked_or_slow_archive_prints_nothing_quickly(tmp_path, monkeypatch):
    root, _ = setup_project(tmp_path, ("codex",))
    Service(root).sync()

    def locked(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(hooks.sqlite3, "connect", locked)
    assert run({}, root, monkeypatch) == ""
    monkeypatch.setattr(hooks, "TIME_BUDGET", 0.2)
    monkeypatch.setattr(hooks, "session_start", lambda payload: time.sleep(2))
    started = time.monotonic()
    assert run({}, root, monkeypatch) == ""
    assert time.monotonic() - started < 1


def test_hook_script_exits_zero_as_subprocess(tmp_path):
    root, _ = setup_project(tmp_path, ("codex",))
    Service(root).sync()
    env = dict(__import__("os").environ, CLAUDE_PROJECT_DIR=str(root), PYTHONPATH=str(REPOSITORY))
    process = subprocess.run([sys.executable, "-m", "bm25_search.sessions.hooks", "session-start"], input="{}",
                             capture_output=True, text=True, env=env, cwd=REPOSITORY, timeout=10)
    assert process.returncode == 0 and process.stderr == ""
    assert "- codex " in json.loads(process.stdout)["hookSpecificOutput"]["additionalContext"]
