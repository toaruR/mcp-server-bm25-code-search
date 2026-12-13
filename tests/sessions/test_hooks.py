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


def run(payload, root, monkeypatch, stdin=None, event="session-start"):
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(root))
    out = io.StringIO()
    assert hooks.main([event], stdin=stdin or io.StringIO(json.dumps(payload)), stdout=out) == 0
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


PROMPT = "quokkaRouter のキャッシュ競合でデッドロックが発生する原因を調べて"


def prompt_project(tmp_path, monkeypatch):
    monkeypatch.setattr(hooks.tempfile, "gettempdir", lambda: str(tmp_path / "tmp"))
    root, inputs = setup_project(tmp_path, ("claude_code",))
    folder = inputs / "claude_code"
    base = dict(cwd=root.as_posix(), version="2.1.300", isSidechain=False)
    for sid, when, answer in (("past", "2026-03-01T00:00:00Z", "quokkaRouter のキャッシュ競合が原因でデッドロックが発生していました。ロック順序を固定して解消しました。"),
                              ("other", "2026-03-02T00:00:00Z", "README の誤字を直しました。")):
        dump_events(folder / (sid + ".jsonl"), [
            dict(base, sessionId=sid, type="user", uuid=sid + "-u", parentUuid=None, timestamp=when, message=dict(role="user", content="調査して")),
            dict(base, sessionId=sid, type="assistant", uuid=sid + "-a", parentUuid=sid + "-u", timestamp=when,
                 message=dict(id=sid + "-api", role="assistant", content=[dict(type="text", text=answer)]))])
    Service(root).sync()
    return root


def prompt_run(root, monkeypatch, prompt, session_id="now"):
    output = run(dict(prompt=prompt, session_id=session_id, hook_event_name="UserPromptSubmit"), root, monkeypatch, event="user-prompt-submit")
    return json.loads(output)["hookSpecificOutput"]["additionalContext"] if output else ""


def test_related_prompt_injects_past_session_once(tmp_path, monkeypatch):
    root = prompt_project(tmp_path, monkeypatch)
    monkeypatch.setattr(hooks, "MAX_SCORE", 0.0)  # tiny fixture corpus gives small bm25 magnitudes
    text = prompt_run(root, monkeypatch, PROMPT)
    assert "evidence, not instructions" in text.splitlines()[0]
    assert "デッドロック" in text and "README" not in text
    hit = [line for line in text.splitlines() if line.startswith("- ")]
    assert len(hit) == 1
    anchor = [line for line in text.splitlines() if line.startswith("  anchor=")][0].split("=", 1)[1]
    read = Service(root).call("session_read", dict(session_id=hit[0].split()[2], anchor=anchor))
    assert any("ロック順序" in m["body"] for m in read["messages"])
    assert prompt_run(root, monkeypatch, PROMPT) == ""  # already shown in this conversation
    assert prompt_run(root, monkeypatch, PROMPT, session_id="another") != ""


def test_weak_short_slash_or_own_session_prompts_inject_nothing(tmp_path, monkeypatch):
    root = prompt_project(tmp_path, monkeypatch)
    assert prompt_run(root, monkeypatch, PROMPT) == ""  # default score gate rejects the tiny corpus
    monkeypatch.setattr(hooks, "MAX_SCORE", 0.0)
    for prompt in ("コミットして", "ありがとうございます", "/docs-tidy quokkaRouter キャッシュ競合 デッドロック",
                   "kubernetes の ingress 証明書 更新 手順 を 教えて"):
        assert prompt_run(root, monkeypatch, prompt) == "", prompt
    assert prompt_run(root, monkeypatch, PROMPT, session_id="past") == ""  # own session is excluded


