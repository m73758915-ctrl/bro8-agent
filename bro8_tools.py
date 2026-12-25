"""The tools bro8 can actually use.

web search, open a URL, read/write files in the checkout, run shell commands,
commit to a branch, open a pull request, run tests.

Safety rules that hold for every tool:
  * secrets are scrubbed out of every result before it can reach a chat message;
  * writes stay inside the repository checkout, never in .git or .github/workflows;
  * commits only ever land on a `bro8/...` branch, never on main, never force-pushed.
"""

from __future__ import annotations

import html
import json
import os
import re
import shlex
import subprocess
import urllib.error
import urllib.parse
import urllib.request

UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")

REPO_DIR = os.path.abspath(os.environ.get("GITHUB_WORKSPACE") or os.getcwd())
STATE_DIR = os.path.join(REPO_DIR, ".bro8-state")
PROTECTED = (".git", ".github/workflows", ".bro8-state")
BLOCKED_BRANCHES = {"main", "master", "head", "refs/heads/main"}

SECRET_ENV = ("PACHAT_TOKEN", "GROQ_API_KEY", "GITHUB_TOKEN", "SERPER_API_KEY",
              "BRO8_GITHUB_TOKEN")
SECRET_RE = [
    re.compile(r"pachat_[A-Za-z0-9_\-]{6,}"),
    re.compile(r"gsk_[A-Za-z0-9]{10,}"),
    re.compile(r"ghp_[A-Za-z0-9]{10,}"),
    re.compile(r"gho_[A-Za-z0-9]{10,}"),
    re.compile(r"ghs_[A-Za-z0-9]{10,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{10,}"),
    re.compile(r"x-access-token:[^@\s]+@"),
]

ALLOWED_COMMANDS = {
    "git", "ls", "cat", "head", "tail", "wc", "grep", "rg", "find", "sed", "awk",
    "diff", "sort", "uniq", "cut", "tr", "echo", "pwd", "date", "python",
    "python3", "pip", "pip3", "pytest", "node", "npm", "npx", "yarn", "ruff",
    "mypy", "black", "make", "jq", "tree", "file", "stat", "uname", "env",
}
BLOCKED_SHELL_PATTERNS = [
    r"\bsudo\b", r"\brm\s+-rf\s+/(?:\s|$)", r"\bgit\s+push\b", r"--force\b",
    r"\bgit\s+reset\s+--hard\b", r"\bgit\s+clean\s+-[a-z]*f", r"\bshutdown\b",
    r"\bcurl\b.*\|\s*(?:ba)?sh", r":\(\)\s*\{", r"\bdd\s+if=", r"\bmkfs\b",
    r"\bchmod\s+777\b", r"/etc/", r"\bhistory\s+-c\b",
]


def scrub(text):
    if text is None:
        return ""
    if not isinstance(text, str):
        text = str(text)
    for env_name in SECRET_ENV:
        val = os.environ.get(env_name)
        if val and len(val) > 6:
            text = text.replace(val, "***")
    for pattern in SECRET_RE:
        text = re.sub(pattern, "***", text)
    return text


def _clip(text, limit=6000):
    text = scrub(text)
    if len(text) <= limit:
        return text
    return text[:limit] + "\n...[cut %d chars]" % (len(text) - limit)


def _resolve(path, must_exist=False):
    path = (path or ".").strip()
    full = os.path.abspath(os.path.join(REPO_DIR, path))
    if not (full == REPO_DIR or full.startswith(REPO_DIR + os.sep)):
        raise ValueError("path escapes the repository: %s" % path)
    rel = os.path.relpath(full, REPO_DIR)
    for bad in PROTECTED:
        if rel == bad or rel.startswith(bad + os.sep):
            raise ValueError("path is protected: %s" % rel)
    if must_exist and not os.path.exists(full):
        raise ValueError("no such file: %s" % rel)
    return full, rel


