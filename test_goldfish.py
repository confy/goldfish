import io
import json
import lzma
import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import UTC, datetime, timedelta

import pytest

import goldfish
from goldfish import changes, cli, git, ingest, store, transcripts
from goldfish.redact import redact


def iso(days_ago=0):
    return (datetime.now(UTC) - timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def user(text, ts=None, cwd="/work/a", branch="feat", **kw):
    return {
        "type": "user",
        "timestamp": ts or iso(),
        "cwd": cwd,
        "gitBranch": branch,
        "message": {"role": "user", "content": text},
        **kw,
    }


def assistant(*content, ts=None, cwd="/work/a", branch="feat"):
    return {
        "type": "assistant",
        "timestamp": ts or iso(),
        "cwd": cwd,
        "gitBranch": branch,
        "message": {"role": "assistant", "content": list(content)},
    }


def bash(cmd):
    return {"type": "tool_use", "name": "Bash", "input": {"command": cmd}}


def write(path, *records, mode="w"):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, mode) as f:
        f.writelines(json.dumps(r) + "\n" for r in records)


REMOTES = {
    "/work/a": "git@host:org/a.git",
    "/work/a/sub": "git@host:org/a.git",
    "/clone/a": "https://host/org/a",
    "/work/ab": "git@host:org/ab.git",
}


def fake_git(cwd, *args):
    return {"branch": "feat", "remote": REMOTES.get(cwd, "")}.get(args[0], "")


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "DB", tmp_path / "e.db")
    monkeypatch.setattr(store, "OLD_DB", tmp_path / "old" / "elephant.db")
    monkeypatch.setattr(transcripts, "PROJECTS", tmp_path / "projects")
    monkeypatch.setattr(git, "run", fake_git)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    return tmp_path / "projects" / "-work-a"


def db():
    d = store.connect()
    transcripts.sync(d)
    return d


def test_moves_old_db(env, tmp_path):
    store.OLD_DB.parent.mkdir()
    store.OLD_DB.write_text("")
    (tmp_path / "old" / "elephant.db-wal").write_text("")
    store.connect()
    assert not store.OLD_DB.exists() and (tmp_path / "e.db-wal").exists()


def test_ingest(env):
    write(
        env / "s1.jsonl",
        user("how do I fix the parser crash"),
        assistant({"type": "text", "text": "add a bounds check"}, bash("make test")),
        user("caveat junk", isMeta=True),
        {"type": "api-request", "body": "noise"},
        {"type": "ai-title", "aiTitle": "Parser crash"},
        {"type": "last-prompt", "lastPrompt": "ship the fix"},
    )
    write(env / "s1" / "subagents" / "agent-x.jsonl", user("subagent research"))
    write(env / "empty.jsonl", {"type": "ai-title", "aiTitle": "no messages, so no cwd"})
    d = db()
    assert d.execute("SELECT title, last_prompt, cwd, branch FROM sessions WHERE id='s1'").fetchone() == (
        "Parser crash",
        "ship the fix",
        "/work/a",
        "feat",
    )
    assert d.execute("SELECT parent FROM sessions WHERE id='agent-x'").fetchone() == ("s1",)
    assert [r[0] for r in d.execute("SELECT kind FROM events WHERE session_id='s1' ORDER BY id")] == [
        "text",
        "text",
        "tool_use",
    ]
    assert d.execute("SELECT text FROM events WHERE kind='tool_use'").fetchone() == ("command: make test",)


def test_usage_and_context(env):
    def turn(tokens, *content):
        rec = assistant(*content)
        rec["message"]["usage"] = {
            "input_tokens": 2,
            "cache_creation_input_tokens": tokens,
            "cache_read_input_tokens": 0,
        }
        return rec

    write(
        env / "s1.jsonl",
        user("which org"),
        turn(100, {"type": "tool_use", "name": "mcp__Meraki_Full_API__getOrganizations", "input": {}}),
        turn(300, {"type": "tool_use", "name": "Skill", "input": {"skill": "goldfish:memory", "args": "a\nb"}}),
        turn(50, bash("ls")),
    )
    d = db()
    assert d.execute("SELECT tool, source FROM usage ORDER BY id").fetchall() == [
        ("mcp__Meraki_Full_API__getOrganizations", "Meraki_Full_API"),
        ("Skill", "goldfish:memory"),
        ("Bash", None),
    ]
    assert d.execute("SELECT first, peak FROM context WHERE session_id='s1'").fetchone() == (102, 302)


