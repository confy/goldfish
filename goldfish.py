"""goldfish: search and read past Claude Code sessions from a SQLite copy of the transcripts."""

import argparse
import json
import math
import os
import re
import sqlite3
import sys
import time
import zlib
from collections import Counter
from datetime import UTC, datetime, timedelta

# plain os.path, not pathlib: importing pathlib costs ~5ms per call
DB = os.path.expanduser(os.environ.get("GOLDFISH_DB", "~/.local/share/goldfish/goldfish.db"))
PROJECTS = os.path.expanduser(os.environ.get("GOLDFISH_PROJECTS", "~/.claude/projects"))
OLD_DB = os.path.expanduser("~/.local/share/elephant/elephant.db")
RECALL = re.compile(r"\b(?:goldfish|elephant) read (\d+)")
TRUNCATE = 2000
# seconds per call spent archiving transcripts indexed before goldfish kept raw lines
ARCHIVE_SECONDS = 2
IDLE = 86400
# one lookbehind, not \b per branch: a leading \b stops re from skipping to candidate first letters, 6x slower
TOKEN = re.compile(
    r"-----BEGIN[A-Z ]*PRIVATE KEY-----.*?(?:-----END[A-Z ]*PRIVATE KEY-----|\Z)"
    r"|(?<!\w)(?:(?:AKIA|ASIA)[0-9A-Z]{16}\b"
    r"|gh[pousr]_[A-Za-z0-9]{36,}|github_pat_\w{60,}|glpat-[\w-]{20,}"
    r"|xox[abposr]-[A-Za-z0-9-]{10,}"
    r"|sk-[\w-]{32,}"
    r"|AT(?:ATT|BB)[\w=-]{20,}"
    r"|hv[sbr]\.[\w-]{20,}"
    r"|eyJ[\w-]{10,}\.eyJ[\w-]{10,}\.[\w-]{10,}"
    r"|AIza[\w-]{35}"
    r"|[rs]k_live_[0-9A-Za-z]{20,})",
    re.S,
)
KEYED = re.compile(
    r"(?i)(\bbearer\s+|(?:password|passwd|secret|token|api_?key|access_?key|credential)s?\b[\"']?\s*[=:]\s*[\"']?)"
    r"([\w+/=.~-]{16,})"
)
# every KEYED match contains one of these lowercased; (?i) scanning is slow and few texts have any
KEYWORDS = ("bearer", "passw", "secret", "token", "key", "credential")
# not after a dash or $( or before .digit, so TCB-SDK-1.0.0, awk's $(NF-1) and JP-6.2 aren't keys
TICKET = re.compile(r"(?<![\w-])(?<!\$\()[A-Z]{2,10}-[1-9][0-9]{0,5}\b(?!\.\d)")
URL_CREDS = re.compile(r"(\b[a-z][a-z0-9+.-]*://[^/\s:@]+:)([^/\s:@$<*{][^/\s@]{2,})(@)")

