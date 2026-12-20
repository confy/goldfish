"""What counts as changing something outside the session: git commits, pushes and tags, Bash commands that
write to clusters, secrets, clouds and hosts, and MCP tools that write. The actions and outcomes views call these.
"""

import re

# Where a command starts: the call's start, after &&, ||, ;, |, a newline, an env var, sudo, a loop keyword,
# ( or $( or {, time or xargs.
START = r"(?:^command: |&& |\|\| |; |\| |\n|(?<=\w)=\S* |sudo |do |then |else |\(|\{ |time |xargs )"
# The start of an ssh remote command: ssh, its options and host, then the opening quote.
SSH = r"ssh\b[^'\"\n|;&]*['\"]\s*(?:sudo )?"

# git commit, push or tag, with -C/-c options before the subcommand. Not a dry-run push, or a tag call that lists.
GIT = (
    r"git( -[cC] \S+| --[\w-]+(=\S+)?)* (commit|push(?![^\n;&|]* (--dry-run|-n)\b)|tag(?=[ \t]+-?[\w.])"
    r"(?![ \t]+(-l|--list|-n\d*|--sort|--contains|--no-contains|--points-at|--merged|--no-merged|--column"
    r"|--format|-v|--verify)\b))\b"
)
COMMANDS = "|".join(
    [
        GIT,
        r"kubectl( -\S+(=\S+| \S+)?)* (apply|create|delete|patch|replace|edit|scale|annotate|label|set|cordon"
        r"|uncordon|drain|taint|rollout (restart|undo|pause|resume))\b",
        r"helm (install|upgrade|uninstall|rollback|delete|push)\b",
        r"argocd app (sync|delete|rollback|set|create|patch|terminate-op)\b",
        r"(terraform|tofu) (apply|destroy|import)\b",
        r"talosctl\b[^\n|;&]*? (apply-config|upgrade|upgrade-k8s|reboot|reset|bootstrap|patch|edit|shutdown|rollback)\b",
        r"vault (write|delete|put|patch|kv (put|patch|delete|destroy|rollback|metadata delete)|policy (write|delete)"
        r"|auth (enable|disable)|secrets (enable|disable)|token (create|revoke))\b",
        r"docker (push|tag)\b",
        r"gh (pr|issue|release) (create|merge|close|comment|edit|delete)\b",
        # s3 writes: rm, rb, mv, or a cp/sync whose destination is a bucket
        r"aws s3 (rm|rb|mv)\b|aws s3 (cp|sync)( -\S+)* \S+( -\S+)* s3://",
        r"aws \S+ ((create|delete|put|update|terminate|run|invoke|attach|detach|register|deregister|tag|untag)-"
        r"|(start|stop)-(?!query))",
        r"mc (cp|mv|rm|mirror)\b",
        r"systemctl (start|stop|restart|reload|enable|disable)\b",
        r"(reboot|shutdown|poweroff)\b",
        # a copy whose destination is host:path
        r"(scp|rsync)\b[^\n|;&]* \S+:\S*(?=\s*($|[|;&\n)]))",
        r"psql\b[^\n]*\b(INSERT INTO|UPDATE \S+ SET|DELETE FROM|DROP|ALTER|TRUNCATE|CREATE)\b",
    ]
)
BASH_CHANGE = re.compile(f"{START}({COMMANDS})|{SSH}(docker (rm|stop|restart|kill|run|compose)|rm|mv|tee|reboot)\\b")
GIT_OUTCOME = re.compile(f"{START}{GIT}")

# curl that sends data or a writing method, and not as a GET (-G). localhost counts: it's often a port-forward.
CURL = re.compile(START + r"curl\b(.*?)(?= \| | && | \|\| |; |\n|$)", re.S)
CURL_WRITE = re.compile(
    r"\s(-X\s?|--request\s)(POST|PUT|PATCH|DELETE)\b|\s(-d|--data(-raw|-binary|-urlencode)?|-F|--form|-T|--upload-file)\b"
)
CURL_READ = re.compile(r"\s(-G|--get)\b")

# A heredoc body: everything between the <<TAG line and the TAG line. Kept when a shell or ssh reads it.
HEREDOC = re.compile(r"(?<!<)(<<-?\s*(['\"]?)(\w+)\2[^\n]*\n)(?:.*?\n)?([ \t]*\3[ \t]*)(?=\n|$)", re.S)
# a shell as a command, not a .sh file name
SHELL = re.compile(r"(?<![\w.-])(bash|sh|zsh|ssh)\b")

# MCP tools whose name, or Meraki-style `method:` argument, has a verb that writes
MCP_VERBS = {
    "send", "create", "update", "edit", "transition", "delete", "destructive", "publish", "write", "post", "add",
    "upload", "move", "rename", "schedule", "reply", "resolve", "share", "pin", "unpin", "copy", "certify", "batch",
    "remove",
}  # fmt: skip
WORDS = re.compile(r"[A-Z]?[a-z0-9]+|[A-Z]+(?![a-z])")
METHOD = re.compile(r"^method: (\w+)", re.M)

# the branch git printed: a commit's "[main abc1234]", or a push's "abc1234..def5678  main -> main"
GIT_BRANCH = re.compile(
    r"^\[(\S+)(?: \(root-commit\))? [0-9a-f]{7,}\]"
    r"|^\s*[+*]?\s*(?:[0-9a-f]{7,}\.\.\.?[0-9a-f]{7,}|\[new branch\])\s+\S+ -> (\S+)",
    re.M,
)


def without_heredocs(command):
    """The command with heredoc bodies dropped: text a script writes to a file isn't a command it runs."""

    def drop(m):
        line = command[command.rfind("\n", 0, m.start()) + 1 : m.start()]
        return m[0] if SHELL.search(line) else m[1] + m[4]

    return HEREDOC.sub(drop, command)


def bash_change(command):
    if not command:
        return False
    command = without_heredocs(command)
    if BASH_CHANGE.search(command):
        return True
    return "curl" in command and any(CURL_WRITE.search(m[1]) and not CURL_READ.search(m[1]) for m in CURL.finditer(command))


def git_outcome(command):
    return bool(command) and GIT_OUTCOME.search(without_heredocs(command)) is not None


def git_branch(output):
    m = GIT_BRANCH.search(output or "")
    return m and (m[1] or m[2])


def mcp_change(tool, args):
    if not (tool or "").startswith("mcp__"):
        return False
    names = [tool.split("__", 2)[-1], *METHOD.findall(args or "")]
    return any(word.lower() in MCP_VERBS for name in names for word in WORDS.findall(name))