def test_sync_is_incremental(env, capsys):
    path = env / "s1.jsonl"
    write(path, user("one"))
    count = lambda d: d.execute("SELECT count(*) FROM events").fetchone()[0]
    assert count(db()) == 1
    assert count(db()) == 1
    line = json.dumps(user("two"))
    with open(path, "a") as f:
        f.write(line[:10])
    assert count(db()) == 1
    with open(path, "a") as f:
        f.write(line[10:] + "\n")
    assert count(db()) == 2
    write(path, user("x"))
    assert count(db()) == 2
    assert "shrank" in capsys.readouterr().err


def test_concurrent_sync_inserts_once(env, monkeypatch):
    write(env / "s1.jsonl", user("one"), user("two"))
    add_record, pool, racer = ingest.add_record, ThreadPoolExecutor(1), []

    def racing_ingest(*args):
        if not racer:
            # a second sync starts mid-transaction: it must wait, then see the new offset
            racer.append(pool.submit(lambda: transcripts.sync(store.connect())))
            wait(racer, timeout=0.2)
        add_record(*args)

    monkeypatch.setattr(ingest, "add_record", racing_ingest)
    d = db()
    racer[0].result()
    assert d.execute("SELECT count(*) FROM events").fetchone() == (2,)


def test_search_and_read(env, capsys):
    write(
        env / "s1.jsonl",
        user("parser crashes on empty input"),
        assistant({"type": "text", "text": "add a bounds check"}),
    )
    write(env / "s2.jsonl", user("unrelated docs question"))
    goldfish.main(["search", "bounds"])
    out = capsys.readouterr().out
    event_id = int(out.split()[0])
    assert "[bounds]" in out
    goldfish.main(["read", str(event_id)])
    out = capsys.readouterr().out
    assert f">>> {event_id}" in out and "parser crashes on empty input" in out
    assert "docs" not in out
    write(env / "s3.jsonl", user("see -weird/path:x for details"))
    goldfish.main(["search", "--", "-weird/path:x"])  # invalid FTS5 syntax falls back to quoting
    assert "details" in capsys.readouterr().out


def test_search_groups_by_session(env, capsys):
    write(
        env / "s1.jsonl",
        user("bounds pasted from review"),
        assistant({"type": "text", "text": "bounds check one"}, {"type": "text", "text": "bounds check two"}),
    )
    write(env / "s2.jsonl", user("bounds in a clone", cwd="/clone/a"))
    goldfish.main(["search", "bounds"])
    out = capsys.readouterr().out.splitlines()[::2]
    assert len(out) == 2 and any("(+2 more)" in line for line in out)
    goldfish.main(["search", "bounds", "--all"])
    assert len(capsys.readouterr().out.splitlines()) == 8
    goldfish.main(["search", "bounds", "-r", "assistant", "--all"])
    out = capsys.readouterr().out
    assert "pasted" not in out and "clone" not in out and "check one" in out
    goldfish.main(["search", "bounds", "-p", "org/a"])  # repo match reaches a checkout whose path doesn't contain it
    assert "/clone/a" in capsys.readouterr().out


def test_search_ranks_prose_over_tools(env, capsys):
    write(env / "s1.jsonl", user([{"type": "tool_result", "tool_use_id": "t", "content": "flaky timeout"}]))
    write(env / "s2.jsonl", user("flaky timeout"))
    goldfish.main(["search", "flaky"])
    out = capsys.readouterr().out.splitlines()
    assert "[text]" in out[0] and "[tool_result]" in out[2]


def test_search_falls_back_to_any_term(env, capsys):
    write(env / "s1.jsonl", user("parser crashes on empty input"))
    write(env / "s2.jsonl", user("parser is fine"))
    write(env / "s3.jsonl", user("unrelated"))
    goldfish.main(["search", "parser crashes segfault"])
    out = capsys.readouterr().out.splitlines()
    assert out[0] == "-- some terms only --" and "crashes" in out[2] and "fine" in out[4] and len(out) == 5
    goldfish.main(["search", "parser crashes"])
    out = capsys.readouterr().out.splitlines()
    assert "crashes" in out[1] and out[2] == "-- some terms only --" and "fine" in out[4]
    goldfish.main(["search", '"parser segfault"'])
    assert capsys.readouterr().out == "no matches\n"


def test_search_rejects_bad_queries(env, capsys):
    write(env / "s1.jsonl", user("hello"))
    assert goldfish.main(["search", "  "]) == 2
    assert goldfish.main(["search", "*"]) == 2
    assert "no words" in capsys.readouterr().err
    goldfish.main(["search", "* hello"])  # invalid FTS5: retried as "hello", without an empty prefix
    assert "[hello]" in capsys.readouterr().out


