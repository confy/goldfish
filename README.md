# goldfish

A layered memory system for LLMs. Goldfish copies every transcript in `~/.claude/projects` into one SQLite database and gives Claude a CLI to search and read it.

Based on findings in [The bitter lesson for agent memory](https://hatchery.build/blog/the-bitter-lesson-for-agent-memory) - search over raw logs beats curated memory.

## How it works

- **L0**: at session start, a hook prints recent sessions in this repo and on this branch, where each left off, and the events recalled most often. Worktrees, clones and submodule checkouts of one repo count as one.
- **L1**: `search` (FTS5 snippets), `sessions` (AI titles), and the `outcomes` view (git commits, pushes and tags with their output).
- **L2**: `read` and read-only `sql` over the full event log.

Every command syncs new transcript lines first, so results include the current session.

## Install

Needs Python 3.11+ as `python3`. No other dependencies.

```sh
claude plugin marketplace add confy/goldfish
claude plugin install goldfish@goldfish
```

The plugin adds the `goldfish:memory` skill, the `goldfish` command, and a SessionStart hook. The first session after install backfills every existing transcript.

To use Goldfish in place of Claude Code's auto memory, add this to `~/.claude/settings.json`:

```json
{ "env": { "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1" } }
```

## Usage

Claude runs these through the skill. You can run them too.

```sh
goldfish search "flaky test" -p myrepo   # best hit per session
goldfish read 14831                      # events around a hit
goldfish sessions -p myrepo              # session titles, newest first
goldfish sql "SELECT * FROM outcomes"    # read-only SQL
goldfish rebuild                         # re-derive every session after an upgrade
goldfish digest                          # what the SessionStart hook prints
goldfish --version                       # version and where it runs from
```

[skills/memory/SKILL.md](skills/memory/SKILL.md) lists every flag and the schema.

## Data

The database is at `~/.local/share/goldfish/goldfish.db`. Set `GOLDFISH_DB` to move it. Goldfish never deletes sessions from it. It runs in WAL mode, so recent writes sit in `goldfish.db-wal`: back it up with `sqlite3 goldfish.db '.backup goldfish.bak'`, not by copying the one file.

Claude Code deletes transcripts after 30 days, so goldfish also keeps every transcript line, lzma-compressed (about 7x), with the same redaction applied to every string. When a new goldfish version parses something it used to drop, `goldfish rebuild` re-derives every session from those lines and points `goldfish read` ids from earlier sessions at the rebuilt events. It takes a few minutes and locks the database meanwhile. Sessions indexed before goldfish kept lines, and whose transcripts are gone, keep their rows as they are. Transcripts indexed by an older goldfish are archived a few seconds' worth per call, so the first rebuild after an upgrade archives whatever is left first.

Known token formats (private keys, AWS, GitHub, GitLab, Slack, Atlassian, Vault, OpenAI, Google, Stripe, JWTs), URL passwords and high-entropy `token=`/`password=` values are redacted on ingest. Anything else a tool printed is stored as is, so treat the database like your shell history.

## Develop

```sh
claude --plugin-dir .   # load this checkout as the plugin
uv run pytest
uv run ruff check . && uv run ruff format .
```
