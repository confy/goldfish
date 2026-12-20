"""Copying Claude Code transcripts into the database: new lines on every call, and a full rebuild on request.

Each transcript is read from the byte offset where the last sync stopped. Its lines are also archived,
redacted and lzma-compressed, so rebuild can re-derive every session after Claude Code deletes the file.
lzma is imported where it's used: it costs a few ms and most calls only append a little.
"""

import json
import math
import os
import sys
import time

from . import git, ingest
from .redact import redact_json

PROJECTS = os.path.expanduser(os.environ.get("GOLDFISH_PROJECTS", "~/.claude/projects"))
# seconds per call spent archiving transcripts indexed before goldfish kept raw lines
ARCHIVE_SECONDS = 2
# a transcript untouched this long is finished, and its archive chunks get merged into one
IDLE_SECONDS = 86400


def sync(db, budget=None):
    """Ingest new lines from every transcript, then spend up to budget seconds catching up on the archive."""
    offsets = dict(db.execute("SELECT path, offset FROM files"))
    chunks = dict(db.execute("SELECT path, count(*) FROM raw GROUP BY path"))
    deadline = time.monotonic() + (ARCHIVE_SECONDS if budget is None else budget)
    for path in find():
        stat = os.stat(path)
        if stat.st_size != offsets.get(path):
            add_new_lines(db, path, stat.st_size)
        elif path not in chunks:
            if time.monotonic() < deadline:
                backfill_archive(db, path, stat.st_size)
        elif chunks[path] > 1 and time.time() - stat.st_mtime > IDLE_SECONDS:
            compact_archive(db, path)
    add_repos(db)


def find():
    """<project>/<session>.jsonl, then <project>/<session>/subagents/*.jsonl. os.scandir: glob costs ~13ms per call."""
    mains, subagents = [], []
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
                    folder = os.scandir(os.path.join(e.path, "subagents"))
                except (FileNotFoundError, NotADirectoryError):
                    continue
                subagents += [s.path for s in folder if s.name.endswith(".jsonl")]
    return sorted(mains) + sorted(subagents)


def session_of(path):
    """(session id, parent session id) from a transcript path. Only subagent logs have a parent."""
    folder = os.path.dirname(path)
    session_id = os.path.splitext(os.path.basename(path))[0]
    if os.path.basename(folder) == "subagents":
        return session_id, os.path.basename(os.path.dirname(folder))
    return session_id, None


def add_new_lines(db, path, size):
    # IMMEDIATE so two concurrent syncs can't both read the same offset and insert twice
    db.execute("BEGIN IMMEDIATE")
    row = db.execute("SELECT offset FROM files WHERE path=?", (path,)).fetchone()
    offset = row[0] if row else 0
    if size < offset:
        print(f"goldfish: {path} shrank, skipping", file=sys.stderr)
    if size <= offset:
        db.execute("COMMIT")
        return
    if offset and not is_archived(db, path):
        archive(db, path, 0, read_lines(path, 0, offset))
    # stop at the last newline: Claude Code may be halfway through writing the next line
    data = read_bytes(path, offset, size)
    end = data.rfind(b"\n") + 1
    records = parse_lines(data[:end])
    session_id, parent = session_of(path)
    db.execute("INSERT OR IGNORE INTO sessions(id, parent) VALUES (?, ?)", (session_id, parent))
    ingest.add_records(db, session_id, records)
    # preset 6 costs ~12ms a call; appended chunks are recompressed at 6 once the transcript is idle
    archive(db, path, offset, records, preset=0 if offset else 6)
    db.execute("INSERT OR REPLACE INTO files VALUES (?, ?)", (path, offset + end))
    db.execute("COMMIT")


def read_bytes(path, start, end):
    with open(path, "rb") as f:
        f.seek(start)
        return f.read(end - start)


def read_lines(path, start, end):
    return parse_lines(read_bytes(path, start, end))


def parse_lines(data):
    records = []
    for line in data.splitlines():
        try:
            records.append(json.loads(line))
        except json.JSONDecodeError:
            pass
    return records


def add_repos(db):
    new = db.execute("SELECT DISTINCT cwd FROM sessions WHERE cwd IS NOT NULL AND cwd NOT IN (SELECT cwd FROM repos)")
    for (cwd,) in new.fetchall():
        db.execute("INSERT OR IGNORE INTO repos VALUES (?, ?)", (cwd, git.repo_of(cwd)))


# The archive