def test_search_skips_goldfish_calls(env, capsys):
    call = lambda ref, cmd: {"type": "tool_use", "id": ref, "name": "Bash", "input": {"command": cmd}}
    write(
        env / "s1.jsonl",
        assistant(call("t1", "goldfish search flaky"), call("t2", "cd x && ~/bin/goldfish read 5")),
        results(("t1", "flaky test from an older session", False), ("t2", "flaky again", False)),
        assistant(call("t3", "pytest -k flaky"), call("t4", "python -c 'import goldfish; goldfish.main()' . search x")),
        results(("t3", "1 flaky failed", False), ("t4", "flaky from a dev run", False)),
    )
    goldfish.main(["search", "flaky", "--all"])
    out = capsys.readouterr().out
    assert "pytest" in out and "1 [flaky] failed" in out
    assert "older session" not in out and "again" not in out and "dev run" not in out and "goldfish" not in out


def test_harness_text_is_system(env, capsys):
    write(
        env / "s1.jsonl",
        user("<task-notification>bounds job done</task-notification>"),
        user(
            [
                {"type": "text", "text": "<system-reminder>bounds</system-reminder>"},
                {"type": "text", "text": "fix bounds"},
            ]
        ),
        user("\n<local-command-stdout>bounds</local-command-stdout>"),
        user("<command-name>/review</command-name><command-args>bounds</command-args>"),
        user("<pasted_content>bounds log</pasted_content>"),
        user("[Request interrupted by user]"),
    )
    d = db()
    roles = d.execute("SELECT role, count(*) FROM events GROUP BY role ORDER BY role").fetchall()
    assert roles == [("system", 4), ("user", 3)]
    # rows from before ingest marked them are fixed when the schema is applied
    d.execute("UPDATE events SET role = 'user'")
    d.execute("PRAGMA user_version = 0")
    assert store.connect().execute("SELECT count(*) FROM events WHERE role = 'system'").fetchone() == (4,)
    goldfish.main(["search", "bounds", "-k", "text", "-r", "user", "--all"])
    out = capsys.readouterr().out
    assert "fix" in out and "/review" in out and "pasted" in out and "job done" not in out


def test_version(capsys):
    with pytest.raises(SystemExit):
        goldfish.main(["--version"])
    assert capsys.readouterr().out.startswith(f"goldfish {cli.VERSION} from ")


def test_search_skips_current_session(env, capsys, monkeypatch):
    write(env / "s1.jsonl", user("bounds in the current session"))
    write(env / "s1" / "subagents" / "agent-x.jsonl", user("bounds in its subagent"))
    write(env / "s2.jsonl", user("bounds earlier"), *[user("more")] * 3)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")
    goldfish.main(["search", "bounds"])
    out = capsys.readouterr().out
    assert "earlier" in out and "current" not in out and "subagent" not in out
    goldfish.main(["sessions"])
    assert "s2" in (out := capsys.readouterr().out) and "s1" not in out


def test_sessions(env, capsys):
    title = lambda t: {"type": "ai-title", "aiTitle": t}
    write(env / "s1.jsonl", user("x", ts=iso(2)), title("Old work"))
    write(env / "s2.jsonl", user("x", ts=iso(1)), title("New work"))
    write(env / "s1" / "subagents" / "agent-x.jsonl", *[user("subagent research")] * 4)
    write(env / "stub.jsonl", user("stub"))
    write(env / "b.jsonl", user("x", cwd="/work/b"), title("Elsewhere"))
    goldfish.main(["sessions", "-p", "/work/a"])
    out = capsys.readouterr().out
    assert out.index("New work") < out.index("Old work")
    assert "subagent" not in out and "stub" not in out and "Elsewhere" not in out
    write(env / "c.jsonl", user("x", cwd="/clone/a"), title("Clone work"))
    goldfish.main(["sessions", "-p", "org/a"])
    out = capsys.readouterr().out
    assert "Clone work" in out and "Elsewhere" not in out


def test_sql_is_read_only(env):
    write(env / "s1.jsonl", user("hello"))
    assert goldfish.main(["sql", "INSERT INTO files VALUES ('x', 1)"]) == 1
    assert goldfish.main(["sql", "DROP TABLE events"]) == 1
    assert db().execute("SELECT count(*) FROM events").fetchone() == (1,)


