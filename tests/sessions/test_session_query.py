import pytest

from bm25_search.sessions import query as query_module
from bm25_search.sessions.config import Config
from bm25_search.sessions.models import SessionError
from bm25_search.sessions.service import Service
from test_runtime import setup_project


def q(service, sql, **kwargs):
    return service.call("session_query", dict(sql=sql, **kwargs))


@pytest.fixture
def project(tmp_path):
    root, _ = setup_project(tmp_path, ("claude_code", "codex"))
    Service(root).sync()
    return root


def test_aggregates_and_joins_over_views(project):
    result = q(Service(project), "SELECT agent, count(*) AS n FROM sessions GROUP BY agent ORDER BY agent")
    assert result["status"] == "ok" and result["columns"] == ["agent", "n"]
    assert [row[0] for row in result["rows"]] == ["claude_code", "codex"]
    joined = q(Service(project), """SELECT s.agent, m.role, m.body FROM messages m JOIN sessions s USING(session_id)
                                    WHERE m.body LIKE '%generation%' ORDER BY m.occurred_at""")
    assert joined["rows"] and all("generation" in row[2] for row in joined["rows"])
    cte = q(Service(project), "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM c WHERE x<5) SELECT sum(x) FROM c")
    assert cte["rows"] == [[15]]


def test_scope_follows_allowed_sources_and_excludes_current_session(project, monkeypatch):
    config = Config(project)
    config.data["allowed_source_ids"] = ["codex-test"]
    config.save()
    assert q(Service(project), "SELECT DISTINCT agent FROM messages")["rows"] == [["codex"]]
    assert q(Service(project), "SELECT source_id FROM sources")["rows"] == [["codex-test"]]
    config.data.pop("allowed_source_ids")
    config.save()
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "synthetic-claude")
    result = q(Service(project), "SELECT DISTINCT agent FROM sessions")
    assert result["rows"] == [["codex"]] and "current_session_excluded" in result["warnings"]
    assert sorted(q(Service(project), "SELECT DISTINCT agent FROM sessions", include_current=True)["rows"]) == [["claude_code"], ["codex"]]


@pytest.mark.parametrize("sql", [
    "SELECT * FROM main.sessions", "SELECT * FROM chunks", "SELECT * FROM sync_runs", "SELECT diagnostics FROM sources", "SELECT locator FROM artifacts",
    "WITH sessions AS (SELECT * FROM main.sessions) SELECT * FROM sessions",
    "WITH messages AS (SELECT locator FROM artifacts) SELECT * FROM messages",
    "SELECT sql FROM temp.sqlite_master", "SELECT * FROM pragma_database_list", "PRAGMA table_info(sessions)",
    "DELETE FROM sessions", "INSERT INTO sessions(session_id) VALUES('x')", "ATTACH 'other.db' AS other",
    "CREATE TABLE t(x)", "SELECT load_extension('x')", "SELECT 1; SELECT 2", "SELEC 1",
])
def test_everything_but_reading_the_views_is_refused(project, sql):
    result = q(Service(project), sql)
    assert result["status"] == "sql_error" and result["message"]
    assert q(Service(project), "SELECT count(*) FROM sessions")["rows"][0][0] >= 2  # archive untouched


def test_rows_cells_bytes_and_time_are_bounded(project, monkeypatch):
    service = Service(project)
    many = q(service, "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM c WHERE x<1000) SELECT x FROM c", max_rows=10)
    assert many["row_count"] == 10 and many["more_rows"] is True
    wide = q(service, "SELECT printf('%.5000c', 'x')")
    assert wide["truncated_cells"] == 1 and len(wide["rows"][0][0]) < 2100
    small = q(service, "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM c WHERE x<500) SELECT printf('%.300c', 'y') FROM c",
              max_rows=500, max_bytes=4096)
    assert small["more_rows"] is True and 0 < small["row_count"] < 500
    monkeypatch.setattr(query_module, "TIME_LIMIT", 0.2)
    slow = q(service, "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM c) SELECT count(*) FROM c")
    assert slow["status"] == "sql_error" and "time limit" in slow["message"]