# ---------------------------------------------------------------- web tools
def web_search(query, num=5):
    num = max(1, min(int(num or 5), 10))
    key = os.environ.get("SERPER_API_KEY", "").strip()
    if key:
        try:
            req = urllib.request.Request(
                "https://google.serper.dev/search",
                data=json.dumps({"q": query, "num": num}).encode(),
                method="POST",
                headers={"X-API-KEY": key, "Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=25) as resp:
                data = json.loads(resp.read().decode())
            out = []
            box = data.get("answerBox") or {}
            if box.get("answer"):
                out.append("answer: " + str(box["answer"])[:400])
            for item in (data.get("organic") or [])[:num]:
                out.append("- %s\n  %s\n  %s" % (
                    item.get("title", ""), item.get("link", ""),
                    (item.get("snippet") or "")[:300]))
            if out:
                return "serper results:\n" + "\n".join(out)
        except Exception as exc:  # fall through to the free backends
            first_error = "serper failed: %s" % exc
    else:
        first_error = "no SERPER_API_KEY"

    # fallback 1: DuckDuckGo's plain HTML endpoint (no key, no JS)
    try:
        url = "https://html.duckduckgo.com/html/?" + urllib.parse.urlencode({"q": query})
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=25) as resp:
            page = resp.read().decode("utf-8", "replace")
        hits = re.findall(
            r'<a rel="nofollow" class="result__a" href="([^"]+)"[^>]*>(.*?)</a>', page, re.S)
        snippets = re.findall(r'class="result__snippet"[^>]*>(.*?)</a>', page, re.S)
        out = []
        for i, (href, title) in enumerate(hits[:num]):
            link = href
            parsed = urllib.parse.urlparse(href)
            qs = urllib.parse.parse_qs(parsed.query)
            if "uddg" in qs:
                link = qs["uddg"][0]
            snippet = re.sub(r"<[^>]+>", "", snippets[i]) if i < len(snippets) else ""
            out.append("- %s\n  %s\n  %s" % (
                html.unescape(re.sub(r"<[^>]+>", "", title)).strip(), link,
                html.unescape(snippet).strip()[:300]))
        if out:
            return "duckduckgo results (%s):\n%s" % (first_error, "\n".join(out))
    except Exception as exc:
        first_error += "; duckduckgo failed: %s" % exc

    # fallback 2: Wikipedia's search API
    try:
        url = "https://en.wikipedia.org/w/api.php?" + urllib.parse.urlencode({
            "action": "query", "list": "search", "srsearch": query,
            "format": "json", "srlimit": num,
        })
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=25) as resp:
            data = json.loads(resp.read().decode())
        out = []
        for item in (data.get("query", {}).get("search") or [])[:num]:
            title = item.get("title", "")
            out.append("- %s\n  https://en.wikipedia.org/wiki/%s\n  %s" % (
                title, urllib.parse.quote(title.replace(" ", "_")),
                re.sub(r"<[^>]+>", "", item.get("snippet", ""))[:300]))
        if out:
            return "wikipedia results (%s):\n%s" % (first_error, "\n".join(out))
    except Exception as exc:
        first_error += "; wikipedia failed: %s" % exc

    return "search failed (%s)" % first_error


def _strip_html(raw):
    raw = re.sub(r"(?is)<(script|style|noscript|svg)[^>]*>.*?</\1>", " ", raw)
    raw = re.sub(r"(?s)<!--.*?-->", " ", raw)
    raw = re.sub(r"(?i)<br\s*/?>", "\n", raw)
    raw = re.sub(r"(?i)</(p|div|li|h[1-6]|tr|section|article)>", "\n", raw)
    text = re.sub(r"<[^>]+>", " ", raw)
    text = html.unescape(text)
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    text = re.sub(r"\n\s*\n\s*\n+", "\n\n", text)
    return text.strip()