def test_digest(env, capsys, monkeypatch):
    title = lambda t: {"type": "ai-title", "aiTitle": t}
    write(
        env / "s1.jsonl",
        user("fix parser", ts=iso(2)),
        assistant({"type": "text", "text": "bounds check fixed it"}, ts=iso(2)),
        title("Parser fix"),
        {"type": "last-prompt", "lastPrompt": "ship it after review"},
    )
    write(env / "old.jsonl", user("ancient thing", ts=iso(30)))
    d = db()
    fix = d.execute("SELECT id FROM events WHERE text LIKE 'bounds%'").fetchone()[0]
    ancient = d.execute("SELECT id FROM events WHERE text LIKE 'ancient%'").fetchone()[0]
    write(
        env / "s2.jsonl",
        user("other work", ts=iso(1), branch="main"),
        assistant(bash(f"goldfish read {fix}"), ts=iso(1), branch="main"),
        assistant(bash(f"goldfish read {ancient}"), ts=iso(20), branch="main"),
        title("Other work"),
    )
    write(env / "clone.jsonl", user("x", cwd="/clone/a", branch="main"), title("Clone work"))
    write(env / "sub.jsonl", user("x", cwd="/work/a/sub", branch="main"), title("Sub work"))
    write(env / "ab.jsonl", user("x", cwd="/work/ab"), title("Wrong repo"))
    write(env / "stub.jsonl", user("stub"))
    write(env / "long.jsonl", user("<command-name>/clear</command-name>"), *[user("long untitled prompt")] * 4)
    write(env / "s3.jsonl", user("current session"))
    write(env / "s4.jsonl", assistant(bash(f"goldfish read {fix}"), bash(f"goldfish read {fix}"), ts=iso(1)))
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"cwd": "/work/a", "session_id": "s3"})))
    goldfish.main(["digest"])
    out = capsys.readouterr().out
    assert out.index("On feat:") < out.index("Parser fix") < out.index("Recent in a:") < out.index("Other work")
    assert 'left off: "ship it after review"' in out
    assert "Clone work" in out and "[/clone/a]" in out and "Sub work" in out
    assert "Wrong repo" not in out and "stub" not in out and "<command-name>" not in out
    assert "long untitled prompt" in out
    assert "current session" not in out and "  s3" not in out
    assert f"{fix}  " in out and "bounds check fixed it" in out and "(2 sessions)" in out
    assert "ancient thing" not in out.split("Often recalled")[1]


def test_outcomes_pair_parallel_calls(env):
    commit = {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "git commit -m fix"}}
    ls = {"type": "tool_use", "id": "t2", "name": "Bash", "input": {"command": "ls"}}
    results = {
        "type": "user",
        "timestamp": iso(),
        "cwd": "/work/a",
        "message": {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": "t2", "content": "README.md"},
                {
                    "type": "tool_result",
                    "tool_use_id": "t1",
                    "content": [{"type": "text", "text": "[main abc1234] fix"}],
                },
            ],
        },
    }
    noise = [
        bash("goldfish sql \"select * from outcomes where command like '%git push%'\""),
        bash("grep 'git commit' x"),
    ]
    real = [bash("cd ~/x && GIT_EDITOR=true git commit -q -m y"), bash("git -C ~/x push origin main")]
    write(env / "s1.jsonl", user("commit it"), assistant(commit, ls), results, assistant(*noise, *real))
    assert db().execute("SELECT command, result FROM outcomes").fetchall() == [
        ("command: git commit -m fix", "[main abc1234] fix"),
        ("command: cd ~/x && GIT_EDITOR=true git commit -q -m y", None),
        ("command: git -C ~/x push origin main", None),
    ]


def test_outcomes_forms_cwd_and_branch(env):
    git = lambda ref, cmd: tool(ref, "Bash", command=cmd)
    listing = [
        "git tag -l 'v*'",
        "git tag | grep v1",
        "git tag --sort=-creatordate | head",
        "echo $(git tag --points-at HEAD)",
        "git push --dry-run origin main",
        "git stash push -m wip",
    ]
    write(
        env / "s1.jsonl",
        user("ship it", cwd="/home", branch="HEAD"),
        assistant(git("t1", "MSG_FROM_USER=1 git -c submodule.recurse=false commit -q -m x"), cwd="/work/a"),
        assistant(git("t2", "for r in a b; do git -C $r push origin main; done"), cwd="/work/b", branch="HEAD"),
        results(("t2", "To host:org/b.git\n   92d7b1c..1ab1939  main -> main", False)),
        assistant(git("t3", "git tag -a v1 -m x && git commit -m y"), cwd="/work/a", branch="HEAD"),
        results(("t3", "[GS-12-fix abc1234] y", False)),
        assistant(*[git(f"n{i}", cmd) for i, cmd in enumerate(listing)], cwd="/work/a"),
        user("done", cwd="/elsewhere", branch="other"),
    )
    assert db().execute("SELECT substr(command, 10), cwd, branch FROM outcomes ORDER BY id").fetchall() == [
        ("MSG_FROM_USER=1 git -c submodule.recurse=false commit -q -m x", "/work/a", "feat"),
        ("for r in a b; do git -C $r push origin main; done", "/work/b", "main"),
        ("git tag -a v1 -m x && git commit -m y", "/work/a", "GS-12-fix"),
    ]


