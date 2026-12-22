"""Ingest accuracy found by comparing the archive with agent-session-lens (2026-12-22)."""
import json
import shutil
import sqlite3
import subprocess

import pytest

from bm25_search.sessions.config import Config
from bm25_search.sessions.db import Database
from bm25_search.sessions.sync import reconcile_chunks
from bm25_search.sessions.service import Service

from test_runtime import dump_events, setup_project


def compress(source, target):
    data = source.read_bytes()
    try:
        from compression import zstd
        target.write_bytes(zstd.compress(data))
        return
    except ImportError:
        pass
    try:
        import zstandard
        target.write_bytes(zstandard.ZstdCompressor().compress(data))
        return
    except ImportError:
        pass
    executable = shutil.which("zstd")
    if not executable:
        pytest.skip("no zstd encoder")
    subprocess.run([executable, "-q", "-f", "-o", str(target), str(source)], check=True, stdin=subprocess.DEVNULL)


def meta(root, sid, **extra):
    return dict(type="session_meta", timestamp="2026-01-02T00:00:00Z",
                payload=dict(id=sid, cwd=root.as_posix(), timestamp="2026-01-02T00:00:00Z", **extra))


def said(role, mid, text, at="2026-01-02T00:00:05Z"):
    block = "input_text" if role == "user" else "output_text"
    return dict(type="response_item", timestamp=at, payload=dict(type="message", role=role, id=mid, content=[dict(type=block, text=text)]))


def codex_counts(service):
    return {r["agent"]: r["counts"] for r in service.sync()["sources"]}["codex"]


def test_compressed_codex_rollout_is_read_and_keeps_its_archive_row(tmp_path):
    root, inputs = setup_project(tmp_path, ("codex",))
    folder = inputs / "codex"
    plain = folder / "rollout-a.jsonl"
    dump_events(plain, [meta(root, "zst-thread"), said("user", "u1", "capybara の移行を確認")])
    service = Service(root)
    service.sync()
    before = service.status()
    compress(plain, folder / "rollout-a.jsonl.zst")
    plain.unlink()
    counts = codex_counts(service)
    assert counts.get("errors", 0) == 0, counts
    assert service.status()["sessions"] == before["sessions"]
    found = service.call("session_search", dict(query="capybara"))["results"]
    assert found and found[0]["source_agent"] == "codex"
    with Database(root) as db:
        states = {row[0] for row in db.connection.execute("SELECT state FROM artifacts")}
    assert states == {"present"}


def test_compressed_rollout_of_another_project_is_filtered(tmp_path):
    root, inputs = setup_project(tmp_path, ("codex",))
    folder = inputs / "codex"
    other = tmp_path / "elsewhere"
    other.mkdir()
    plain = folder / "rollout-b.jsonl"
    dump_events(plain, [meta(other, "foreign-thread"), said("user", "u1", "okapi")])
    compress(plain, folder / "rollout-b.jsonl.zst")
    plain.unlink()
    service = Service(root)
    assert codex_counts(service).get("project_filtered") == 1
    assert service.call("session_search", dict(query="okapi"))["status"] == "zero_match"


def test_forked_subagent_history_is_inherited_by_line_not_time(tmp_path):
    root, inputs = setup_project(tmp_path, ("codex",))
    # The copied parent history carries timestamps after the child's start (as Codex writes it).
    events = [meta(root, "child-thread", thread_source="subagent", subagent_history_start_ordinal=3),
              meta(root, "parent-thread"),
              said("user", "p1", "pangolin は親の依頼", "2026-01-02T00:00:01Z"),
              said("user", "c1", "tapir は子の作業", "2026-01-02T00:00:02Z")]
    dump_events(inputs / "codex" / "rollout-child.jsonl", events)
    service = Service(root)
    service.sync()
    assert service.call("session_search", dict(query="pangolin"))["status"] == "zero_match"
    hit = service.call("session_search", dict(query="tapir"))["results"][0]
    read = service.call("session_read", dict(session_id=hit["session_id"], anchor=hit["anchor"]))
    flags = {m["body"]: m["inherited"] for m in read["messages"]}
    assert flags.get("pangolin は親の依頼") is True and flags.get("tapir は子の作業") is False
    listed = service.call("session_list", dict(agent="codex"))["sessions"]
    assert [s["title"] for s in listed if s["session_id"] == hit["session_id"]] == ["tapir は子の作業"]


