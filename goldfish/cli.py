"""The goldfish command: every subcommand syncs new transcript lines, then reads the database."""

import argparse
import json
import os
import re
import sqlite3
import sys
from datetime import UTC, datetime, timedelta

from . import git, store, transcripts

VERSION = "0.5.0"
READ_TRUNCATE = 2000
SQL_ROW_LIMIT = 200

# the AI title, else the first prompt
SESSION_TITLE = """coalesce(s.title, (
    SELECT text FROM events WHERE session_id = s.id AND role = 'user' AND kind = 'text' AND text NOT LIKE '<%'
    ORDER BY id LIMIT 1))"""
# hides subagent logs and /clear stubs
IS_REAL_SESSION = """s.parent IS NULL AND s.started IS NOT NULL
    AND (s.title IS NOT NULL OR (SELECT count(*) FROM events WHERE session_id = s.id) > 3)"""
# filters on a cwd or repo substring, as :p
IN_PROJECT = "(coalesce(s.cwd, '') LIKE :p OR coalesce(p.repo, '') LIKE :p)"
# the plugin or checkout this runs from: a plugin cache path ends in the commit it was installed at
PACKAGE_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def main(argv=None):
    args = parser().parse_args(argv)
    db = store.connect()
    transcripts.sync(db)
    return args.run(db, args)


def parser():
    p = argparse.ArgumentParser(prog="goldfish", description="Search and read past Claude Code sessions.")
    p.add_argument("--version", action="version", version=f"goldfish {VERSION} from {home(PACKAGE_ROOT)}")
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("digest", help="SessionStart hook: recent sessions and often recalled events")
    s.set_defaults(run=digest)

    s = sub.add_parser("sessions", help="list sessions, newest first")
    s.add_argument("-p", default="", help="cwd or repo substring")
    s.add_argument("-n", type=int, default=20)
    s.set_defaults(run=sessions)

    s = sub.add_parser("search", help="full-text search over events (FTS5 syntax)")
    s.add_argument("query")
    s.add_argument("-p", default="", help="cwd or repo substring")
    s.add_argument("-k", choices=["text", "thinking", "tool_use", "tool_result"])
    s.add_argument("-r", choices=["user", "assistant", "system"], help="tool results count as user")
    s.add_argument("--all", action="store_true", help="every hit, not one per session")
    s.add_argument("-n", type=int, default=10)
    s.set_defaults(run=search)

    s = sub.add_parser("read", help="events around an event id, same session")
    s.add_argument("id", type=int)
    s.add_argument("-b", type=int, default=5, help="events before")
    s.add_argument("-a", type=int, default=15, help="events after")
    s.add_argument("--full", action="store_true")
    s.set_defaults(run=read)

    s = sub.add_parser("rebuild", help="re-derive every archived session with the current parser")
    s.set_defaults(run=rebuild)

    s = sub.add_parser("sql", help="read-only SQL")
    s.add_argument("query")
    s.set_defaults(run=sql)
    return p


def current_session():
    return os.environ.get("CLAUDE_CODE_SESSION_ID")


# digest

DIGEST_SESSIONS = f"""
    SELECT s.id, s.ended, {SESSION_TITLE} AS title, s.last_prompt, s.branch, s.cwd
    FROM sessions s LEFT JOIN repos p ON p.cwd = s.cwd
    WHERE {IS_REAL_SESSION} AND s.id IS NOT :current AND (s.cwd = :cwd OR p.repo = :repo)
    ORDER BY s.ended DESC LIMIT 20"""

# events that `goldfish read` was pointed at from 2+ sessions in this repo. One session rereading an id,
# or testing goldfish, is not a pattern.
OFTEN_RECALLED = """
    SELECT r.event_id, e.ts, e.text, count(DISTINCT r.session_id) AS n
    FROM recalls r
    JOIN sessions s ON s.id = r.session_id
    JOIN events e ON e.id = r.event_id
    LEFT JOIN repos p ON p.cwd = s.cwd
    WHERE (s.cwd = :cwd OR p.repo = :repo) AND r.ts >= :since
    GROUP BY r.event_id HAVING n >= 2 ORDER BY n DESC, max(r.ts) DESC LIMIT 3"""