def test_memory_writes(env):
    mem = "/home/u/.claude/projects/-work-a/memory"
    calls = [
        {"type": "tool_use", "name": "Write", "input": {"file_path": f"{mem}/cache.md", "content": "---\nname: c"}},
        {
            "type": "tool_use",
            "name": "Edit",
            "input": {"replace_all": False, "file_path": f"{mem}/MEMORY.md", "old_string": "a", "new_string": "b"},
        },
        {
            "type": "tool_use",
            "name": "Write",
            "input": {"file_path": "/home/u/.claude/CLAUDE.md", "content": f"see {mem}/x.md\n"},
        },
        {"type": "tool_use", "name": "Read", "input": {"file_path": f"{mem}/cache.md"}},
        bash(f"sed -i 's/a/b/' {mem}/cache.md"),
        bash(f"echo '- [cache](cache.md)' >> {mem}/MEMORY.md"),
        bash(f"cd {mem} && rm old.md stale.md"),
        bash("cd ~/.claude/projects && python3 - <<'EOF'\n(P/d/'memory'/'x.md').unlink()\nEOF"),
        bash(f"cat {mem}/cache.md 2>&1 | head"),
        bash("python3 -c \"open('out.json','w').write(str({'type': 'memory'}))\""),
    ]
    write(env / "s1.jsonl", user("remember the cache decision"), assistant(*calls))
    rows = db().execute("SELECT tool, path, text FROM memory").fetchall()
    assert [r[:2] for r in rows] == [
        ("Write", f"{mem}/cache.md"),
        ("Edit", f"{mem}/MEMORY.md"),
        ("Bash", None),
        ("Bash", None),
        ("Bash", None),
        ("Bash", None),
    ]
    assert "rm old.md" in rows[4][2]


def test_tickets(env):
    write(
        env / "s1.jsonl",
        user("pick up SDK-108, it's UTF-8 on JP-6.2", branch="GS-12-logging", ts="2026-01-01T00:00:00.000Z"),
        assistant(
            {"type": "thinking", "thinking": "maybe GS-99"},
            bash("git push origin GS-7-x && cat TCB-SDK-1.0.0.sh | awk '{print $(NF-1)}'"),
            {"type": "tool_result", "tool_use_id": "t", "content": "Merged in GS-55"},
            {"type": "text", "text": "SDK-108 again, gs-3 and XGS-12a"},
        ),
    )
    d = db()
    assert d.execute("SELECT key, branch FROM ticket_mentions ORDER BY key").fetchall() == [
        ("GS-12", 1),
        ("GS-7", 0),
        ("SDK-108", 0),
        ("UTF-8", 0),
    ]
    # GS is a project because a branch used it; SDK and UTF aren't, yet
    assert d.execute("SELECT key, ts FROM tickets ORDER BY key").fetchall() == [
        ("GS-12", "2026-01-01T00:00:00.000Z"),
        ("GS-7", d.execute("SELECT ended FROM sessions").fetchone()[0]),
    ]
    for i in (2, 3, 4):
        write(env / f"s{i}.jsonl", user(f"SDK-{i} and UTF-8", branch="main"))
    assert "SDK-108" in [r[0] for r in db().execute("SELECT key FROM tickets")]
    assert "UTF-8" not in [r[0] for r in db().execute("SELECT key FROM tickets")]


# built at runtime so the fixtures don't trip secret scanners
GH = "ghp_" + "a1B2" * 9
AWS_ID, AWS_SECRET = "AKIAIOSFODNN7EXAMPLE", "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"


@pytest.mark.parametrize(
    "text, want",
    [
        (f"push with {GH} now", "push with [REDACTED] now"),
        (f"aws_access_key_id = {AWS_ID}", "aws_access_key_id = [REDACTED]"),
        (f"aws_secret_access_key={AWS_SECRET}", "aws_secret_access_key=[REDACTED]"),
        ('"API_TOKEN": "x9Kq2LmZ7vRt4WpN8sYc"', '"API_TOKEN": "[REDACTED]"'),
        ("Authorization: Bearer x9Kq2LmZ7vRt4WpN8sYc", "Authorization: Bearer [REDACTED]"),
        ("postgresql://app:hunter22@db:5432/x", "postgresql://app:[REDACTED]@db:5432/x"),
        ("-----BEGIN OPENSSH PRIVATE KEY-----\nabc\n-----END OPENSSH PRIVATE KEY-----\nok", "[REDACTED]\nok"),
    ],
)
def test_redact(text, want):
    assert redact(text) == want