def test_client_inserted_user_text_is_kept_but_not_indexed(tmp_path):
    root, inputs = setup_project(tmp_path, ("claude_code",))
    base = dict(cwd=root.as_posix(), sessionId="wrapped-claude", version="2.1.300", isSidechain=False,
                type="user", parentUuid=None, timestamp="2026-01-02T00:00:00Z")
    typed = ("<ide_opened_file>The user opened marmot.py</ide_opened_file>\n"
             "<browser_instruction># gif_creator tabs_context_mcp</browser_instruction>\nwombat の設定を直して")
    events = [dict(base, uuid="w1", message=dict(role="user", content=typed)),
              dict(base, uuid="w2", isMeta=True, message=dict(role="user", content=[dict(type="text", text="Base directory for this skill: quokka")])),
              dict(base, uuid="w3", message=dict(role="user", content="<system-reminder>dingo</system-reminder>")),
              dict(base, uuid="w4", message=dict(role="user", content="<pasted_content>numbat の手順</pasted_content> を見て"))]
    dump_events(inputs / "claude_code" / "wrapped.jsonl", events)
    service = Service(root)
    service.sync()
    for noise in ("gif_creator", "marmot", "quokka", "dingo"):
        assert service.call("session_search", dict(query=noise))["status"] == "zero_match", noise
    hit = service.call("session_search", dict(query="wombat"))["results"][0]
    assert hit["title"] == "wombat の設定を直して"
    assert service.call("session_search", dict(query="numbat"))["results"]
    read = service.call("session_read", dict(session_id=hit["session_id"], anchor=hit["anchor"]))
    kinds = {m["body"].strip()[:20]: m["kind"] for m in read["messages"]}
    assert kinds.get("wombat の設定を直して") == "message"
    assert "injected_context" in set(kinds.values())


def test_cursor_v18_reads_chunked_conversation_headers(tmp_path):
    root, inputs = setup_project(tmp_path, ("cursor",))
    global_db = inputs / "cursor" / "globalStorage" / "state.vscdb"
    connection = sqlite3.connect(str(global_db))
    key = "composerData:synthetic-composer"
    composer = json.loads(connection.execute("SELECT value FROM cursorDiskKV WHERE key=?", (key,)).fetchone()[0])
    headers = composer["fullConversationHeadersOnly"]
    assert headers
    # Cursor 2026-10 (composer _v 18): the index moves to composerConvHeaders:<id>:000000.
    composer.update(_v=18, fullConversationHeadersOnly=[],
                    headerLog=dict(chunkSize=256, chunkCount=1, count=len(headers), generation="g1"))
    connection.execute("UPDATE cursorDiskKV SET value=? WHERE key=?", (json.dumps(composer), key))
    connection.execute("INSERT INTO cursorDiskKV VALUES(?,?)", ("composerConvHeaders:synthetic-composer:000000", json.dumps(headers)))
    connection.commit()
    connection.close()
    service = Service(root)
    service.sync()
    with Database(root) as db:
        native = {row[0] for row in db.connection.execute(
            "SELECT s.native_id FROM sessions s WHERE EXISTS(SELECT 1 FROM messages m WHERE m.session_uid=s.session_uid)")}
    assert "synthetic-composer" in native


def test_archived_sessions_without_logs_are_reclassified_once(tmp_path):
    root, inputs = setup_project(tmp_path, ("claude_code",))
    base = dict(cwd=root.as_posix(), sessionId="gone-claude", version="2.1.300", isSidechain=False,
                type="user", parentUuid=None, timestamp="2026-01-02T00:00:00Z")
    log = inputs / "claude_code" / "gone.jsonl"
    dump_events(log, [dict(base, uuid="g1", message=dict(role="user", content="<ide_opened_file>jackal.py</ide_opened_file>")),
                      dict(base, uuid="g2", message=dict(role="user", content="ocelot を調べて"))])
    service = Service(root)
    service.sync()
    with Database(root) as db, db.transaction():  # Archive written before injected_context existed.
        db.connection.execute("UPDATE messages SET kind='message' WHERE kind='injected_context'")
        db.connection.execute("UPDATE sessions SET title='<ide_opened_file>jackal.py</ide_opened_file>' WHERE native_id='gone-claude'")
        db.connection.execute("DELETE FROM schema_meta WHERE key='injected_v1'")
        for (sid,) in db.connection.execute("SELECT session_uid FROM sessions WHERE native_id='gone-claude'").fetchall():
            rows = [dict(r) for r in db.connection.execute("SELECT * FROM messages WHERE session_uid=? ORDER BY ordinal", (sid,))]
            reconcile_chunks(db, sid, [dict(r, uid=r["message_uid"], locator=json.loads(r["locator"])) for r in rows],
                             "<ide_opened_file>jackal.py</ide_opened_file>", Config(root))
    assert service.call("session_search", dict(query="jackal"))["results"]
    log.unlink()
    service.sync()
    assert service.call("session_search", dict(query="jackal"))["status"] == "zero_match"
    assert service.call("session_search", dict(query="ocelot"))["results"][0]["title"] == "ocelot を調べて"


@pytest.mark.parametrize("text, typed", [
    ("<recommended_plugins>x</recommended_plugins>\n# AGENTS.md instructions for D:\\p\n<INSTRUCTIONS>y</INSTRUCTIONS>", ""),
    ("<environment_context>cwd</environment_context>\nhello", "hello"),
    ("<pasted_content>log</pasted_content> を見て", "<pasted_content>log</pasted_content> を見て"),
    ("<command-message>gougi</command-message>\n<command-name>/gougi</command-name>", "<command-message>gougi</command-message>\n<command-name>/gougi</command-name>"),
    ("<unclosed>text", "<unclosed>text"),
])
def test_injected_prefix(text, typed):
    from bm25_search.sessions.normalize import injected_prefix
    assert text[injected_prefix(text):] == typed