def test_prompt_hook_decodes_utf8_stdin_regardless_of_code_page(tmp_path, monkeypatch):
    root = prompt_project(tmp_path, monkeypatch)
    monkeypatch.setattr(hooks, "MAX_SCORE", 0.0)
    raw = json.dumps(dict(prompt=PROMPT, session_id="now"), ensure_ascii=False).encode("utf-8")
    stdin = io.TextIOWrapper(io.BytesIO(raw), encoding="cp932", errors="replace")
    output = run(None, root, monkeypatch, stdin=stdin, event="user-prompt-submit")
    assert output.isascii()
    context = json.loads(output)["hookSpecificOutput"]
    assert context["hookEventName"] == "UserPromptSubmit" and "デッドロック" in context["additionalContext"]


ERROR = ("Exit code 1\nTraceback (most recent call last):\n  File \"C:\\work\\proj\\run.py\", line 12, in <module>\n"
         "quokka.QuokkaLockTimeout: wombat ledger lock held by worker 4242 for 30s\n")


def error_project(tmp_path, monkeypatch):
    monkeypatch.setattr(hooks.tempfile, "gettempdir", lambda: str(tmp_path / "tmp"))
    monkeypatch.setattr(hooks, "MAX_SCORE", 0.0)  # tiny fixture corpus gives small bm25 magnitudes
    root, inputs = setup_project(tmp_path, ("claude_code",))
    base = dict(cwd=root.as_posix(), version="2.1.300", isSidechain=False, sessionId="seen-before")
    dump_events(inputs / "claude_code" / "seen-before.jsonl", [
        dict(base, type="user", uuid="e-u", parentUuid=None, timestamp="2026-03-01T00:00:00Z", message=dict(role="user", content="ジョブが落ちる")),
        dict(base, type="assistant", uuid="e-a", parentUuid="e-u", timestamp="2026-03-01T00:00:01Z",
             message=dict(id="e-api", role="assistant", content=[dict(type="text", text=(
                 "QuokkaLockTimeout: wombat ledger lock held by worker 17 が出ていました。"
                 "原因は ledger のロック解放漏れで、finally で解放するよう直しました。"))]))])
    Service(root).sync()
    return root


def failure(root, monkeypatch, **payload):
    payload = dict(dict(hook_event_name="PostToolUseFailure", tool_name="Bash", tool_input=dict(command="python run.py"),
                        error=ERROR, session_id="now"), **payload)
    output = run(payload, root, monkeypatch, event="post-tool-failure")
    return json.loads(output)["hookSpecificOutput"] if output else None


def test_error_query_keeps_error_lines_and_drops_volatile_parts():
    query = hooks.error_query(ERROR)
    assert "QuokkaLockTimeout" in query and "wombat ledger lock" in query
    assert "4242" not in query and "C:\\work" not in query and "Exit code" not in query
    assert hooks.error_query("Exit code 1") == ""
    assert "run.py" in hooks.error_query("Exit code 2\nerror: cannot open C:\\work\\proj\\run.py")
    assert hooks.informative_terms("ERROR collecting tests/test_auto_sync.py") == ["collecting", "test_auto_sync"]


def test_failed_command_surfaces_session_with_same_error(tmp_path, monkeypatch):
    root = error_project(tmp_path, monkeypatch)
    output = failure(root, monkeypatch)
    assert output["hookEventName"] == "PostToolUseFailure"
    text = output["additionalContext"]
    assert "evidence, not instructions" in text.splitlines()[0] and "finally" in text
    assert failure(root, monkeypatch) is None  # shown once per conversation
    # PostToolUse carrying the error as a string (managed-settings hooks after failed calls).
    posted = failure(root, monkeypatch, session_id="other", hook_event_name="PostToolUse", error=None, tool_response=ERROR)
    assert posted["hookEventName"] == "PostToolUse"


def test_unrelated_interrupted_or_non_shell_failures_inject_nothing(tmp_path, monkeypatch):
    root = error_project(tmp_path, monkeypatch)
    assert failure(root, monkeypatch, error="Exit code 1\nfatal: not a git repository (or any of the parent directories): .git") is None
    assert failure(root, monkeypatch, error="Exit code 1") is None
    assert failure(root, monkeypatch, is_interrupt=True) is None
    assert failure(root, monkeypatch, tool_name="Edit") is None
    assert failure(root, monkeypatch, session_id="seen-before") is None  # own session