@pytest.mark.parametrize(
    "token",
    [
        "ASIA" + "IOSFODNN7EXAMPLE",
        "github_pat_" + "a1B2c" * 13,
        "glpat-" + "a1B2c" * 5,
        "xoxb-" + "1234-abcdEF",
        "sk-" + "a1B2" * 9,
        "ATATT" + "a1B2c" * 5,
        "hvs." + "a1B2c" * 5,
        "eyJ" + "hbGciOiJIUz" + ".eyJ" + "zdWIiOiIxMj" + "." + "a1B2c" * 3,
        "AIza" + "a1B2c" * 7,
        "rk_live_" + "a1B2c" * 5,
    ],
)
def test_redact_every_token_format(token):
    assert redact(f"({token})") == "([REDACTED])"
    assert redact(f"x{token}") == f"x{token}"


@pytest.mark.parametrize(
    "text",
    [
        "token_env=DEPLOY_TOKEN_NAME",
        "token = load_token_from_keyring()",
        "api_token: ~/.config/app/api_token",
        "https://oauth2:${GIT_TOKEN}@git.example.com/org/repo",
        "https://<user>:<pw>@host",
        "password=$DB_PASSWORD",
    ],
)
def test_redact_leaves_lookalikes(text):
    assert redact(text) == text


def test_ingest_redacts(env):
    write(env / "s1.jsonl", user(f"use {GH}"), {"type": "last-prompt", "lastPrompt": f"again {GH}"})
    d = db()
    assert d.execute("SELECT text FROM events").fetchall() == [("use [REDACTED]",)]
    assert d.execute("SELECT last_prompt FROM sessions").fetchone() == ("again [REDACTED]",)


def test_schema_reapplied_only_when_changed(env, monkeypatch):
    store.connect().execute("DROP VIEW memory")
    assert not store.connect().execute("SELECT 1 FROM sqlite_master WHERE name='memory'").fetchone()
    monkeypatch.setattr(store, "SCHEMA", store.SCHEMA + "\n")
    assert store.connect().execute("SELECT 1 FROM sqlite_master WHERE name='memory'").fetchone()


def tool(id, name, **args):
    return {"type": "tool_use", "id": id, "name": name, "input": args}


def results(*pairs):
    content = [{"type": "tool_result", "tool_use_id": i, "content": text, "is_error": err} for i, text, err in pairs]
    return user(content)


def test_errors_and_actions(env):
    calls = [
        tool("t1", "Bash", command="kubectl -n web apply -f app.yaml"),
        tool("t2", "Bash", command="kubectl get pods"),
        tool("t3", "mcp__claude_ai_Slack__slack_send_message", channel="x"),
        tool("t4", "mcp__claude_ai_Slack__slack_read_channel", channel="x"),
        tool("t5", "Bash", command="cd ~/k && helm upgrade web ./chart"),
        tool("t6", "mcp__claude_ai_Atlassian_MCP__transitionJiraIssue", key="GS-1"),
    ]
    rows = [("t1", "forbidden", True), ("t2", "ok", False), ("t3", "sent", False), ("t4", "msgs", None)]
    write(env / "s1.jsonl", user("ship it"), assistant(*calls), results(*rows))
    d = db()
    assert d.execute("SELECT tool, call, result FROM errors").fetchall() == [
        ("Bash", "command: kubectl -n web apply -f app.yaml", "forbidden")
    ]
    assert [r[0] for r in d.execute("SELECT call FROM actions ORDER BY id")] == [
        "command: kubectl -n web apply -f app.yaml",
        "channel: x",
        "command: cd ~/k && helm upgrade web ./chart",
        "key: GS-1",
    ]