SCHEMA = r"""
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS files(path TEXT PRIMARY KEY, offset INTEGER);
CREATE TABLE IF NOT EXISTS sessions(id TEXT PRIMARY KEY, parent TEXT, cwd TEXT, branch TEXT,
    title TEXT, last_prompt TEXT, started TEXT, ended TEXT);
CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, session_id TEXT, ts TEXT,
    role TEXT, kind TEXT, tool TEXT, text TEXT, ref TEXT, error INTEGER);
CREATE INDEX IF NOT EXISTS events_session ON events(session_id, id);
CREATE INDEX IF NOT EXISTS events_ref ON events(ref);
CREATE VIEW IF NOT EXISTS events_src AS SELECT id,
    iif(kind LIKE 'tool%', NULL, text) AS prose, iif(kind LIKE 'tool%', text, NULL) AS tool FROM events;
CREATE VIRTUAL TABLE IF NOT EXISTS events_fts USING fts5(prose, tool, content='events_src', content_rowid='id',
    tokenize='porter unicode61');
CREATE TRIGGER IF NOT EXISTS events_ai AFTER INSERT ON events BEGIN
    INSERT INTO events_fts(rowid, prose, tool) SELECT id, prose, tool FROM events_src WHERE id = new.id;
END;
CREATE TRIGGER IF NOT EXISTS events_ad AFTER DELETE ON events BEGIN
    INSERT INTO events_fts(events_fts, rowid, prose, tool) VALUES ('delete', old.id,
        iif(old.kind LIKE 'tool%', NULL, old.text), iif(old.kind LIKE 'tool%', old.text, NULL));
END;
CREATE TABLE IF NOT EXISTS raw(path TEXT, offset INTEGER, data BLOB, PRIMARY KEY(path, offset));
CREATE TABLE IF NOT EXISTS recalls(event_id INTEGER, session_id TEXT, ts TEXT);
CREATE TABLE IF NOT EXISTS repos(cwd TEXT PRIMARY KEY, repo TEXT);
CREATE TABLE IF NOT EXISTS ticket_mentions(session_id TEXT, key TEXT, ts TEXT, branch INTEGER,
    PRIMARY KEY(session_id, key));
CREATE TABLE IF NOT EXISTS context(session_id TEXT PRIMARY KEY, first INTEGER, peak INTEGER);
CREATE TABLE IF NOT EXISTS cost(session_id TEXT PRIMARY KEY, usd REAL, output INTEGER);
CREATE TABLE IF NOT EXISTS loaded(session_id TEXT, ts TEXT, kind TEXT, name TEXT, PRIMARY KEY(session_id, kind, name));
BEGIN IMMEDIATE;
DROP VIEW IF EXISTS errors;
CREATE VIEW errors AS
    SELECT r.id, r.session_id, r.ts, s.cwd, c.tool, c.text AS call, r.text AS result
    FROM events r JOIN sessions s ON s.id = r.session_id
    LEFT JOIN events c ON c.ref = r.ref AND c.kind = 'tool_use'
    WHERE r.kind = 'tool_result' AND r.error;
DROP VIEW IF EXISTS actions;
CREATE VIEW actions AS
    SELECT c.id, c.session_id, c.ts, s.cwd, s.branch, c.tool, c.text AS call, r.text AS result, r.error
    FROM events c JOIN sessions s ON s.id = c.session_id
    LEFT JOIN events r ON r.ref = c.ref AND r.kind = 'tool_result'
    WHERE c.kind = 'tool_use' AND (
        (c.tool = 'Bash' AND c.text REGEXP '(^command: |&& |; |\| |\n|=\S+ |sudo )('
            || 'git (-C \S+ )?(commit|push|tag)\b'
            || '|kubectl( -\S+(=\S+| \S+)?)* (apply|create|delete|patch|replace|edit|scale|annotate|label|set|cordon|uncordon|drain|rollout (restart|undo))\b'
            || '|helm (install|upgrade|uninstall|rollback|delete)\b'
            || '|argocd app (sync|delete|rollback|set|create|terminate-op)\b'
            || '|(terraform|tofu) (apply|destroy|import)\b'
            || '|vault (write|delete|put|patch|kv (put|patch|delete|destroy|rollback))\b'
            || '|docker (push|tag)\b'
            || '|gh (pr|issue|release) (create|merge|close|comment|edit|delete)\b'
            || '|aws (s3 (cp|mv|rm|sync|rb)|\S+ (create|delete|put|update)-)'
            || '|mc (cp|mv|rm|mirror)\b'
            || '|systemctl (start|stop|restart|enable|disable)\b'
            || '|curl\b.*(-X ?(POST|PUT|PATCH|DELETE)\b|--data\b|-d\b))')
        OR c.tool REGEXP '(?i)^mcp__.+__([a-z0-9]+_)*[a-z0-9]*?'
            || '(send|create|update|edit|transition|delete|destructive|publish|write|post|add|upload|move|rename'
            || '|schedule|reply|resolve|share|pin|copy|certify|batch)'
    );
DROP VIEW IF EXISTS corrections;
CREATE VIEW corrections AS
    SELECT id, session_id, ts, cwd, text, prev AS after FROM (
        SELECT e.id, e.session_id, e.ts, s.cwd, e.role, e.kind, e.text, lag(e.text) OVER w AS prev
        FROM events e JOIN sessions s ON s.id = e.session_id
        WHERE s.parent IS NULL AND e.kind IN ('text', 'tool_result')
        WINDOW w AS (PARTITION BY e.session_id ORDER BY e.id))
    WHERE role = 'user' AND kind = 'text' AND ltrim(text, ' ' || char(9) || char(10)) NOT LIKE '<%'
        AND text NOT LIKE '[Request interrupted%'
        AND (prev LIKE '[Request interrupted%' OR prev LIKE 'The user doesn''t want to proceed%'
            OR text REGEXP '(?i)^\W*(no|nope|don''t|do not|stop|wrong|not that|that''s not|actually|why did you|undo|revert)\b');
DROP VIEW IF EXISTS usage;
CREATE VIEW usage AS
    SELECT id, session_id, ts, tool, CASE
        WHEN tool GLOB 'mcp__*' THEN substr(tool, 6, instr(substr(tool, 6), '__') - 1)
        WHEN tool = 'Skill' THEN substr(rest, 1, instr(rest || char(10), char(10)) - 1) END AS source
    FROM (SELECT *, substr(text, instr(text, 'skill: ') + 7) AS rest FROM events WHERE kind = 'tool_use');
DROP VIEW IF EXISTS last_used;
CREATE VIEW last_used AS
    SELECT l.kind, l.name, max(l.ts) AS loaded, u.ts AS used
    FROM loaded l LEFT JOIN (SELECT source, max(ts) AS ts FROM usage WHERE source IS NOT NULL GROUP BY source) u
        ON u.source = l.name
    GROUP BY l.kind, l.name;
DROP VIEW IF EXISTS outcomes;
CREATE VIEW outcomes AS
    SELECT c.id, c.session_id, c.ts, s.cwd, s.branch, c.text AS command, r.text AS result
    FROM events c JOIN sessions s ON s.id = c.session_id
    LEFT JOIN events r ON r.ref = c.ref AND r.kind = 'tool_result'
    WHERE c.kind = 'tool_use' AND c.tool = 'Bash'
        AND c.text REGEXP '(^command: |&& |; |\| |\n|=\S+ )git (-C \S+ )?(commit|push|tag)\b';
DROP VIEW IF EXISTS memory;
CREATE VIEW memory AS
    SELECT id, session_id, ts, cwd, tool, substr(rest, 1, instr(rest, char(10)) - 1) AS path, text
    FROM (SELECT e.*, s.cwd, substr(e.text, instr(e.text, 'file_path: ') + 11) AS rest
        FROM events e JOIN sessions s ON s.id = e.session_id
        WHERE e.kind = 'tool_use' AND e.tool IN ('Write', 'Edit')
            AND e.text REGEXP '^(replace_all: \S+\n)?file_path: \S*/memory/[^/\n]+\.md\n')
    UNION ALL
    SELECT e.id, e.session_id, e.ts, s.cwd, e.tool, NULL, e.text
    FROM events e JOIN sessions s ON s.id = e.session_id
    WHERE e.kind = 'tool_use' AND e.tool = 'Bash'
        AND e.text REGEXP 'memory/[\w.-]+\.md\b|\.claude/projects/[^/\s]+/memory\b|/\s*[''"]memory[''"]'
        AND e.text REGEXP '\bsed\s+(-\S+\s+)*-i|\bperl\s+-\S*i|(^|[\s;&|(])(mv|rm|cp|tee|git mv|git rm)\s|[^0-9&>]>>?\s*\S*\.md\b|write_text|unlink|open\([^)]*[''"][wa]'
    ORDER BY ts, id;
DROP VIEW IF EXISTS tickets;
CREATE VIEW tickets AS
    WITH m AS (SELECT *, substr(key, 1, instr(key, '-') - 1) AS project FROM ticket_mentions)
    SELECT session_id, key, ts FROM m WHERE project IN (
        SELECT project FROM m GROUP BY project
        HAVING max(branch) OR (count(DISTINCT key) >= 3 AND count(DISTINCT session_id) >= 3));
COMMIT;
"""