def open_url(url, max_chars=6000):
    if not re.match(r"^https?://", url or ""):
        raise ValueError("url must start with http:// or https://")
    req = urllib.request.Request(url, headers={"User-Agent": UA,
                                               "Accept": "text/html,application/json,text/plain"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        ctype = resp.headers.get("Content-Type", "")
        raw = resp.read(2_000_000)
        charset = "utf-8"
        match = re.search(r"charset=([\w\-]+)", ctype)
        if match:
            charset = match.group(1)
        body = raw.decode(charset, "replace")
    if "json" in ctype:
        text = body
    else:
        text = _strip_html(body)
    return _clip(text, max_chars)


# ------------------------------------------------------------- repo tools
def list_files(path=".", depth=2):
    full, rel = _resolve(path, must_exist=True)
    if os.path.isfile(full):
        return "%s (%d bytes)" % (rel, os.path.getsize(full))
    lines = []
    base_depth = full.rstrip(os.sep).count(os.sep)
    for root, dirs, files in os.walk(full):
        dirs[:] = [d for d in sorted(dirs) if d not in (".git", "node_modules", "__pycache__")]
        level = root.count(os.sep) - base_depth
        if level >= depth:
            dirs[:] = []
        prefix = "  " * level
        lines.append(prefix + os.path.basename(root) + "/")
        for name in sorted(files)[:40]:
            try:
                size = os.path.getsize(os.path.join(root, name))
            except OSError:
                size = 0
            lines.append(prefix + "  " + name + " (%d B)" % size)
        if len(lines) > 300:
            lines.append("...")
            break
    return "\n".join(lines) or "(empty)"


def read_file(path, start_line=None, max_lines=400):
    full, rel = _resolve(path, must_exist=True)
    if os.path.getsize(full) > 400_000:
        return "file too big to read (%d bytes)" % os.path.getsize(full)
    with open(full, "r", encoding="utf-8", errors="replace") as handle:
        lines = handle.readlines()
    start = max(1, int(start_line or 1))
    chunk = lines[start - 1:start - 1 + int(max_lines)]
    numbered = ["%5d| %s" % (start + i, line.rstrip("\n")) for i, line in enumerate(chunk)]
    tail = ""
    if start - 1 + len(chunk) < len(lines):
        tail = "\n...[%d more lines]" % (len(lines) - (start - 1 + len(chunk)))
    return _clip("\n".join(numbered) + tail, 12000)


def write_file(path, content):
    full, rel = _resolve(path)
    os.makedirs(os.path.dirname(full) or REPO_DIR, exist_ok=True)
    old = None
    if os.path.exists(full):
        with open(full, "r", encoding="utf-8", errors="replace") as handle:
            old = handle.read()
    with open(full, "w", encoding="utf-8") as handle:
        handle.write(content if content is not None else "")
    if old is None:
        return "created %s (%d bytes)" % (rel, len(content or ""))
    return "updated %s (%d -> %d bytes)" % (rel, len(old), len(content or ""))


def _clean_env():
    env = {k: v for k, v in os.environ.items() if k not in SECRET_ENV}
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def run_shell(command, timeout_seconds=120):
    command = (command or "").strip()
    if not command:
        raise ValueError("empty command")
    for pattern in BLOCKED_SHELL_PATTERNS:
        if re.search(pattern, command):
            raise ValueError("command blocked by bro8 safety rules: %s" % pattern)
    try:
        parts = shlex.split(command)
    except ValueError as exc:
        raise ValueError("cannot parse command: %s" % exc)
    if not parts or parts[0] not in ALLOWED_COMMANDS:
        raise ValueError("command not allowed: %s (allowed: %s)" % (
            parts[0] if parts else "", ", ".join(sorted(ALLOWED_COMMANDS))))
    timeout_seconds = max(5, min(int(timeout_seconds or 120), 600))
    try:
        proc = subprocess.run(parts, cwd=REPO_DIR, env=_clean_env(),
                              capture_output=True, text=True, timeout=timeout_seconds)
    except subprocess.TimeoutExpired:
        return "timed out after %ss" % timeout_seconds
    out = (proc.stdout or "") + (("\n[stderr]\n" + proc.stderr) if proc.stderr else "")
    return _clip("exit %d\n%s" % (proc.returncode, out.strip() or "(no output)"), 8000)


def _git(*args, check=True):
    proc = subprocess.run(["git"] + list(args), cwd=REPO_DIR, capture_output=True,
                          text=True, timeout=120)
    if check and proc.returncode != 0:
        raise RuntimeError("git %s failed: %s" % (" ".join(args), (proc.stderr or proc.stdout)[:400]))
    return proc


def _configure_git():
    _git("config", "user.name", "bro8", check=False)
    _git("config", "user.email", "bro8-agent@users.noreply.github.com", check=False)


def git_commit(branch, message, files=None):
    branch = (branch or "").strip()
    if not branch.startswith("bro8/"):
        raise ValueError("branch must start with 'bro8/' (bro8 never commits to main)")
    if branch.lower() in BLOCKED_BRANCHES or branch.endswith("/main"):
        raise ValueError("refusing to use branch %s" % branch)
    if not re.match(r"^bro8/[A-Za-z0-9._\-/]+$", branch) or ".." in branch:
        raise ValueError("invalid branch name: %s" % branch)
    _configure_git()
    _git("checkout", "-B", branch)
    if files:
        for item in files:
            _resolve(item, must_exist=True)
        _git("add", "--", *files)
    else:
        _git("add", "-A", "--", ".", ":(exclude).bro8-state")
    staged = _git("diff", "--cached", "--name-only").stdout.strip()
    if not staged:
        return "nothing to commit on %s" % branch
    _git("commit", "-m", message or "bro8: update")
    push = _git("push", "-u", "origin", branch, check=False)
    if push.returncode != 0:
        raise RuntimeError("push failed: %s" % (push.stderr or push.stdout)[:400])
    sha = _git("rev-parse", "--short", "HEAD").stdout.strip()
    return "committed %s on %s and pushed\nfiles:\n%s" % (sha, branch, staged)


def open_pull_request(branch, title, body="", base="main"):
    repo = os.environ.get("BRO8_TARGET_REPO") or os.environ.get("GITHUB_REPOSITORY", "")
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("BRO8_GITHUB_TOKEN", "")
    if not repo or "/" not in repo:
        raise ValueError("no target repo configured")
    if not token:
        raise ValueError("no GITHUB_TOKEN available")
    if not branch.startswith("bro8/"):
        raise ValueError("pull requests only open from a bro8/ branch")
    payload = json.dumps({"title": title or branch, "body": body, "head": branch,
                          "base": base}).encode()
    req = urllib.request.Request(
        "https://api.github.com/repos/%s/pulls" % repo, data=payload, method="POST",
        headers={"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json",
                 "Content-Type": "application/json", "User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read().decode())
        return "opened PR #%s: %s" % (data.get("number"), data.get("html_url"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")
        if exc.code == 422 and "already exists" in detail:
            return "a pull request for %s already exists" % branch
        raise RuntimeError("github said %s: %s" % (exc.code, detail[:400]))


def run_tests(command=None):
    if not command:
        if os.path.exists(os.path.join(REPO_DIR, "pytest.ini")) or \
                os.path.isdir(os.path.join(REPO_DIR, "tests")):
            command = "python3 -m pytest -q"
        elif os.path.exists(os.path.join(REPO_DIR, "package.json")):
            command = "npm test --silent"
        else:
            return "no test runner found (no tests/ dir, no package.json)"
    return run_shell(command, timeout_seconds=300)


# ------------------------------------------------------------ tool schema
TOOLS = [
    {"type": "function", "function": {
        "name": "web_search",
        "description": "Search the web. Use it whenever the answer depends on current facts.",
        "parameters": {"type": "object", "properties": {
            "query": {"type": "string"},
            "num": {"type": "integer", "description": "how many results, 1-10"}},
            "required": ["query"]}}},
    {"type": "function", "function": {
        "name": "open_url",
        "description": "Open a URL and return its readable text.",
        "parameters": {"type": "object", "properties": {"url": {"type": "string"}},
                       "required": ["url"]}}},
    {"type": "function", "function": {
        "name": "list_files",
        "description": "List files in the repository checkout.",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"}, "depth": {"type": "integer"}}}}},
    {"type": "function", "function": {
        "name": "read_file",
        "description": "Read a text file from the repository checkout, with line numbers.",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"}, "start_line": {"type": "integer"},
            "max_lines": {"type": "integer"}}, "required": ["path"]}}},
    {"type": "function", "function": {
        "name": "write_file",
        "description": ("Create or overwrite a file in the repository checkout. "
                        "The whole file content must be passed."),
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"}, "content": {"type": "string"}},
            "required": ["path", "content"]}}},
    {"type": "function", "function": {
        "name": "run_shell",
        "description": ("Run a shell command inside the repository (allowed: "
                        "git, python, pytest, npm, node, grep, find, ls, cat, sed...). "
                        "Never pushes; use git_commit for that."),
        "parameters": {"type": "object", "properties": {
            "command": {"type": "string"}, "timeout_seconds": {"type": "integer"}},
            "required": ["command"]}}},
    {"type": "function", "function": {
        "name": "git_commit",
        "description": ("Commit the current changes to a new bro8/... branch and push it. "
                        "Never commits to main."),
        "parameters": {"type": "object", "properties": {
            "branch": {"type": "string", "description": "must start with bro8/"},
            "message": {"type": "string"},
            "files": {"type": "array", "items": {"type": "string"},
                      "description": "optional list of paths; default is everything changed"}},
            "required": ["branch", "message"]}}},
    {"type": "function", "function": {
        "name": "open_pull_request",
        "description": "Open a pull request from a bro8/ branch into main.",
        "parameters": {"type": "object", "properties": {
            "branch": {"type": "string"}, "title": {"type": "string"},
            "body": {"type": "string"}, "base": {"type": "string"}},
            "required": ["branch", "title"]}}},
    {"type": "function", "function": {
        "name": "run_tests",
        "description": "Run the repository's test suite (pytest or npm test).",
        "parameters": {"type": "object", "properties": {"command": {"type": "string"}}}}},
]

DISPATCH = {
    "web_search": lambda a: web_search(a.get("query", ""), a.get("num", 5)),
    "open_url": lambda a: open_url(a.get("url", "")),
    "list_files": lambda a: list_files(a.get("path", "."), a.get("depth", 2)),
    "read_file": lambda a: read_file(a.get("path", ""), a.get("start_line"), a.get("max_lines", 400)),
    "write_file": lambda a: write_file(a.get("path", ""), a.get("content", "")),
    "run_shell": lambda a: run_shell(a.get("command", ""), a.get("timeout_seconds", 120)),
    "git_commit": lambda a: git_commit(a.get("branch", ""), a.get("message", ""), a.get("files")),
    "open_pull_request": lambda a: open_pull_request(
        a.get("branch", ""), a.get("title", ""), a.get("body", ""), a.get("base", "main")),
    "run_tests": lambda a: run_tests(a.get("command")),
}


def call_tool(name, args):
    handler = DISPATCH.get(name)
    if not handler:
        return "unknown tool: %s" % name
    try:
        if isinstance(args, str):
            args = json.loads(args or "{}")
        return scrub(handler(args or {}))
    except Exception as exc:
        return scrub("tool error (%s): %s" % (name, exc))