CHANGES = [
    "talosctl apply-config --insecure -n 10.0.21.201 -f controlplane.yaml",
    "talosctl $o bootstrap && echo done",
    "vault policy write vault-sync p.hcl",
    "ssh -o BatchMode=yes lumo@host 'docker rm -f x; true'",
    "ssh admin@10.0.21.238 'sudo systemctl restart kubelet'",
    "scp -q a.tgz Administrator@10.0.21.233:C:/build/ && echo ok",
    "rsync -a dist/ lumo@host:/opt/x",
    "sudo reboot",
    'psql "$URL" -c "UPDATE software.release SET project = \'T9i\' WHERE id = 2"',
    "curl -s -X POST https://api.bitbucket.org/2.0/x -d '{}'",
    "curl -s localhost:13000/api/v2/silences -d '{}'",
    "curl -s 'https://x/api?a=1&b=2' --data-binary @f | jq .",
    "aws s3 cp ./site s3://bucket/ --recursive",
    "aws ec2 stop-instances --instance-ids i-1",
    "kubectl apply -f - <<EOF\nkind: ConfigMap\nEOF",
    "ssh host bash <<'EOF'\ngit push origin main\nEOF",
    "MSG_FROM_USER=1 git -c a=b commit -m x",
    "for r in a b; do git -C $r push; done",
]
NOT_CHANGES = [
    "curl -s -G https://loki/api/v1/query --data-urlencode 'query=y'",
    "curl -s https://x/status | cut -d' ' -f1",
    "aws s3 cp s3://bucket/terraform.tfstate - | jq .",
    "aws logs start-query --log-group-name x",
    "python3 - <<'EOF'\nprint('docker push x')\nEOF",
    "cat > notes.md <<'EOF'\ngit push origin main\nEOF\necho ok",
    "scp host:/var/log/x.log .",
    "kubectl -n db exec pod -- psql -tAc 'select 1'",
    "grep 'git commit' x",
    "talosctl get members",
    "vault kv get kv/x",
    "git tag --sort=-creatordate | head",
    "git grep 'retry =\\|def reboot' -- qa",
    "cat > copy.sh <<'EOF'\nsudo reboot\nEOF",
]


@pytest.mark.parametrize("command", CHANGES)
def test_bash_changes(command):
    assert changes.bash_change(f"command: {command}")


@pytest.mark.parametrize("command", NOT_CHANGES)
def test_bash_reads(command):
    assert not changes.bash_change(f"command: {command}")


def test_mcp_changes():
    writes = [
        "mcp__claude_ai_Atlassian_MCP__executeWrite",
        "mcp__claude_ai_Atlassian_MCP__transitionJiraIssue",
        "mcp__claude_ai_Slack__slack_send_message",
        "mcp__switchboard__call_api_write",
        "mcp__claude-artifacts__publish_version",
    ]
    reads = [
        "mcp__claude_ai_Microsoft_365__sharepoint_search",
        "mcp__claude_ai_Microsoft_365__sharepoint_folder_search",
        "mcp__claude_ai_Atlassian_MCP__executeRead",
        "mcp__claude_ai_Atlassian_MCP__getAccessibleAtlassianResources",
        "mcp__claude-artifacts__read_shared_artifact",
    ]
    assert all(changes.mcp_change(t, "") for t in writes)
    assert not any(changes.mcp_change(t, "") for t in reads)
    meraki = "mcp__Meraki_Full_API__call_meraki_api"
    assert changes.mcp_change(meraki, "method: updateDeviceSwitchPort\nparameters: {}")
    assert not changes.mcp_change(meraki, "method: getOrganizations\nparameters: {}")


def test_loaded_cost_and_last_used(env):
    def attachment(**a):
        return {"type": "attachment", "timestamp": iso(), "attachment": a}

    write(
        env / "s1.jsonl",
        attachment(type="skill_listing", names=["am-infra", "aws-iam"], isInitial=True),
        attachment(type="mcp_instructions_delta", addedNames=["claude.ai Slack"], removedNames=[]),
        attachment(type="deferred_tools_delta", addedNames=["mcp__Meraki_Full_API__getDevice", "Monitor"]),
        user("go"),
        assistant(tool("t1", "Skill", skill="am-infra"), tool("t2", "mcp__claude_ai_Slack__slack_read_channel")),
        {
            "type": "cost-state",
            "totalCostUSD": 1.5,
            "modelUsage": {"a": {"outputTokens": 10}, "b": {"outputTokens": 5}},
        },
        {"type": "cost-state", "totalCostUSD": 2.5, "modelUsage": {"a": {"outputTokens": 20}}},
    )
    d = db()
    assert d.execute("SELECT usd, output FROM cost WHERE session_id='s1'").fetchone() == (2.5, 20)
    used = {(k, n): u is not None for k, n, _, u in d.execute("SELECT * FROM last_used")}
    assert used == {
        ("skill", "am-infra"): True,
        ("skill", "aws-iam"): False,
        ("mcp", "claude_ai_Slack"): True,
        ("mcp", "Meraki_Full_API"): False,
    }


