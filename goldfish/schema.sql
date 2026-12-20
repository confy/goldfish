-- Applied whenever this file changes (store.apply_schema), so every statement must be safe to rerun.

PRAGMA journal_mode=WAL;

-- How far each transcript has been read, in bytes.
CREATE TABLE IF NOT EXISTS files(path TEXT PRIMARY KEY, offset INTEGER);

-- parent is set for subagent logs.
CREATE TABLE IF NOT EXISTS sessions(id TEXT PRIMARY KEY, parent TEXT, cwd TEXT, branch TEXT,
    title TEXT, last_prompt TEXT, started TEXT, ended TEXT);

-- kind: text, thinking, tool_use or tool_result. ref pairs a tool_use with its tool_result.
-- cwd and branch as Claude Code saw them on that line; rows from before goldfish kept them have NULL.
CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, session_id TEXT, ts TEXT,
    role TEXT, kind TEXT, tool TEXT, text TEXT, ref TEXT, error INTEGER, cwd TEXT, branch TEXT);
CREATE INDEX IF NOT EXISTS events_session ON events(session_id, id);
CREATE INDEX IF NOT EXISTS events_ref ON events(ref);

-- Full-text index over events, with prose and tool calls in separate columns so search can weigh them.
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

-- The transcript lines themselves, redacted and lzma-compressed, so rebuild can re-derive everything.
CREATE TABLE IF NOT EXISTS raw(path TEXT, offset INTEGER, data BLOB, PRIMARY KEY(path, offset));

-- Each `goldfish read ID` an agent ran.
CREATE TABLE IF NOT EXISTS recalls(event_id INTEGER, session_id TEXT, ts TEXT);

-- org/name from origin, or the shared .git path, so checkouts of one repo join together.
CREATE TABLE IF NOT EXISTS repos(cwd TEXT PRIMARY KEY, repo TEXT);

-- Every key-shaped match. branch = 1 if a git branch ever named it.
CREATE TABLE IF NOT EXISTS ticket_mentions(session_id TEXT, key TEXT, ts TEXT, branch INTEGER,
    PRIMARY KEY(session_id, key));

-- Input tokens, cache included, on the first and the largest turn.
CREATE TABLE IF NOT EXISTS context(session_id TEXT PRIMARY KEY, first INTEGER, peak INTEGER);
CREATE TABLE IF NOT EXISTS cost(session_id TEXT PRIMARY KEY, usd REAL, output INTEGER);

-- Skills and MCP servers each session was given.
CREATE TABLE IF NOT EXISTS loaded(session_id TEXT, ts TEXT, kind TEXT, name TEXT, PRIMARY KEY(session_id, kind, name));


-- Views are dropped and recreated, so editing one here is enough to change it.
BEGIN IMMEDIATE;

-- Text Claude Code wrote into the user's turn, from before ingest marked it.
UPDATE events SET role = 'system' WHERE role = 'user' AND kind = 'text' AND is_harness(text);
-- HEAD is a detached checkout or no repo, from before ingest dropped it.
UPDATE sessions SET branch = NULL WHERE branch = 'HEAD';

-- Failed tool calls with their output.
DROP VIEW IF EXISTS errors;
CREATE VIEW errors AS
    SELECT r.id, r.session_id, r.ts, coalesce(r.cwd, s.cwd) AS cwd, c.tool, c.text AS call, r.text AS result
    FROM events r
    JOIN sessions s ON s.id = r.session_id
    LEFT JOIN events c ON c.ref = r.ref AND c.kind = 'tool_use'
    WHERE r.kind = 'tool_result' AND r.error;