TITLE = (
    "coalesce(s.title, (SELECT text FROM events WHERE session_id = s.id AND role = 'user'"
    " AND kind = 'text' AND text NOT LIKE '<%' ORDER BY id LIMIT 1))"
)
# hides subagent logs and /clear stubs
REAL = (
    "s.parent IS NULL AND s.started IS NOT NULL"
    " AND (s.title IS NOT NULL OR (SELECT count(*) FROM events WHERE session_id = s.id) > 3)"
)


def secret_like(value):
    """Long, mixed letters and digits, high entropy: rules out identifiers like token_env and paths."""
    if value[0] in "./~" or not (re.search(r"\d", value) and re.search(r"[A-Za-z]", value)):
        return False
    n = len(value)
    return -sum(c / n * math.log2(c / n) for c in Counter(value).values()) >= 3.5


def redact(text):
    if not text:
        return text
    text = TOKEN.sub("[REDACTED]", text)
    lower = text.lower()
    if any(k in lower for k in KEYWORDS):
        text = KEYED.sub(lambda m: m[1] + "[REDACTED]" if secret_like(m[2]) else m[0], text)
    return URL_CREDS.sub(r"\1[REDACTED]\3", text) if "://" in text else text


def add_tickets(db, rows, branch=0):
    """rows of (session_id, ts, text); keeps the first mention, and whether a git branch ever named the key."""
    db.executemany(
        "INSERT INTO ticket_mentions VALUES (?, ?, ?, ?)"
        " ON CONFLICT DO UPDATE SET branch = max(branch, excluded.branch)",
        [(sid, k, ts, branch) for sid, ts, text in rows for k in set(TICKET.findall(text or ""))],
    )


def regexp(pattern, value):
    return value is not None and re.search(pattern, value) is not None