def test_corrections(env):
    write(
        env / "s1.jsonl",
        user("deploy it"),
        assistant(tool("t1", "Bash", command="kubectl apply -f x")),
        results(("t1", "The user doesn't want to proceed with this tool use. The tool use was rejected", True)),
        user("go through argocd instead"),
        user("[Request interrupted by user]"),
        user("smaller diff please"),
        user("No, leave the README alone"),
        user("looks good"),
        user("<command-name>/usage</command-name>"),
        user("[Request interrupted by user]"),
        user("\n  <pasted_content>log</pasted_content>"),
    )
    assert [r[0] for r in db().execute("SELECT text FROM corrections ORDER BY id")] == [
        "go through argocd instead",
        "smaller diff please",
        "No, leave the README alone",
    ]


def test_adds_error_column_to_old_db(env):
    old = sqlite3.connect(store.DB)
    old.execute(
        "CREATE TABLE events(id INTEGER PRIMARY KEY, session_id TEXT, ts TEXT, role TEXT, kind TEXT, tool TEXT, text TEXT, ref TEXT)"
    )
    old.commit()
    assert {"error", "cwd", "branch"} <= {r[1] for r in store.connect().execute("PRAGMA table_info(events)")}


def raw_lines(d, path):
    rows = d.execute("SELECT data FROM raw WHERE path=? ORDER BY offset", (str(path),)).fetchall()
    return b"\n".join(lzma.decompress(r[0]) for r in rows).decode().splitlines()


def test_archive_is_redacted(env):
    secret = "ghp_" + "a1B2c3D4e5" * 4
    write(env / "s1.jsonl", user(f"push with {secret}"), {"type": "api-request", "body": {"auth": secret}})
    lines = raw_lines(db(), env / "s1.jsonl")
    assert len(lines) == 2 and secret not in "".join(lines) and lines[0].count("[REDACTED]") == 1


def test_archive_backfills_then_compacts(env, monkeypatch):
    path = env / "s1.jsonl"
    write(path, user("one"))
    d = db()
    d.execute("DELETE FROM raw")
    monkeypatch.setattr(transcripts, "ARCHIVE_SECONDS", 0)
    transcripts.sync(d)
    assert raw_lines(d, path) == []
    monkeypatch.setattr(transcripts, "ARCHIVE_SECONDS", 2)
    transcripts.sync(d)
    write(path, user("two"), mode="a")
    transcripts.sync(d)
    assert d.execute("SELECT count(*) FROM raw").fetchone()[0] == 2
    os.utime(path, (0, 0))
    transcripts.sync(d)
    assert d.execute("SELECT offset FROM raw").fetchall() == [(0,)]
    assert [json.loads(line)["message"]["content"] for line in raw_lines(d, path)] == ["one", "two"]


def test_rebuild_rederives_and_keeps_recalls(env, capsys):
    write(env / "s1.jsonl", user("the flaky test is a race"), assistant({"type": "text", "text": "fixed it"}))
    d = db()
    target = d.execute("SELECT id FROM events WHERE text='fixed it'").fetchone()[0]
    write(env / "s2.jsonl", user("what was the fix"), assistant(bash(f"goldfish read {target}")))
    write(env / "gone.jsonl", user("transcript Claude Code already deleted"))
    # Claude Code moved s1 to another project dir and kept writing: sync ingests both copies
    write(env.parent / "-work-b" / "s1.jsonl", *[json.loads(x) for x in (env / "s1.jsonl").read_text().splitlines()])
    write(env.parent / "-work-b" / "s1.jsonl", user("after the move"), mode="a")
    transcripts.sync(d)
    d.execute("DELETE FROM raw WHERE path LIKE '%gone.jsonl'")
    (env / "gone.jsonl").unlink()
    # stands in for a parser that used to drop this event
    d.execute("DELETE FROM events WHERE text='the flaky test is a race'")
    goldfish.main(["rebuild"])
    texts = [r[0] for r in d.execute("SELECT text FROM events WHERE session_id='s1' ORDER BY id")]
    assert texts == ["the flaky test is a race", "fixed it", "after the move"]
    assert d.execute("SELECT count(*) FROM events WHERE session_id='gone'").fetchone()[0] == 1
    assert d.execute(
        "SELECT e.text FROM recalls r JOIN events e ON e.id = r.event_id WHERE r.session_id='s2'"
    ).fetchall() == [("fixed it",)]
    assert d.execute("SELECT count(*) FROM events_fts WHERE events_fts MATCH 'flaky'").fetchone()[0] == 1
    assert "rebuilt 2 sessions" in capsys.readouterr().out