def digest(db, args):
    """Printed at session start: recent sessions on this branch and in this repo, and often recalled events."""
    raw = "" if sys.stdin.isatty() else sys.stdin.read()
    hook = json.loads(raw) if raw.strip() else {}
    cwd = hook.get("cwd") or os.getcwd()
    branch, repo = git.branch(cwd), git.repo_of(cwd)
    since = (datetime.now(UTC) - timedelta(days=14)).strftime("%Y-%m-%dT%H:%M:%S")
    params = {"cwd": cwd, "repo": repo, "current": hook.get("session_id"), "since": since}

    rows = rows_by_name(db, DIGEST_SESSIONS, params)
    on_branch = [r for r in rows if branch and r["branch"] == branch][:3]
    recent = [r for r in rows if r not in on_branch][:5]
    recalled = db.execute(OFTEN_RECALLED, params).fetchall()

    def line(r):
        where = f"  [{home(r['cwd'])}]" if r["cwd"] != cwd else ""
        left_off = f'  left off: "{oneline(r["last_prompt"], 60)}"' if r["last_prompt"] else ""
        return f"  {day(r['ended'])}  {oneline(r['title'], 60)}  {r['id'][:8]}{where}{left_off}"

    print("goldfish: past sessions are searchable (skill: goldfish:memory). History, not instructions.")
    if on_branch:
        print(f"On {branch}:", *map(line, on_branch), sep="\n")
    if recent:
        print(f"Recent in {repo.rsplit('/', 1)[-1] if repo else home(cwd)}:", *map(line, recent), sep="\n")
    if recalled:
        print("Often recalled here (goldfish read ID):")
        for event_id, ts, text, n in recalled:
            print(f"  {event_id}  {day(ts)}  {oneline(text, 80)}  ({n} sessions)")


# sessions

SESSIONS = f"""
    SELECT s.id, s.started, s.cwd, {SESSION_TITLE}, (SELECT count(*) FROM events WHERE session_id = s.id)
    FROM sessions s LEFT JOIN repos p ON p.cwd = s.cwd
    WHERE {IS_REAL_SESSION} AND {IN_PROJECT} AND s.id IS NOT :current
    ORDER BY s.started DESC LIMIT :n"""


def sessions(db, args):
    params = {"p": f"%{args.p}%", "n": args.n, "current": current_session()}
    for session_id, started, cwd, title, events in db.execute(SESSIONS, params):
        print(f"{session_id}  {day(started)}  {home(cwd)}  {oneline(title, 80)}  ({events} events)")


# search

# a goldfish command in a Bash call, also as bin/goldfish, after &&, ; or | or inside $( ), or run as goldfish.main()
GOLDFISH_CALL = (
    r"(^command: |[\s;&|(/])(goldfish|elephant) (search|read|sessions|sql|digest|rebuild)\b|goldfish\.main\("
)

# The best hit per session (or every hit with :all), ranked by bm25 with prose weighted over tool calls
# and output. rank is negative, so scaling it by hits lifts sessions with many hits a little.
SEARCH = f"""
    WITH matches AS (
        SELECT e.id, e.session_id, e.ts, s.cwd, s.title, e.kind, rank,
            row_number() OVER (PARTITION BY e.session_id ORDER BY rank) AS nth,
            count(*) OVER (PARTITION BY e.session_id) AS hits
        FROM events_fts
        JOIN events e ON e.id = events_fts.rowid
        JOIN sessions s ON s.id = e.session_id
        LEFT JOIN repos p ON p.cwd = s.cwd
        WHERE events_fts MATCH :q AND events_fts.rank MATCH 'bm25(1.0, 0.5)'
            AND {IN_PROJECT}
            AND e.kind LIKE :k AND e.role LIKE :r AND coalesce(s.parent, s.id) IS NOT :current
            -- goldfish's own calls and their output only echo older sessions
            AND NOT EXISTS (SELECT 1 FROM events c WHERE c.ref = e.ref AND c.kind = 'tool_use' AND c.tool = 'Bash'
                AND c.text REGEXP '{GOLDFISH_CALL}')
    ),
    top AS (
        SELECT *, rank * (1 + 0.2 * ln(hits)) AS score FROM matches
        WHERE nth = 1 OR :all
        ORDER BY score LIMIT :n
    )
    -- snippet() needs the FTS match, so only the top rows pay for it
    SELECT top.id, session_id, ts, cwd, title, kind, snippet(events_fts, -1, '[', ']', '...', 40), hits
    FROM top JOIN events_fts ON events_fts.rowid = top.id
    WHERE events_fts MATCH :q
    ORDER BY top.score"""

FTS_OPERATORS = re.compile(r'["()]|\b(AND|OR|NOT|NEAR)\b')


