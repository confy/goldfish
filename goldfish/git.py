"""Asking git which repo and branch a directory is on."""

import os


def run(cwd, *args):
    """git's stdout, or "" if it fails. subprocess is imported here: it costs ~15ms and most calls never need it."""
    import subprocess

    try:
        return subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True, timeout=2).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def branch(cwd):
    return run(cwd, "branch", "--show-current")


def repo_of(cwd):
    """Same key for worktrees, clones and submodule checkouts of one repo: org/name from origin, else the shared .git."""
    url = run(cwd, "remote", "get-url", "origin")
    if url:
        return "/".join(url.removesuffix(".git").replace(":", "/").split("/")[-2:])
    common = run(cwd, "rev-parse", "--path-format=absolute", "--git-common-dir")
    return os.path.dirname(common) if common else None
