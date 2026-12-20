"""Turning one transcript line into rows: session details, events, tickets, recalls, tokens, cost."""

import json
import re

from .redact import redact

# a `goldfish read ID` an agent ran; elephant is goldfish's old name
RECALL = re.compile(r"\b(?:goldfish|elephant) read (\d+)")
# Jira-style keys. Not after a dash or $( or before .digit, so TCB-SDK-1.0.0, awk's $(NF-1) and JP-6.2 aren't keys.
TICKET = re.compile(r"(?<![\w-])(?<!\$\()[A-Z]{2,10}-[1-9][0-9]{0,5}\b(?!\.\d)")
# user-role text that Claude Code wrote, not the user: stored with role 'system'. Slash commands, `!` input
# and pastes are the user's own.
HARNESS = re.compile(
    r"\s*(<(task-notification|system-reminder|local-command-(stdout|stderr|caveat)|bash-(stdout|stderr)|ide_\w+)>"
    r"|\[Request interrupted by user|This session is being continued from a previous conversation)"
)


def is_harness(text):
    return HARNESS.match(text or "") is not None


def add_records(db, session_id, records):
    for rec in records:
        try:
            add_record(db, session_id, rec)
        except (AttributeError, TypeError):
            # a line whose shape we don't expect: skip it rather than stop the sync
            pass


def add_record(db, session_id, rec):
    kind = rec.get("type")
    if kind in ("user", "assistant"):
        if not rec.get("isMeta"):
            add_message(db, session_id, rec)
    elif kind == "ai-title":
        db.execute("UPDATE sessions SET title=? WHERE id=?", (redact(rec.get("aiTitle")), session_id))
    elif kind == "last-prompt":
        db.execute("UPDATE sessions SET last_prompt=? WHERE id=?", (redact(rec.get("lastPrompt")), session_id))
    elif kind == "cost-state":
        output = sum(m.get("outputTokens") or 0 for m in (rec.get("modelUsage") or {}).values())
        db.execute("INSERT OR REPLACE INTO cost VALUES (?, ?, ?)", (session_id, rec.get("totalCostUSD"), output))
    elif kind == "attachment":
        db.executemany(
            "INSERT OR IGNORE INTO loaded VALUES (?, ?, ?, ?)",
            [(session_id, rec.get("timestamp"), k, name) for k, name in loaded(rec.get("attachment") or {})],
        )


def add_message(db, session_id, rec):
    role, ts, cwd = rec["type"], rec.get("timestamp"), rec.get("cwd")
    # HEAD is a detached checkout or no repo at all
    branch = rec.get("gitBranch") if rec.get("gitBranch") not in (None, "", "HEAD") else None
    message = rec.get("message") or {}
    db.execute(
        "UPDATE sessions SET cwd=coalesce(?, cwd), branch=coalesce(?, branch),"
        " started=coalesce(started, ?), ended=coalesce(?, ended) WHERE id=?",
        (cwd, branch, ts, ts, session_id),
    )
    add_tickets(db, session_id, ts, branch, from_branch=True)
    if role == "assistant":
        add_context(db, session_id, message.get("usage") or {})
    for kind, tool, text, ref, error in blocks(message):
        # a tool call without arguments still happened
        if kind != "tool_use" and not text.strip():
            continue
        by = "system" if role == "user" and kind == "text" and is_harness(text) else role
        db.execute(
            "INSERT INTO events(session_id, ts, role, kind, tool, text, ref, error, cwd, branch)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (session_id, ts, by, kind, tool, redact(text), ref, error, cwd, branch),
        )
        if kind in ("text", "tool_use"):
            add_tickets(db, session_id, ts, text)
        if kind == "tool_use":
            for event_id in RECALL.findall(text):
                db.execute("INSERT INTO recalls VALUES (?, ?, ?)", (int(event_id), session_id, ts))


def blocks(message):
    """(kind, tool, text, ref, error) for each content block. ref pairs a tool call with its result."""
    content = message.get("content")
    if isinstance(content, str):
        yield "text", None, content, None, None
        return
    for b in content or []:
        kind = b.get("type")
        if kind == "text":
            yield "text", None, b.get("text") or "", None, None
        elif kind == "thinking":
            yield "thinking", None, b.get("thinking") or "", None, None
        elif kind == "tool_use":
            args = b.get("input") or {}
            text = "\n".join(f"{k}: {v if isinstance(v, str) else json.dumps(v)}" for k, v in args.items())
            yield "tool_use", b.get("name"), text, b.get("id"), None
        elif kind == "tool_result":
            output = b.get("content")
            if not isinstance(output, str):
                output = "\n".join(part.get("text", "") for part in output or [] if isinstance(part, dict))
            yield "tool_result", None, output, b.get("tool_use_id"), 1 if b.get("is_error") else None


def add_context(db, session_id, usage):
    tokens = sum(usage.get(k) or 0 for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
    if tokens:
        db.execute(
            "INSERT INTO context VALUES (?, ?, ?) ON CONFLICT DO UPDATE SET peak = max(peak, excluded.peak)",
            (session_id, tokens, tokens),
        )


def add_tickets(db, session_id, ts, text, from_branch=False):
    """Keeps the first mention of each key, and whether a git branch ever named it."""
    db.executemany(
        "INSERT INTO ticket_mentions VALUES (?, ?, ?, ?) ON CONFLICT DO UPDATE SET branch = max(branch, excluded.branch)",
        [(session_id, key, ts, int(from_branch)) for key in set(TICKET.findall(text or ""))],
    )


def loaded(attachment):
    """Skills and MCP servers a session was given, MCP names spelled as in tool names (claude.ai Slack -> claude_ai_Slack)."""
    kind = attachment.get("type")
    if kind == "skill_listing":
        return {("skill", name) for name in attachment.get("names") or []}
    if kind == "mcp_instructions_delta":
        return {("mcp", re.sub(r"[. ]", "_", name)) for name in attachment.get("addedNames") or []}
    if kind == "deferred_tools_delta":
        tools = (attachment.get("addedNames") or []) + (attachment.get("surfacedNames") or [])
        return {("mcp", tool.split("__")[1]) for tool in tools if tool.startswith("mcp__")}
    return set()