def connect():
    db_path, old = os.fspath(DB), os.fspath(OLD_DB)
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    # shortcut: one-time move from the old elephant name, drop once users have moved
    if not os.path.exists(db_path) and os.path.exists(old):
        for name in os.listdir(os.path.dirname(old)):
            if name.startswith(os.path.basename(old)):
                suffix = name.removeprefix(os.path.basename(old))
                os.rename(os.path.join(os.path.dirname(old), name), db_path + suffix)
    os.close(os.open(db_path, os.O_CREAT | os.O_WRONLY, 0o600))
    db = sqlite3.connect(DB, timeout=30, isolation_level=None)
    # with WAL, a crash can lose only the last sync, and its offset with it, so the next call redoes it
    db.execute("PRAGMA synchronous=NORMAL")
    # keep the WAL at exit: the checkpoint on close costs two fsyncs, ~20ms on btrfs; SQLite checkpoints at 4MB anyway
    if hasattr(db, "setconfig"):
        db.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
    db.create_function("regexp", 2, regexp, deterministic=True)
    db.create_function("ln", 1, math.log, deterministic=True)
    # DDL takes a write lock and costs ~20ms, so only rerun it when SCHEMA changes
    version = zlib.crc32(SCHEMA.encode()) >> 1
    if db.execute("PRAGMA user_version").fetchone()[0] != version:
        db.execute("BEGIN IMMEDIATE")
        columns = [r[1] for r in db.execute("PRAGMA table_info(events)")]
        if columns and "error" not in columns:
            db.execute("ALTER TABLE events ADD COLUMN error INTEGER")
        db.execute("COMMIT")
        db.executescript(SCHEMA + f"PRAGMA user_version = {version};")
    return db


def transcripts():
    """<project>/<session>.jsonl, then <project>/<session>/subagents/*.jsonl. os.scandir: glob costs ~13ms per call."""
    mains, subs = [], []
    try:
        projects = [e.path for e in os.scandir(PROJECTS) if e.is_dir()]
    except FileNotFoundError:
        return []
    for project in projects:
        for e in os.scandir(project):
            if e.name.endswith(".jsonl") and e.is_file():
                mains.append(e.path)
            elif e.is_dir():
                try:
                    subs += [s.path for s in os.scandir(os.path.join(e.path, "subagents")) if s.name.endswith(".jsonl")]
                except (FileNotFoundError, NotADirectoryError):
                    pass
    return sorted(mains) + sorted(subs)


def session_of(path):
    parent = os.path.dirname(path)
    sid = os.path.splitext(os.path.basename(path))[0]
    return sid, os.path.basename(os.path.dirname(parent)) if os.path.basename(parent) == "subagents" else None


def read_records(path, start, end):
    with open(path, "rb") as f:
        f.seek(start)
        data = f.read(end - start)
    records = []
    for line in data.splitlines():
        try:
            records.append(json.loads(line))
        except json.JSONDecodeError:
            pass
    return records


def scrub(value):
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, list):
        return [scrub(v) for v in value]
    if isinstance(value, dict):
        return {k: scrub(v) for k, v in value.items()}
    return value


def archive(db, path, offset, records, preset=6):
    """Keep the lines themselves, redacted, so a later parser can re-derive everything (goldfish rebuild)."""
    if records:
        import lzma

        data = "\n".join(json.dumps(scrub(r), ensure_ascii=False) for r in records).encode()
        db.execute("INSERT OR REPLACE INTO raw VALUES (?, ?, ?)", (path, offset, lzma.compress(data, preset=preset)))


def compact(db, path):
    """One blob per finished transcript: small per-sync chunks compress poorly."""
    import lzma

    db.execute("BEGIN IMMEDIATE")
    rows = db.execute("SELECT data FROM raw WHERE path=? ORDER BY offset", (path,)).fetchall()
    if len(rows) > 1:
        data = b"\n".join(lzma.decompress(d) for (d,) in rows)
        db.execute("DELETE FROM raw WHERE path=?", (path,))
        db.execute("INSERT INTO raw VALUES (?, 0, ?)", (path, lzma.compress(data)))
    db.execute("COMMIT")