def test_invalid_arguments_and_missing_archive(tmp_path):
    root, _ = setup_project(tmp_path, ("codex",))
    for arguments in (dict(), dict(sql=""), dict(sql="SELECT 1", max_rows=0), dict(sql="SELECT 1", other=1)):
        with pytest.raises(SessionError):
            Service(root).call("session_query", arguments)
    with pytest.raises(SessionError) as error:
        Service(root).call("session_query", dict(sql="SELECT 1"))
    assert error.value.code == "index_unavailable"


def listing(service, **arguments):
    return service.call("session_list", arguments)


@pytest.fixture
def many(tmp_path):
    root, inputs = setup_project(tmp_path, ("claude_code", "codex"))
    from test_runtime import dump_events
    base = dict(cwd=root.as_posix(), version="2.1.300", isSidechain=False)
    for day, text in ((3, "<ide_opened_file>The user opened x.py</ide_opened_file>"), (4, "wombat の調査"), (5, "numbat の修正")):
        sid = "day%d" % day
        when = "2026-03-%02dT00:00:00Z" % day
        events = [dict(base, sessionId=sid, type="user", uuid=sid + "-u0", parentUuid=None, timestamp=when, message=dict(role="user", content=text))]
        if day == 3:
            events.append(dict(base, sessionId=sid, type="user", uuid=sid + "-u1", parentUuid=sid + "-u0", timestamp=when,
                               message=dict(role="user", content="quokka の件を続けて")))
        dump_events(inputs / "claude_code" / (sid + ".jsonl"), events)
    Service(root).sync()
    return root


def test_list_orders_by_activity_and_pages(many):
    first = listing(Service(many), agent="claude_code", limit=2)
    assert [s["title"] for s in first["sessions"]] == ["numbat の修正", "wombat の調査"]
    assert first["more"] is True and first["next_offset"] == 2
    rest = listing(Service(many), agent="claude_code", limit=2, offset=2)
    assert rest["sessions"][0]["title"] == "quokka の件を続けて"  # client wrapper title falls back to typed text
    assert all(s["message_count"] >= 1 and s["started_at"] and s["last_at"] for s in rest["sessions"])


def test_list_filters_by_agent_time_text_and_hides_children(many):
    # The Codex fixture is a child whose parent is not archived, so it is still listed.
    assert {s["agent"] for s in listing(Service(many))["sessions"]} == {"claude_code", "codex"}
    assert [s["agent"] for s in listing(Service(many, "codex"), agent="self")["sessions"]] == ["codex"]
    assert [s["title"] for s in listing(Service(many), since="2026-03-04T00:00:00Z", until="2026-03-05T00:00:00Z")["sessions"]] == ["wombat の調査"]
    assert [s["title"] for s in listing(Service(many), contains="QUOKKA")["sessions"]] == ["quokka の件を続けて"]
    assert listing(Service(many), contains="no-such-text")["status"] == "zero_match"


@pytest.mark.parametrize("arguments", [dict(limit=0), dict(limit=101), dict(offset=-1), dict(since="yesterday"),
                                       dict(since="2026-03-05T00:00:00Z", until="2026-03-04T00:00:00Z"),
                                       dict(contains=""), dict(agent="nobody"), dict(sql="SELECT 1")])
def test_list_rejects_invalid_arguments(many, arguments):
    with pytest.raises(SessionError):
        listing(Service(many), **arguments)


def test_list_hides_children_of_archived_parents(many):
    import sqlite3
    from bm25_search.sessions.config import DB_NAME
    connection = sqlite3.connect(str(many / DB_NAME))
    parent = connection.execute("SELECT native_id FROM sessions WHERE native_id='day4'").fetchone()[0]
    connection.execute("UPDATE sessions SET parent_id=? WHERE native_id='day5'", (parent,))
    connection.commit()
    connection.close()
    titles = [s["title"] for s in listing(Service(many), agent="claude_code")["sessions"]]
    assert "numbat の修正" not in titles
    children = listing(Service(many), agent="claude_code", include_children=True)["sessions"]
    assert [s.get("parent_id") for s in children if s["title"] == "numbat の修正"] == ["day4"]
