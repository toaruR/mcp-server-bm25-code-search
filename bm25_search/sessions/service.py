from __future__ import annotations

from datetime import datetime, timezone
import json
import sqlite3
import threading
import time

from .config import Config
from .db import Database
from .models import AGENTS, SessionError
from . import search, sync

# Project root -> monotonic time this process last started an automatic sync.
# Other processes are deduplicated by sync.start's already_running check.
_AUTO_STARTED = {}
_AUTO_LOCK = threading.Lock()


class Service:
    def __init__(self, root=".", client_agent=None, knowledge=False, auto_sources=False, sync_stale_minutes=None):
        if client_agent is not None and client_agent not in AGENTS:
            raise SessionError("invalid_arguments")
        self.config = Config(root, auto_sources)
        self.client_agent = client_agent
        self.knowledge = knowledge
        # None/0 disables automatic sync (CLI and tests keep explicit control).
        self.sync_stale = sync_stale_minutes * 60 if sync_stale_minutes else None

    def maybe_sync(self, force=False):
        """Start a background import when the archive is stale; return its run_id or None.

        Never raises and never waits for the import: a missing source, a busy
        writer or a broken archive just means no automatic sync this time.
        """
        if not self.sync_stale:
            return None
        key = str(self.config.root)
        with _AUTO_LOCK:
            last = _AUTO_STARTED.get(key)
            if last is not None and time.monotonic() - last < self.sync_stale:
                return None
        try:
            sources = self.sources("all")
            if not sources:
                return None
            if not force:
                try:
                    with Database(self.config.root) as db:
                        latest = db.freshness([s.source_id for s in sources])["last_success_at"]
                except SessionError as error:
                    if error.code != "index_unavailable":
                        return None
                    latest = None
                if latest and (datetime.now(timezone.utc) - datetime.fromisoformat(latest)).total_seconds() < self.sync_stale:
                    return None
            with _AUTO_LOCK:
                _AUTO_STARTED[key] = time.monotonic()
            result = sync.start(self.config, sources)
        except (SessionError, sqlite3.Error, OSError, ValueError):
            return None
        return result.get("run_id") if result.get("status") in ("accepted", "already_running") else None

    def agent(self, value):
        if value == "self":
            if self.client_agent is None:
                raise SessionError("client_agent_required")
            return self.client_agent
        if value not in ("all", *AGENTS):
            raise SessionError("invalid_arguments")
        return value

    def sources(self, agent="all", source_id=None):
        agent = self.agent(agent)
        allowed = search.allowed_sources(self.config)
        sources = [s for s in self.config.sources if s.enabled and (allowed is None or s.source_id in allowed)]
        if source_id is not None:
            source = next((s for s in sources if s.source_id == source_id), None)
            if source is None:
                raise SessionError("not_found_or_not_allowed")
            if agent != "all" and source.agent != agent:
                raise SessionError("invalid_arguments")
            return [source]
        return [s for s in sources if agent == "all" or s.agent == agent]

    def call(self, name, arguments):
        schemas = {
            "session_search": {"query", "queries", "agent", "top_k", "since", "until", "max_bytes", "exclude_session_ids", "include_current"},
            "session_read": {"session_id", "anchor", "before", "after", "cursor", "max_bytes"},
            "session_sync": {"action", "agent", "source_id", "run_id"},
            "session_query": {"sql", "max_rows", "max_bytes", "include_current"},
            "session_list": {"agent", "since", "until", "contains", "include_children", "limit", "offset", "include_current", "max_bytes"},
        }
        if name.startswith("knowledge_") and self.knowledge:
            from .knowledge import call
            if name == "knowledge_record" and self.client_agent and isinstance(arguments, dict) and arguments.get("generated_by") != self.client_agent:
                raise SessionError("invalid_arguments")
            return call(self.config, name, arguments)
        if name not in schemas or not isinstance(arguments, dict) or set(arguments) - schemas[name]:
            raise SessionError("invalid_arguments")
        try:
            if name == "session_search":
                if "query" not in arguments:
                    raise SessionError("invalid_arguments")
                args = dict(arguments)
                args["agent"] = self.agent(args.get("agent", "all"))
                run_id = self.maybe_sync()
                try:
                    result = search.search(self.config, client_agent=self.client_agent, **args)
                except SessionError as error:
                    if error.code != "index_unavailable" or run_id is None:
                        raise
                    result = dict(status="index_unavailable", results=[])
                if run_id is not None:
                    result.update(sync_started=True, sync_run_id=run_id)
                return result
            if name == "session_list":
                from .query import list_sessions
                args = dict(arguments)
                args["agent"] = self.agent(args.get("agent", "all"))
                run_id = self.maybe_sync()
                result = list_sessions(self.config, client_agent=self.client_agent, **args)
                if run_id is not None:
                    result.update(sync_started=True, sync_run_id=run_id)
                return result
            if name == "session_query":
                if "sql" not in arguments:
                    raise SessionError("invalid_arguments")
                from .query import query
                run_id = self.maybe_sync()
                result = query(self.config, client_agent=self.client_agent, **arguments)
                if run_id is not None:
                    result.update(sync_started=True, sync_run_id=run_id)
                return result
            if name == "session_read":
                if "session_id" not in arguments:
                    raise SessionError("invalid_arguments")
                return search.read(self.config, **arguments)
            action = arguments.get("action", "start")
            if action == "start":
                if "run_id" in arguments:
                    raise SessionError("invalid_arguments")
                return sync.start(self.config, self.sources(arguments.get("agent", "all"), arguments.get("source_id")))
            if action == "status" and set(arguments).issubset({"action", "run_id"}) and isinstance(arguments.get("run_id"), str):
                with Database(self.config.root) as db:
                    row = db.connection.execute("SELECT source_ids FROM sync_runs WHERE run_id=?", (arguments["run_id"],)).fetchone()
                    allowed = search.allowed_sources(self.config)
                    if not row or allowed is not None and not set(json.loads(row[0])).issubset(set(allowed)):
                        raise SessionError("not_found_or_not_allowed")
                return sync.status(self.config, arguments["run_id"])
            raise SessionError("invalid_arguments")
        except sqlite3.OperationalError as error:
            if "locked" in str(error).lower() or "busy" in str(error).lower():
                raise SessionError("busy") from None
            raise SessionError("index_unavailable") from None

    def sync(self, agent="all", source_id=None, verify=False):
        try:
            return sync.start(self.config, self.sources(agent, source_id), wait=True, verify=verify)
        except sqlite3.OperationalError as error:
            if "locked" in str(error).lower() or "busy" in str(error).lower():
                raise SessionError("busy") from None
            raise SessionError("index_unavailable") from None

    def status(self):
        try:
            with Database(self.config.root) as db:
                allowed = search.allowed_sources(self.config)
                clause = "" if allowed is None else (" WHERE source_id IN (" + ",".join("?" for _ in allowed) + ")" if allowed else " WHERE 0")
                params = allowed or []
                ids = "SELECT session_uid FROM sessions" + clause
                return dict(status="ok", project_id=db.project_uid, freshness=db.freshness(allowed),
                            sessions=db.connection.execute("SELECT count(*) FROM sessions" + clause, params).fetchone()[0],
                            messages=db.connection.execute("SELECT count(*) FROM messages WHERE session_uid IN (" + ids + ")", params).fetchone()[0],
                            chunks=db.connection.execute("SELECT count(*) FROM chunks WHERE session_uid IN (" + ids + ")", params).fetchone()[0])
        except SessionError as error:
            if error.code != "index_unavailable":
                raise
            return dict(status="index_unavailable", sources=[dict(source_id=s.source_id, agent=s.agent, variant=s.variant, enabled=s.enabled) for s in self.config.sources])