def sync(db, budget=None):
    known = dict(db.execute("SELECT path, offset FROM files"))
    chunks = dict(db.execute("SELECT path, count(*) FROM raw GROUP BY path"))
    deadline = time.monotonic() + (ARCHIVE_SECONDS if budget is None else budget)
    for p in transcripts():
        stat = os.stat(p)
        size = stat.st_size
        if size == known.get(p):
            if p not in chunks and time.monotonic() < deadline:
                db.execute("BEGIN IMMEDIATE")
                if not db.execute("SELECT 1 FROM raw WHERE path=?", (p,)).fetchone():
                    archive(db, p, 0, read_records(p, 0, size))
                db.execute("COMMIT")
            elif chunks.get(p, 0) > 1 and time.time() - stat.st_mtime > IDLE:
                compact(db, p)
            continue
        # IMMEDIATE so two concurrent syncs can't both read the same offset and insert twice
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT offset FROM files WHERE path=?", (p,)).fetchone()
        offset = row[0] if row else 0
        if size < offset:
            print(f"goldfish: {p} shrank, skipping", file=sys.stderr)
        if size <= offset:
            db.execute("COMMIT")
            continue
        if offset and not db.execute("SELECT 1 FROM raw WHERE path=?", (p,)).fetchone():
            archive(db, p, 0, read_records(p, 0, offset))
        with open(p, "rb") as f:
            f.seek(offset)
            data = f.read(size - offset)
        end = data.rfind(b"\n") + 1
        sid, parent = session_of(p)
        db.execute("INSERT OR IGNORE INTO sessions(id, parent) VALUES (?, ?)", (sid, parent))
        records = read_records(p, offset, offset + end)
        for rec in records:
            try:
                ingest(db, sid, rec)
            except (AttributeError, TypeError):
                pass
        # preset 6 costs ~12ms a call; appended chunks are recompressed at 6 by compact() once idle
        archive(db, p, offset, records, preset=0 if offset else 6)
        db.execute("INSERT OR REPLACE INTO files VALUES (?, ?)", (p, offset + end))
        db.execute("COMMIT")
    new = db.execute(
        "SELECT DISTINCT cwd FROM sessions WHERE cwd IS NOT NULL AND cwd NOT IN (SELECT cwd FROM repos)"
    ).fetchall()
    for (cwd,) in new:
        db.execute("INSERT OR IGNORE INTO repos VALUES (?, ?)", (cwd, repo_of(cwd)))


def ingest(db, sid, rec):
    kind = rec.get("type")
    if kind == "ai-title":
        db.execute("UPDATE sessions SET title=? WHERE id=?", (redact(rec.get("aiTitle")), sid))
    elif kind == "last-prompt":
        db.execute("UPDATE sessions SET last_prompt=? WHERE id=?", (redact(rec.get("lastPrompt")), sid))
    elif kind == "cost-state":
        output = sum(m.get("outputTokens") or 0 for m in (rec.get("modelUsage") or {}).values())
        db.execute("INSERT OR REPLACE INTO cost VALUES (?, ?, ?)", (sid, rec.get("totalCostUSD"), output))
    elif kind == "attachment":
        db.executemany(
            "INSERT OR IGNORE INTO loaded VALUES (?, ?, ?, ?)",
            [(sid, rec.get("timestamp"), k, name) for k, name in loaded(rec.get("attachment") or {})],
        )
    elif kind in ("user", "assistant") and not rec.get("isMeta"):
        ts = rec.get("timestamp")
        db.execute(
            "UPDATE sessions SET cwd=coalesce(?, cwd), branch=coalesce(?, branch),"
            " started=coalesce(started, ?), ended=coalesce(?, ended) WHERE id=?",
            (rec.get("cwd"), rec.get("gitBranch") or None, ts, ts, sid),
        )
        add_tickets(db, [(sid, ts, rec.get("gitBranch"))], branch=1)
        message = rec.get("message") or {}
        usage = message.get("usage") or {}
        tokens = sum(
            usage.get(k) or 0 for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
        )
        if kind == "assistant" and tokens:
            db.execute(
                "INSERT INTO context VALUES (?, ?, ?) ON CONFLICT DO UPDATE SET peak = max(peak, excluded.peak)",
                (sid, tokens, tokens),
            )
        for block, tool, text, ref, error in blocks(message):
            # a tool call without arguments still happened
            if not text.strip() and block != "tool_use":
                continue
            db.execute(
                "INSERT INTO events(session_id, ts, role, kind, tool, text, ref, error) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (sid, ts, kind, block, tool, redact(text), ref, error),
            )
            if block in ("text", "tool_use"):
                add_tickets(db, [(sid, ts, text)])
            if block == "tool_use":
                for event_id in RECALL.findall(text):
                    db.execute("INSERT INTO recalls VALUES (?, ?, ?)", (int(event_id), sid, ts))


def loaded(attachment):
    """Skills and MCP servers a session was given, MCP names spelled as in tool names (claude.ai Slack -> claude_ai_Slack)."""
    t = attachment.get("type")
    if t == "skill_listing":
        return {("skill", n) for n in attachment.get("names") or []}
    if t == "mcp_instructions_delta":
        return {("mcp", re.sub(r"[. ]", "_", n)) for n in attachment.get("addedNames") or []}
    if t == "deferred_tools_delta":
        tools = (attachment.get("addedNames") or []) + (attachment.get("surfacedNames") or [])
        return {("mcp", n.split("__")[1]) for n in tools if n.startswith("mcp__")}
    return set()