def archive(db, path, offset, records, preset=6):
    if not records:
        return
    import lzma

    data = "\n".join(json.dumps(redact_json(r), ensure_ascii=False) for r in records).encode()
    db.execute("INSERT OR REPLACE INTO raw VALUES (?, ?, ?)", (path, offset, lzma.compress(data, preset=preset)))


def is_archived(db, path):
    return db.execute("SELECT 1 FROM raw WHERE path=?", (path,)).fetchone() is not None


def backfill_archive(db, path, size):
    """Archive a transcript that was ingested before goldfish kept lines."""
    db.execute("BEGIN IMMEDIATE")
    if not is_archived(db, path):
        archive(db, path, 0, read_lines(path, 0, size))
    db.execute("COMMIT")


def compact_archive(db, path):
    """Merge a finished transcript's chunks into one blob: small per-sync chunks compress poorly."""
    import lzma

    db.execute("BEGIN IMMEDIATE")
    chunks = db.execute("SELECT data FROM raw WHERE path=? ORDER BY offset", (path,)).fetchall()
    if len(chunks) > 1:
        data = b"\n".join(lzma.decompress(d) for (d,) in chunks)
        db.execute("DELETE FROM raw WHERE path=?", (path,))
        db.execute("INSERT INTO raw VALUES (?, 0, ?)", (path, lzma.compress(data)))
    db.execute("COMMIT")


def archived_lines(db, path):
    import lzma

    for (data,) in db.execute("SELECT data FROM raw WHERE path=? ORDER BY offset", (path,)).fetchall():
        yield from parse_lines(lzma.decompress(data))


# Rebuild

# an event's id, then what makes it the same event before and after a rebuild
EVENT_IDENTITY = "SELECT id, ts, kind, ref, text FROM events WHERE session_id=?"
SESSION_TABLES = ("events", "ticket_mentions", "context", "cost", "loaded")


def rebuild(db):
    """Re-derive every archived session with today's parser. Sessions with no archive keep their rows.

    Returns (sessions rebuilt, events before, events after).
    """
    sync(db, budget=math.inf)
    db.execute("BEGIN IMMEDIATE")
    events_before = count_events(db)
    last_recall = db.execute("SELECT coalesce(max(rowid), 0) FROM recalls").fetchone()[0]
    new_ids, gone = {}, set()
    paths = archived_paths(db)
    for path in paths:
        moved, lost = rebuild_session(db, path)
        new_ids.update(moved)
        gone.update(lost)
    # rebuilding re-adds every recall: keep the originals instead, as agents typed them, and point them at the new ids
    db.execute("DELETE FROM recalls WHERE rowid > ?", (last_recall,))
    repoint_recalls(db, new_ids, gone)
    events_after = count_events(db)
    db.execute("COMMIT")
    return len(paths), events_before, events_after


def count_events(db):
    return db.execute("SELECT count(*) FROM events").fetchone()[0]


def archived_paths(db):
    """One archived transcript per session. A moved or copied transcript keeps its session id: the longest has it all."""
    longest = {}
    for (path,) in db.execute("SELECT path FROM files WHERE path IN (SELECT path FROM raw) ORDER BY offset"):
        longest[session_of(path)[0]] = path
    return list(longest.values())


def rebuild_session(db, path):
    """Replace a session's rows with ones parsed from its archive. Returns ({old id: new id}, old ids with no match)."""
    session_id, parent = session_of(path)
    old = db.execute(EVENT_IDENTITY, (session_id,)).fetchall()
    for table in SESSION_TABLES:
        db.execute(f"DELETE FROM {table} WHERE session_id=?", (session_id,))
    db.execute("DELETE FROM sessions WHERE id=?", (session_id,))
    db.execute("INSERT INTO sessions(id, parent) VALUES (?, ?)", (session_id, parent))
    ingest.add_records(db, session_id, archived_lines(db, path))
    new = {row[1:]: row[0] for row in db.execute(EVENT_IDENTITY, (session_id,))}
    moved = {row[0]: new[row[1:]] for row in old if row[1:] in new}
    lost = {row[0] for row in old if row[1:] not in new}
    return moved, lost


def repoint_recalls(db, new_ids, gone):
    db.executemany("DELETE FROM recalls WHERE event_id=?", [(i,) for i in gone])
    db.execute("CREATE TEMP TABLE remap(old INTEGER PRIMARY KEY, new INTEGER)")
    db.executemany("INSERT INTO remap VALUES (?, ?)", new_ids.items())
    db.execute(
        "UPDATE recalls SET event_id = (SELECT new FROM remap WHERE old = event_id) WHERE event_id IN (SELECT old FROM remap)"
    )
    db.execute("DROP TABLE remap")