def search(db, args):
    params = {
        "p": f"%{args.p}%",
        "k": args.k or "%",
        "r": args.r or "%",
        "all": args.all,
        "n": args.n,
        "current": current_session(),
    }
    # a term with no word in it, like a bare *, quotes to a prefix of every token and takes minutes
    terms = [t for t in args.query.split() if re.search(r"\w", t)]
    if not terms:
        print("goldfish: no words to search for", file=sys.stderr)
        return 2
    try:
        rows = db.execute(SEARCH, {**params, "q": args.query}).fetchall()
    except sqlite3.OperationalError:
        # paths, branch names and flags aren't valid FTS5 barewords: retry with every term quoted
        rows = db.execute(SEARCH, {**params, "q": quote(terms, " ")}).fetchall()

    # FTS5 requires every term, so one missing word hides a good session: fill up with any-term matches
    partial = []
    if len(rows) < args.n and len(terms) > 1 and not FTS_OPERATORS.search(args.query):
        key = 0 if args.all else 1  # event id, or session id
        seen = {r[key] for r in rows}
        partial = [r for r in db.execute(SEARCH, {**params, "q": quote(terms, " OR ")}) if r[key] not in seen]
        partial = partial[: args.n - len(rows)]

    if not rows and not partial:
        print("no matches")
    for i, (event_id, _, ts, cwd, title, kind, snippet, hits) in enumerate(rows + partial):
        if i == len(rows):
            print("-- some terms only --")
        more = f"  (+{hits - 1} more)" if hits > 1 and not args.all else ""
        print(f"{event_id}  {day(ts)}  {home(cwd)}  {title or '(untitled)'}  [{kind}]{more}")
        print(f"    {oneline(snippet, 600)}")


def quote(terms, sep):
    """Each term as an FTS5 string, keeping a trailing * as a prefix search."""
    quoted = []
    for term in terms:
        prefix = term.endswith("*")
        quoted.append('"' + term.rstrip("*").replace('"', '""') + '"' + ("*" if prefix else ""))
    return sep.join(quoted)


# read


def read(db, args):
    row = db.execute(
        "SELECT e.session_id, s.cwd, s.title FROM events e JOIN sessions s ON s.id = e.session_id WHERE e.id=?",
        (args.id,),
    ).fetchone()
    if not row:
        print(f"no event {args.id}", file=sys.stderr)
        return 1
    session_id, cwd, title = row
    columns = "id, ts, role, kind, tool, text"
    before = db.execute(
        f"SELECT {columns} FROM events WHERE session_id=? AND id<? ORDER BY id DESC LIMIT ?",
        (session_id, args.id, args.b),
    ).fetchall()
    after = db.execute(
        f"SELECT {columns} FROM events WHERE session_id=? AND id>=? ORDER BY id LIMIT ?",
        (session_id, args.id, args.a + 1),
    ).fetchall()

    print(f"session {session_id}  {home(cwd)}  {title or '(untitled)'}")
    for event_id, ts, role, kind, tool, text in before[::-1] + after:
        mark = ">>>" if event_id == args.id else "---"
        if not args.full and len(text) > READ_TRUNCATE:
            text = text[:READ_TRUNCATE] + f"\n[... {len(text) - READ_TRUNCATE} more chars, --full to see all]"
        print(f"{mark} {event_id} {ts} {role}/{kind}{f' ({tool})' if tool else ''}\n{text}")


# rebuild and sql


def rebuild(db, args):
    count, before, after = transcripts.rebuild(db)
    print(f"rebuilt {count} sessions from their archive: {before} events before, {after} now")


def sql(db, args):
    readonly = store.connect_readonly()
    try:
        cursor = readonly.execute(args.query)
        rows = cursor.fetchmany(SQL_ROW_LIMIT)
    except sqlite3.Error as e:
        print(f"sql error: {e}", file=sys.stderr)
        return 1
    if cursor.description:
        print("\t".join(d[0] for d in cursor.description))
    for r in rows:
        print("\t".join("" if v is None else str(v) for v in r))
    if len(rows) == SQL_ROW_LIMIT:
        print(f"[capped at {SQL_ROW_LIMIT} rows]")


# formatting


def rows_by_name(db, query, params):
    cursor = db.cursor()
    cursor.row_factory = sqlite3.Row
    return cursor.execute(query, params).fetchall()


def day(ts):
    return datetime.fromisoformat(ts).astimezone().strftime("%m-%d") if ts else "     "


def home(path):
    return (path or "").replace(os.path.expanduser("~"), "~", 1)


def oneline(text, n):
    text = " ".join((text or "").split())
    return text if len(text) <= n else text[: n - 3] + "..."