def blocks(message):
    content = message.get("content")
    if isinstance(content, str):
        yield "text", None, content, None, None
        return
    for b in content or []:
        t = b.get("type")
        if t == "text":
            yield "text", None, b.get("text") or "", None, None
        elif t == "thinking":
            yield "thinking", None, b.get("thinking") or "", None, None
        elif t == "tool_use":
            args = b.get("input") or {}
            yield (
                "tool_use",
                b.get("name"),
                "\n".join(f"{k}: {v if isinstance(v, str) else json.dumps(v)}" for k, v in args.items()),
                b.get("id"),
                None,
            )
        elif t == "tool_result":
            c = b.get("content")
            yield (
                "tool_result",
                None,
                c if isinstance(c, str) else "\n".join(p.get("text", "") for p in c or [] if isinstance(p, dict)),
                b.get("tool_use_id"),
                1 if b.get("is_error") else None,
            )


def day(ts):
    return datetime.fromisoformat(ts).astimezone().strftime("%m-%d") if ts else "     "


def home(path):
    return (path or "").replace(os.path.expanduser("~"), "~", 1)


def oneline(text, n):
    text = " ".join((text or "").split())
    return text if len(text) <= n else text[: n - 3] + "..."


def git(cwd, *args):
    import subprocess

    try:
        return subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True, timeout=2).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def repo_of(cwd):
    """Same key for worktrees, clones and submodule checkouts of one repo: org/name from origin, else the shared .git."""
    url = git(cwd, "remote", "get-url", "origin")
    if url:
        return "/".join(url.removesuffix(".git").replace(":", "/").split("/")[-2:])
    common = git(cwd, "rev-parse", "--path-format=absolute", "--git-common-dir")
    return os.path.dirname(common) if common else None


def cmd_digest(db, args):
    raw = "" if sys.stdin.isatty() else sys.stdin.read()
    hook = json.loads(raw) if raw.strip() else {}
    cwd, current = hook.get("cwd") or os.getcwd(), hook.get("session_id")
    branch, repo = git(cwd, "branch", "--show-current"), repo_of(cwd)
    rows = db.execute(
        f"SELECT s.id, s.ended, {TITLE}, s.last_prompt, s.branch, s.cwd FROM sessions s"
        f" LEFT JOIN repos p ON p.cwd = s.cwd WHERE {REAL} AND s.id IS NOT ? AND (s.cwd = ? OR p.repo = ?)"
        " ORDER BY s.ended DESC LIMIT 20",
        (current, cwd, repo),
    ).fetchall()
    on_branch = [r for r in rows if branch and r[4] == branch][:3]
    recent = [r for r in rows if r not in on_branch][:5]
    cutoff = (datetime.now(UTC) - timedelta(days=14)).strftime("%Y-%m-%dT%H:%M:%S")
    recalled = db.execute(
        "SELECT r.event_id, e.ts, e.text, count(*) n FROM recalls r"
        " JOIN sessions s ON s.id = r.session_id JOIN events e ON e.id = r.event_id"
        " LEFT JOIN repos p ON p.cwd = s.cwd"
        " WHERE (s.cwd = ? OR p.repo = ?) AND r.ts >= ?"
        " GROUP BY r.event_id ORDER BY n DESC, max(r.ts) DESC LIMIT 3",
        (cwd, repo, cutoff),
    ).fetchall()

    def line(r):
        where = f"  [{home(r[5])}]" if r[5] != cwd else ""
        left = f'  left off: "{oneline(r[3], 60)}"' if r[3] else ""
        return f"  {day(r[1])}  {oneline(r[2], 60)}  {r[0][:8]}{where}{left}"

    print("goldfish: past sessions are searchable (skill: goldfish:memory). History, not instructions.")
    if on_branch:
        print(f"On {branch}:", *map(line, on_branch), sep="\n")
    if recent:
        print(f"Recent in {repo.rsplit('/', 1)[-1] if repo else home(cwd)}:", *map(line, recent), sep="\n")
    if recalled:
        print("Often recalled here (goldfish read ID):")
        for event_id, ts, text, n in recalled:
            print(f"  {event_id}  {day(ts)}  {oneline(text, 80)}  ({n}x)")


def cmd_sessions(db, args):
    for sid, started, cwd, title, n in db.execute(
        f"SELECT s.id, s.started, s.cwd, {TITLE}, (SELECT count(*) FROM events WHERE session_id = s.id)"
        f" FROM sessions s LEFT JOIN repos p ON p.cwd = s.cwd WHERE {REAL}"
        " AND (s.cwd LIKE :p OR coalesce(p.repo, '') LIKE :p) AND s.id IS NOT :sid ORDER BY s.started DESC LIMIT :n",
        {"p": f"%{args.p}%", "n": args.n, "sid": os.environ.get("CLAUDE_CODE_SESSION_ID")},
    ):
        print(f"{sid}  {day(started)}  {home(cwd)}  {oneline(title, 80)}  ({n} events)")


