from dataclasses import asdict, replace
import re

from .identity import digest, message_uid

#: Kind of user-role text the client inserted rather than the person typed. Stored for
#: session_read but not indexed, so it neither matches queries nor becomes a title.
INJECTED = "injected_context"
# A leading <tag ...>...</tag> block (<ide_opened_file>, <system-reminder>, <environment_context> ...).
_LEADING_TAG = re.compile(r"\s*<([A-Za-z][\w-]*)(?:\s[^>]*)?>.*?</\1>\s*", re.S)
# Wrappers around what the person supplied: kept as typed text.
_TYPED_TAGS = frozenset(("pasted_content",))
_INJECTED_PREFIXES = ("# AGENTS.md instructions",)


def injected_prefix(text):
    """Length of the client-inserted prefix of a user message (``len(text)`` when nothing was typed)."""
    if "<command-name>" in text:  # A slash command: the tags are the typed command.
        return 0
    end = 0
    while True:
        if text[end:].lstrip().startswith(_INJECTED_PREFIXES):  # Instructions run to the end.
            return len(text)
        match = _LEADING_TAG.match(text, end)
        if not match or match.group(1) in _TYPED_TAGS:
            break
        end = match.end()
    return len(text) if not text[end:].strip() else end


def split_injected(messages):
    for message in messages:
        if message.role != "user" or message.kind != "message":
            yield message
            continue
        cut = injected_prefix(message.body)
        if cut == 0:
            yield message
        elif cut == len(message.body):
            yield replace(message, kind=INJECTED)
        else:
            yield replace(message, native_id=str(message.native_id) + ":injected", body=message.body[:cut], kind=INJECTED,
                          locator=dict(message.locator, chars=[0, cut]))
            yield replace(message, body=message.body[cut:], locator=dict(message.locator, chars=[cut, len(message.body)]))


def normalize(session, sid, config):
    result, seen = [], set()
    limit = config.data.get("tool_output", {}).get("store_limit_chars", 16000)
    for message in split_injected(session.messages):
        if message.role not in ("user", "assistant", "tool"):
            continue
        # Do not deduplicate distinct repeated human messages by their body.
        native = str(message.native_id)
        if native in seen:
            session.diagnostics.append({"code": "duplicate_message_id"})
            continue
        seen.add(native)
        original = message.body
        body = config.replace(original)
        redacted = body != original
        truncated = message.truncated
        if message.role == "tool" and len(body) > limit:
            marker = "\n[output truncated]\n"
            half = (limit - len(marker)) // 2
            body = body[:half] + marker + body[-half:]
            truncated = True
        row = asdict(message)
        row.update(uid=message_uid(sid, native), body=body, body_hash=digest(body), redacted=redacted,
                   truncated=truncated, ordinal=len(result))
        result.append(row)
    return result