-- Tool calls that change something outside the session, with their output. cwd and branch are where the call
-- ran, falling back to the session's last for old rows. A git call takes the branch git printed, if it did.
DROP VIEW IF EXISTS actions;
CREATE VIEW actions AS
    SELECT c.id, c.session_id, c.ts, coalesce(c.cwd, s.cwd) AS cwd,
        coalesce(iif(c.tool = 'Bash' AND c.text LIKE '%git %' AND git_outcome(c.text), git_branch(r.text), NULL),
            iif(c.cwd IS NULL, s.branch, c.branch)) AS branch,
        c.tool, c.text AS call, r.text AS result, r.error
    FROM events c
    JOIN sessions s ON s.id = c.session_id
    LEFT JOIN events r ON r.ref = c.ref AND r.kind = 'tool_result'
    WHERE c.kind = 'tool_use' AND (
        -- LIKE first: it's C, and the Python regex behind git_outcome costs ~1s over every Bash call
        (c.tool = 'Bash' AND c.text LIKE '%git %' AND git_outcome(c.text))
        -- a Bash command that starts the call, or follows &&, ;, |, a newline, an env var or sudo
        OR (c.tool = 'Bash' AND c.text REGEXP '(^command: |&& |; |\| |\n|=\S+ |sudo )('
            || 'kubectl( -\S+(=\S+| \S+)?)* (apply|create|delete|patch|replace|edit|scale|annotate|label|set|cordon|uncordon|drain|rollout (restart|undo))\b'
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
        -- an MCP tool whose name says it writes
        OR c.tool REGEXP '(?i)^mcp__.+__([a-z0-9]+_)*[a-z0-9]*?'
            || '(send|create|update|edit|transition|delete|destructive|publish|write|post|add|upload|move|rename'
            || '|schedule|reply|resolve|share|pin|copy|certify|batch)'
    );

-- What the user typed right after an interrupt or a rejected tool call, or that starts by pushing back.
DROP VIEW IF EXISTS corrections;
CREATE VIEW corrections AS
    SELECT id, session_id, ts, cwd, text, prev AS after FROM (
        SELECT e.id, e.session_id, e.ts, coalesce(e.cwd, s.cwd) AS cwd, e.role, e.kind, e.text, lag(e.text) OVER w AS prev
        FROM events e
        JOIN sessions s ON s.id = e.session_id
        WHERE s.parent IS NULL AND e.kind IN ('text', 'tool_result')
        WINDOW w AS (PARTITION BY e.session_id ORDER BY e.id))
    WHERE role = 'user' AND kind = 'text'
        AND ltrim(text, ' ' || char(9) || char(10)) NOT LIKE '<%'
        AND (prev LIKE '[Request interrupted%' OR prev LIKE 'The user doesn''t want to proceed%'
            OR text REGEXP '(?i)^\W*(no|nope|don''t|do not|stop|wrong|not that|that''s not|actually|why did you|undo|revert)\b');

-- Every tool call, with the MCP server or skill it came from.
DROP VIEW IF EXISTS usage;
CREATE VIEW usage AS
    SELECT id, session_id, ts, tool, CASE
        WHEN tool GLOB 'mcp__*' THEN substr(tool, 6, instr(substr(tool, 6), '__') - 1)
        WHEN tool = 'Skill' THEN substr(rest, 1, instr(rest || char(10), char(10)) - 1) END AS source
    FROM (SELECT *, substr(text, instr(text, 'skill: ') + 7) AS rest FROM events WHERE kind = 'tool_use');

-- When each skill and MCP server was last loaded, and last used.
DROP VIEW IF EXISTS last_used;
CREATE VIEW last_used AS
    SELECT l.kind, l.name, max(l.ts) AS loaded, u.ts AS used
    FROM loaded l
    LEFT JOIN (SELECT source, max(ts) AS ts FROM usage WHERE source IS NOT NULL GROUP BY source) u
        ON u.source = l.name
    GROUP BY l.kind, l.name;

-- git commit, push and tag, with their output.
DROP VIEW IF EXISTS outcomes;
CREATE VIEW outcomes AS
    SELECT c.id, c.session_id, c.ts, coalesce(c.cwd, s.cwd) AS cwd,
        coalesce(git_branch(r.text), iif(c.cwd IS NULL, s.branch, c.branch)) AS branch,
        c.text AS command, r.text AS result
    FROM events c
    JOIN sessions s ON s.id = c.session_id
    LEFT JOIN events r ON r.ref = c.ref AND r.kind = 'tool_result'
    -- not built on actions: its other patterns double the cost
    WHERE c.kind = 'tool_use' AND c.tool = 'Bash' AND c.text LIKE '%git %' AND git_outcome(c.text);

-- Changes to memory/*.md files: Write and Edit calls with their path, then Bash commands that write one.
DROP VIEW IF EXISTS memory;
CREATE VIEW memory AS
    SELECT id, session_id, ts, cwd, tool, substr(rest, 1, instr(rest, char(10)) - 1) AS path, text
    FROM (SELECT e.id, e.session_id, e.ts, e.tool, e.text, coalesce(e.cwd, s.cwd) AS cwd, substr(e.text, instr(e.text, 'file_path: ') + 11) AS rest
        FROM events e
        JOIN sessions s ON s.id = e.session_id
        WHERE e.kind = 'tool_use' AND e.tool IN ('Write', 'Edit')
            AND e.text REGEXP '^(replace_all: \S+\n)?file_path: \S*/memory/[^/\n]+\.md\n')
    UNION ALL
    SELECT e.id, e.session_id, e.ts, coalesce(e.cwd, s.cwd), e.tool, NULL, e.text
    FROM events e
    JOIN sessions s ON s.id = e.session_id
    WHERE e.kind = 'tool_use' AND e.tool = 'Bash'
        -- names a memory file or folder
        AND e.text REGEXP 'memory/[\w.-]+\.md\b|\.claude/projects/[^/\s]+/memory\b|/\s*[''"]memory[''"]'
        -- and writes: sed -i, perl -i, mv, rm, cp, tee, a redirect to .md, or Python file writes
        AND e.text REGEXP '\bsed\s+(-\S+\s+)*-i|\bperl\s+-\S*i|(^|[\s;&|(])(mv|rm|cp|tee|git mv|git rm)\s|[^0-9&>]>>?\s*\S*\.md\b|write_text|unlink|open\([^)]*[''"][wa]'
    ORDER BY ts, id;

-- Ticket keys of real projects: a git branch used the prefix, or it shows up as 3+ keys across 3+ sessions.
DROP VIEW IF EXISTS tickets;
CREATE VIEW tickets AS
    WITH m AS (SELECT *, substr(key, 1, instr(key, '-') - 1) AS project FROM ticket_mentions)
    SELECT session_id, key, ts FROM m WHERE project IN (
        SELECT project FROM m GROUP BY project
        HAVING max(branch) OR (count(DISTINCT key) >= 3 AND count(DISTINCT session_id) >= 3));

COMMIT;