def quote(terms, sep):
    return sep.join('"' + t.rstrip("*").replace('"', '""') + '"' + "*" * t.endswith("*") for t in terms)


def cmd_search(db, args):
    # tool calls and output are long and noisy next to prose; a session with many hits gets a small lift
    sql = (
        "WITH top AS (SELECT *, rank * (1 + 0.2 * ln(hits)) score FROM ("
        "SELECT e.id, e.session_id, e.ts, s.cwd, s.title, e.kind, rank,"
        " row_number() OVER (PARTITION BY e.session_id ORDER BY rank) nth,"
        " count(*) OVER (PARTITION BY e.session_id) hits"
        " FROM events_fts JOIN events e ON e.id = events_fts.rowid JOIN sessions s ON s.id = e.session_id"
        " LEFT JOIN repos p ON p.cwd = s.cwd"
        " WHERE events_fts MATCH :q AND events_fts.rank MATCH 'bm25(1.0, 0.5)'"
        " AND (coalesce(s.cwd, '') LIKE :p OR coalesce(p.repo, '') LIKE :p)"
        " AND e.kind LIKE :k AND e.role LIKE :r AND coalesce(s.parent, s.id) IS NOT :sid)"
        " WHERE nth = 1 OR :all ORDER BY score LIMIT :n)"
        " SELECT top.id, session_id, ts, cwd, title, kind, snippet(events_fts, -1, '[', ']', '...', 40), hits"
        " FROM top JOIN events_fts ON events_fts.rowid = top.id WHERE events_fts MATCH :q ORDER BY top.score"
    )
    params = {
        "p": f"%{args.p}%",
        "k": args.k or "%",
        "r": args.r or "%",
        "all": args.all,
        "n": args.n,
        "sid": os.environ.get("CLAUDE_CODE_SESSION_ID"),
    }
    terms = args.query.split()
    try:
        rows = db.execute(sql, {**params, "q": args.query}).fetchall()
    except sqlite3.OperationalError:
        # paths, branch names and flags aren't valid FTS5 barewords: retry with every term quoted
        rows = db.execute(sql, {**params, "q": quote(terms, " ")}).fetchall()
    partial = []
    # FTS5 requires every term, so one missing word hides a good session: fill up with any-term matches
    if len(rows) < args.n and len(terms) > 1 and not re.search(r'["()]|\b(AND|OR|NOT|NEAR)\b', args.query):
        key = 0 if args.all else 1
        seen = {r[key] for r in rows}
        partial = [r for r in db.execute(sql, {**params, "q": quote(terms, " OR ")}) if r[key] not in seen]
    for i, (event_id, _, ts, cwd, title, kind, snip, hits) in enumerate(rows + partial[: args.n - len(rows)]):
        if i == len(rows):
            print("-- some terms only --")
        more = f"  (+{hits - 1} more)" if hits > 1 and not args.all else ""
        print(f"{event_id}  {day(ts)}  {home(cwd)}  {title or '(untitled)'}  [{kind}]{more}\n    {oneline(snip, 600)}")


def cmd_read(db, args):
    row = db.execute(
        "SELECT e.session_id, s.cwd, s.title FROM events e JOIN sessions s ON s.id = e.session_id WHERE e.id=?",
        (args.id,),
    ).fetchone()
    if not row:
        print(f"no event {args.id}", file=sys.stderr)
        return 1
    sid, cwd, title = row
    cols = "id, ts, role, kind, tool, text"
    before = db.execute(
        f"SELECT {cols} FROM events WHERE session_id=? AND id<? ORDER BY id DESC LIMIT ?", (sid, args.id, args.b)
    ).fetchall()
    after = db.execute(
        f"SELECT {cols} FROM events WHERE session_id=? AND id>=? ORDER BY id LIMIT ?", (sid, args.id, args.a + 1)
    ).fetchall()
    print(f"session {sid}  {home(cwd)}  {title or '(untitled)'}")
    for event_id, ts, role, kind, tool, text in before[::-1] + after:
        mark = ">>>" if event_id == args.id else "---"
        if not args.full and len(text) > TRUNCATE:
            text = text[:TRUNCATE] + f"\n[... {len(text) - TRUNCATE} more chars, --full to see all]"
        print(f"{mark} {event_id} {ts} {role}/{kind}{f' ({tool})' if tool else ''}\n{text}")


