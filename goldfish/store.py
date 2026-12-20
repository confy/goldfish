"""The SQLite database: where it lives, opening it, and keeping its schema current."""

import math
import os
import re
import sqlite3
import zlib

from . import changes
from .ingest import is_harness

DB = os.path.expanduser(os.environ.get("GOLDFISH_DB", "~/.local/share/goldfish/goldfish.db"))
OLD_DB = os.path.expanduser("~/.local/share/elephant/elephant.db")

with open(os.path.join(os.path.dirname(__file__), "schema.sql")) as f:
    SCHEMA = f.read()


def connect():
    """Open the database for reading and writing, creating it or updating its schema first if needed."""
    path = os.fspath(DB)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    move_old_db(path)
    # create it owner-only: transcripts hold whatever tools printed
    os.close(os.open(path, os.O_CREAT | os.O_WRONLY, 0o600))
    db = sqlite3.connect(path, timeout=30, isolation_level=None)
    # with WAL, a crash can lose only the last sync, and its offset with it, so the next call redoes it
    db.execute("PRAGMA synchronous=NORMAL")
    # keep the WAL at exit: the checkpoint on close costs two fsyncs, ~20ms on btrfs; SQLite checkpoints at 4MB anyway
    if hasattr(db, "setconfig"):
        db.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
    add_functions(db)
    apply_schema(db)
    return db


def connect_readonly():
    from pathlib import Path

    db = sqlite3.connect(Path(DB).absolute().as_uri() + "?mode=ro", uri=True)
    add_functions(db)
    db.execute("PRAGMA query_only=ON")
    return db


def add_functions(db):
    db.create_function("regexp", 2, regexp, deterministic=True)
    db.create_function("ln", 1, math.log, deterministic=True)
    db.create_function("is_harness", 1, is_harness, deterministic=True)
    db.create_function("git_outcome", 1, changes.git_outcome, deterministic=True)
    db.create_function("git_branch", 1, changes.git_branch, deterministic=True)
    db.create_function("bash_change", 1, changes.bash_change, deterministic=True)
    db.create_function("mcp_change", 2, changes.mcp_change, deterministic=True)


def regexp(pattern, value):
    return value is not None and re.search(pattern, value) is not None


def apply_schema(db):
    # DDL takes a write lock and costs ~20ms, so it only runs when schema.sql changes
    version = zlib.crc32(SCHEMA.encode()) >> 1
    if db.execute("PRAGMA user_version").fetchone()[0] == version:
        return
    db.execute("BEGIN IMMEDIATE")
    columns = [r[1] for r in db.execute("PRAGMA table_info(events)")]
    for column in ("error INTEGER", "cwd TEXT", "branch TEXT"):
        if columns and column.split()[0] not in columns:
            db.execute(f"ALTER TABLE events ADD COLUMN {column}")
    db.execute("COMMIT")
    db.executescript(SCHEMA + f"PRAGMA user_version = {version};")


def move_old_db(path):
    """One-time move from the old elephant name. Drop once users have moved."""
    old = os.fspath(OLD_DB)
    if os.path.exists(path) or not os.path.exists(old):
        return
    folder, base = os.path.split(old)
    for name in os.listdir(folder):
        if name.startswith(base):
            os.rename(os.path.join(folder, name), path + name.removeprefix(base))
