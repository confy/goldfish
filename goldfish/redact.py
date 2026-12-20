"""Redacting secrets from transcript text before it is stored."""

import math
import re
from collections import Counter

# Known token formats. One lookbehind, not \b per branch: a leading \b stops re from skipping to
# candidate first letters, 6x slower.
TOKEN = re.compile(
    r"-----BEGIN[A-Z ]*PRIVATE KEY-----.*?(?:-----END[A-Z ]*PRIVATE KEY-----|\Z)"
    r"|(?<!\w)(?:(?:AKIA|ASIA)[0-9A-Z]{16}\b"  # AWS
    r"|gh[pousr]_[A-Za-z0-9]{36,}|github_pat_\w{60,}|glpat-[\w-]{20,}"  # GitHub, GitLab
    r"|xox[abposr]-[A-Za-z0-9-]{10,}"  # Slack
    r"|sk-[\w-]{32,}"  # OpenAI
    r"|AT(?:ATT|BB)[\w=-]{20,}"  # Atlassian
    r"|hv[sbr]\.[\w-]{20,}"  # Vault
    r"|eyJ[\w-]{10,}\.eyJ[\w-]{10,}\.[\w-]{10,}"  # JWT
    r"|AIza[\w-]{35}"  # Google
    r"|[rs]k_live_[0-9A-Za-z]{20,})",  # Stripe
    re.S,
)

# A value after "password=", "token:", "Bearer " and the like. Only redacted if it looks random.
KEYED = re.compile(
    r"(?i)(\bbearer\s+|(?:password|passwd|secret|token|api_?key|access_?key|credential)s?\b[\"']?\s*[=:]\s*[\"']?)"
    r"([\w+/=.~-]{16,})"
)
# every KEYED match contains one of these, lowercased; (?i) scanning is slow and few texts have any
KEYED_WORDS = ("bearer", "passw", "secret", "token", "key", "credential")

# the password in scheme://user:password@host
URL_PASSWORD = re.compile(r"(\b[a-z][a-z0-9+.-]*://[^/\s:@]+:)([^/\s:@$<*{][^/\s@]{2,})(@)")


def redact(text):
    if not text:
        return text
    text = TOKEN.sub("[REDACTED]", text)
    if any(word in text.lower() for word in KEYED_WORDS):
        text = KEYED.sub(lambda m: m[1] + "[REDACTED]" if looks_random(m[2]) else m[0], text)
    if "://" in text:
        text = URL_PASSWORD.sub(r"\1[REDACTED]\3", text)
    return text


def redact_json(value):
    """Redact every string in a parsed JSON value."""
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, list):
        return [redact_json(v) for v in value]
    if isinstance(value, dict):
        return {k: redact_json(v) for k, v in value.items()}
    return value


def looks_random(value):
    """Mixed letters and digits with high entropy: rules out identifiers like token_env, and paths."""
    if value[0] in "./~" or not (re.search(r"\d", value) and re.search(r"[A-Za-z]", value)):
        return False
    n = len(value)
    entropy = -sum(c / n * math.log2(c / n) for c in Counter(value).values())
    return entropy >= 3.5