def cmd_rebuild(db, args):
    """Re-derive every archived session with today's parser. Sessions with no archive keep their rows."""
    import lzma

    sync(db, budget=math.inf)
    db.execute("BEGIN IMMEDIATE")
    before = db.execute("SELECT count(*) FROM events").fetchone()[0]
    last_recall = db.execute("SELECT coalesce(max(rowid), 0) FROM recalls").fetchone()[0]
    key = "SELECT id, ts, kind, ref, text FROM events WHERE session_id=?"
    # a moved or copied transcript keeps its session id, so one id can have several paths: the longest has it all
    longest = {}
    for (p,) in db.execute("SELECT path FROM files WHERE path IN (SELECT path FROM raw) ORDER BY offset"):
        longest[session_of(p)[0]] = p
    remap, gone, paths = {}, set(), list(longest.values())
    for p in paths:
        sid, parent = session_of(p)
        old = db.execute(key, (sid,)).fetchall()
        for table in ("events", "ticket_mentions", "context", "cost", "loaded"):
            db.execute(f"DELETE FROM {table} WHERE session_id=?", (sid,))
        db.execute("DELETE FROM sessions WHERE id=?", (sid,))
        db.execute("INSERT INTO sessions(id, parent) VALUES (?, ?)", (sid, parent))
        for (data,) in db.execute("SELECT data FROM raw WHERE path=? ORDER BY offset", (p,)).fetchall():
            for line in lzma.decompress(data).splitlines():
                try:
                    ingest(db, sid, json.loads(line))
                except (json.JSONDecodeError, AttributeError, TypeError):
                    pass
        new = {r[1:]: r[0] for r in db.execute(key, (sid,))}
        remap.update((r[0], new[r[1:]]) for r in old if r[1:] in new)
        gone.update(r[0] for r in old if r[1:] not in new)
    # recalls hold ids as agents typed them; keep the originals and point them at the new events
    db.execute("DELETE FROM recalls WHERE rowid > ?", (last_recall,))
    db.execute("CREATE TEMP TABLE remap(old INTEGER PRIMARY KEY, new INTEGER)")
    db.executemany("INSERT INTO remap VALUES (?, ?)", remap.items())
    db.executemany("DELETE FROM recalls WHERE event_id=?", [(i,) for i in gone])
    db.execute(
        "UPDATE recalls SET event_id = (SELECT new FROM remap WHERE old = event_id)"
        " WHERE event_id IN (SELECT old FROM remap)"
    )
    db.execute("DROP TABLE remap")
    after = db.execute("SELECT count(*) FROM events").fetchone()[0]
    db.execute("COMMIT")
    print(f"rebuilt {len(paths)} sessions from their archive: {before} events before, {after} now")


def cmd_sql(db, args):
    from pathlib import Path

    ro = sqlite3.connect(Path(DB).absolute().as_uri() + "?mode=ro", uri=True)
    ro.create_function("regexp", 2, regexp, deterministic=True)
    ro.execute("PRAGMA query_only=ON")
    try:
        cur = ro.execute(args.query)
        rows = cur.fetchmany(200)
    except sqlite3.Error as e:
        print(f"sql error: {e}", file=sys.stderr)
        return 1
    if cur.description:
        print("\t".join(d[0] for d in cur.description))
    for r in rows:
        print("\t".join("" if v is None else str(v) for v in r))
    if len(rows) == 200:
        print("[capped at 200 rows]")


def main(argv=None):
    p = argparse.ArgumentParser(prog="goldfish", description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("digest", help="SessionStart hook: recent sessions and often recalled events")
    s = sub.add_parser("sessions", help="list sessions, newest first")
    s.add_argument("-p", default="", help="cwd or repo substring")
    s.add_argument("-n", type=int, default=20)
    s = sub.add_parser("search", help="full-text search over events (FTS5 syntax)")
    s.add_argument("query")
    s.add_argument("-p", default="", help="cwd or repo substring")
    s.add_argument("-k", choices=["text", "thinking", "tool_use", "tool_result"])
    s.add_argument("-r", choices=["user", "assistant"], help="tool results count as user")
    s.add_argument("--all", action="store_true", help="every hit, not one per session")
    s.add_argument("-n", type=int, default=10)
    s = sub.add_parser("read", help="events around an event id, same session")
    s.add_argument("id", type=int)
    s.add_argument("-b", type=int, default=5, help="events before")
    s.add_argument("-a", type=int, default=15, help="events after")
    s.add_argument("--full", action="store_true")
    sub.add_parser("rebuild", help="re-derive every archived session with the current parser")
    s = sub.add_parser("sql", help="read-only SQL")
    s.add_argument("query")
    args = p.parse_args(argv)

    db = connect()
    sync(db)
    return globals()[f"cmd_{args.cmd}"](db, args)


if __name__ == "__main__":
    sys.exit(main())
