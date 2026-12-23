#!/usr/bin/env python3
"""gh-read: one GET of GitHub's REST API, for an agent whose tools are an allowlist.

    gh-read /repos/<owner>/<repo>/<...>[?query] [--diff | --raw] [--fields a,b] [--grep REGEX]
    gh-read /search/issues?q=<query> [--fields ...]

The InferenceX Daily Analysis agent may run no other network command (no curl): this reads
``api.github.com`` only, with ``$GH_PAT`` (the job's read-only token), never writes, and prints
the answer cut to ``MAX_BYTES``. ``--diff`` asks for a PR's, commit's or comparison's diff,
``--raw`` for a file's content (``/contents/<path>?ref=<sha>``), ``--fields`` keeps those keys of
a JSON object (of each item of a list or of a search's ``items``), ``--grep`` keeps the lines
that match (a job's log: ``/actions/jobs/<id>/logs``). A path outside ``/repos/`` and
``/search/`` is refused. Exits 1 on an error answer, after printing it.
"""

import argparse
import json
import os
import re
import sys
import time
from urllib.parse import urlsplit

import requests

API = "https://api.github.com"
MAX_BYTES = 200_000
TIMEOUT = (10, 60)
RETRY_DELAYS = (5, 15)
_PATH_RE = re.compile(r"/(?:repos|search)/[!-~]*")  # printable ASCII, no space
_QUERY_RE = re.compile(r"[ -~]*")  # printable ASCII
# A dot, slash or backslash written as %XX, which a server could read as the character.
_ENCODED_RE = re.compile(r"%(?:2e|2f|5c)", re.IGNORECASE)


def api_url(target: str) -> str | None:
    """The API URL of *target* (a path, or a URL on ``api.github.com``), or None when it is not
    one gh-read reads."""
    if target.startswith("https://"):
        parts = urlsplit(target)
        if parts.netloc != "api.github.com" or parts.username or parts.password:
            return None
        target = parts.path + (f"?{parts.query}" if parts.query else "")
    path, _, query = target.partition("?")
    # No empty, "." or ".." segment (a comparison's "a...b" is one segment), no backslash; a
    # query (a search's) may have spaces.
    if (not _PATH_RE.fullmatch(path) or not _QUERY_RE.fullmatch(query)
            or any(seg in ("", ".", "..") for seg in path.split("/")[1:])
            or "\\" in path or _ENCODED_RE.search(path)):
        return None
    return API + target


def pick(value, fields: list[str]):
    """*value* with only *fields* of each object: of a list's items, and of a search's ``items``."""
    if isinstance(value, list):
        return [pick(v, fields) for v in value]
    if isinstance(value, dict):
        if isinstance(value.get("items"), list) and not any(f in value for f in fields):
            return {**{k: v for k, v in value.items() if k != "items"}, "items": pick(value["items"], fields)}
        return {f: value[f] for f in fields if f in value}
    return value


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="gh-read", description=__doc__.split("\n\n")[0])
    ap.add_argument("target", help="an API path under /repos/ or /search/, or its api.github.com URL")
    kind = ap.add_mutually_exclusive_group()
    kind.add_argument("--diff", action="store_true", help="the diff of a PR, commit or comparison")
    kind.add_argument("--raw", action="store_true", help="a file's content (/contents/<path>?ref=<sha>)")
    ap.add_argument("--fields", help="comma-separated keys to keep of each JSON object")
    ap.add_argument("--grep", help="keep only the lines that match this regular expression")
    args = ap.parse_args(argv)

    url = api_url(args.target)
    if url is None:
        print(f"gh-read: refused: {args.target[:200]!r} is not a GET of api.github.com under /repos/ or /search/")
        return 1
    try:
        grep = re.compile(args.grep) if args.grep else None
    except re.error as e:
        print(f"gh-read: --grep is not a regular expression: {e}")
        return 1
    accept = ("application/vnd.github.diff" if args.diff else "application/vnd.github.raw" if args.raw
              else "application/vnd.github+json")
    headers = {"Accept": accept, "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "sglang-ci-bot-gh-read"}
    token = os.environ.get("GH_PAT", "")
    if token:
        headers["Authorization"] = f"token {token}"

    resp = None
    for delay in (*RETRY_DELAYS, None):
        try:
            # A job's log redirects to storage off api.github.com; requests does not send the token there.
            resp = requests.get(url, headers=headers, timeout=TIMEOUT, allow_redirects=True)
        except requests.RequestException as e:
            resp, error = None, type(e).__name__
        else:
            error = None
            if resp.status_code < 500:
                break
        if delay is None:
            break
        time.sleep(delay)
    if resp is None:
        print(f"gh-read: no answer ({error})")
        return 1
    if not resp.ok:
        try:
            message = resp.json().get("message", "")
        except ValueError:
            message = resp.text[:300]
        print(f"gh-read: HTTP {resp.status_code}: {message}")
        return 1

    text = resp.text
    if args.fields and not (args.diff or args.raw):
        try:
            text = json.dumps(pick(resp.json(), [f.strip() for f in args.fields.split(",") if f.strip()]), indent=1)
        except ValueError:
            pass
    if grep:
        text = "\n".join(line for line in text.splitlines() if grep.search(line))
    data = text.encode("utf-8", errors="replace")
    sys.stdout.write(data[:MAX_BYTES].decode("utf-8", errors="ignore"))
    if len(data) > MAX_BYTES:
        print(f"\ngh-read: cut at {MAX_BYTES:,} of {len(data):,} bytes; narrow it with --fields, --grep or a smaller page")
    else:
        print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
