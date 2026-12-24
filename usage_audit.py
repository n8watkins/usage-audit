#!/usr/bin/env python3
"""
usage_audit.py - where Claude Code and Codex tokens go, week by week. No model is involved.

  python3 usage_audit.py snapshot              read the transcripts and save the totals permanently
  python3 usage_audit.py weekly                what the schedule runs: snapshot, then the one-page report
  python3 usage_audit.py report --week 2026-W51   write one week's report again
  python3 usage_audit.py audit --days 30       the long audit: where tokens go, waste, results, changes
  python3 usage_audit.py outcomes --days 30    heavy sessions against merged pull requests and releases
  python3 usage_audit.py compare --days 7      this count against ccusage and VibeLog, day by day
  python3 usage_audit.py doctor                what was found, what could not be read
  python3 usage_audit.py schedule show         the Windows schedule in plain words (then: on, test, status, off)

What it reads:   Claude Code transcripts (.claude/projects and projects-archive, in WSL and in Windows),
                 Codex rollouts (.codex), stats-cache.json, and a few named settings. All read-only.
What it keeps:   token counts, times, project, branch and file names, session titles, and one-way hashes of ids.
                 It never keeps prompts, replies, commands or tool output, and never opens credential files.
Where it writes: ~/usage-audit (change with USAGE_AUDIT_HOME) and a copy in the Windows user folder.
Network:         none, except asking GitHub for merged pull requests and releases through your own `gh`.

Dollar figures are token counts multiplied by public API prices. They are estimates of what the same work
would cost on the API, not what you paid on a plan.

Optional ~/usage-audit/config.json: {"github": false, "windows_copy": false or "/mnt/c/...", "vibelog_folder": "...",
"extra_claude_folders": [...], "extra_codex_folders": [...]}. Python 3.8 or newer, standard library only.
"""
import argparse
import bz2
import calendar
import csv
import datetime as dt
import getpass
import gzip
import hashlib
import html
import json
import lzma
import multiprocessing
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tarfile
import time
import zipfile
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

try:
    import fcntl
except ImportError:  # native Windows Python
    fcntl = None

VERSION = "1.0"
PARSER = 1  # raise this when parsing changes, so that every transcript is read again

# --------------------------------------------------------------------------------------------- prices
# US dollars per million tokens. Override or add models with ~/usage-audit/prices.json:
#   {"claude-opus-9": [input, 5-minute cache write, 1-hour cache write, cache read, output]}
PRICES_READ = "24 December 2026"
POOL_FROM = 50e6  # bytes to read before it is worth starting several processes
CLAUDE_PRICES = {  # platform.claude.com/docs/en/about-claude/pricing
    "claude-fable-5-2": (8, 10, 16, 0.20, 40), "claude-mythos-5-2": (8, 10, 16, 0.20, 40),
    "claude-fable-5-1": (10, 12.5, 20, 0.25, 50), "claude-mythos-5-1": (10, 12.5, 20, 0.25, 50),
    "claude-fable-5": (10, 12.5, 20, 1.00, 50), "claude-mythos-5": (10, 12.5, 20, 1.00, 50),
    "claude-opus-5-6": (4, 5, 8, 0.20, 20), "claude-opus-5-5": (4, 5, 8, 0.20, 20),
    "claude-opus-5": (5, 6.25, 10, 0.50, 25), "claude-opus-4-8": (5, 6.25, 10, 0.50, 25),
    "claude-opus-4-7": (5, 6.25, 10, 0.50, 25), "claude-opus-4-6": (5, 6.25, 10, 0.50, 25),
    "claude-opus-4-5": (5, 6.25, 10, 0.50, 25),
    "claude-opus-4-1": (15, 18.75, 30, 1.50, 75), "claude-opus-4": (15, 18.75, 30, 1.50, 75),
    "claude-sonnet-5-6": (2, 2.5, 4, 0.10, 10), "claude-sonnet-5-5": (2, 2.5, 4, 0.10, 10),
    "claude-sonnet-5": (2, 2.5, 4, 0.20, 10),
    "claude-sonnet-4-6": (3, 3.75, 6, 0.30, 15), "claude-sonnet-4-5": (3, 3.75, 6, 0.30, 15),
    "claude-sonnet-4": (3, 3.75, 6, 0.30, 15),
    "claude-haiku-5-5": (0.10, 0.125, 0.20, 0.01, 0.50), "claude-haiku-4-5": (1, 1.25, 2, 0.10, 5),
}
HAIKU55_LONG = (0.50, 0.625, 1.00, 0.05, 2.50)  # Haiku 5.5 prompts above 100,000 tokens
FAST_PRICE = {"claude-opus-4-6": 6.0, "claude-opus-4-7": 6.0}  # fast mode; twice the normal price on all other models
WEB_SEARCH = 0.01  # per search
CODEX_PRICES = {  # LiteLLM's public price list (OpenAI's own page could not be opened): input, cached, cache write, output
    "gpt-5": (1.25, 0.125, 1.25, 10), "gpt-5-codex": (1.25, 0.125, 1.25, 10), "gpt-5-mini": (0.25, 0.025, 0.25, 2),
    "gpt-5-nano": (0.05, 0.005, 0.05, 0.4), "gpt-5.1": (1.25, 0.125, 1.25, 10), "gpt-5.1-codex": (1.25, 0.125, 1.25, 10),
    "gpt-5.1-codex-max": (1.25, 0.125, 1.25, 10), "gpt-5.1-codex-mini": (0.25, 0.025, 0.25, 2),
    "gpt-5.2": (1.75, 0.175, 1.75, 14), "gpt-5.2-codex": (1.75, 0.175, 1.75, 14), "gpt-5.3-codex": (1.75, 0.175, 1.75, 14),
    "gpt-5.4": (2.5, 0.25, 2.5, 15), "gpt-5.4-mini": (0.75, 0.075, 0.75, 4.5), "gpt-5.4-nano": (0.2, 0.02, 0.2, 1.25),
    "gpt-5.5": (5, 0.5, 5, 30), "gpt-5.6": (5, 0.5, 6.25, 30), "gpt-5.6-sol": (5, 0.5, 6.25, 30),
    "gpt-5.6-terra": (2, 0.2, 2.5, 12), "gpt-5.6-luna": (0.2, 0.02, 0.25, 1.2),
    "gpt-6-astra": (10, 1, 12.5, 50), "gpt-6-sol": (2, 0.2, 2.5, 10), "gpt-6-luna": (0.1, 0.01, 0.125, 0.5),
    "gpt-6.1-sol": (2, 0.1, 2.5, 10), "gpt-6.1-terra": (1, 0.05, 1.25, 5), "gpt-6.2-astra": (8, 0.4, 10, 40),
    "gpt-6.2-sol": (2, 0.1, 2.5, 10), "gpt-6.3-astra": (8, 0.4, 10, 40), "o3": (2, 0.5, 2, 8), "o4-mini": (1.1, 0.275, 1.1, 4.4),
}
CODEX_NO_LONG_TIER = {"gpt-5.4-mini", "gpt-5.4-nano"}  # other models from gpt-5.4 on: above 272,000 tokens, 2x input, 1.5x output
CODEX_TIERS = {"fast": 1, "priority": 1, "flex": 2, "ultrafast": 3}

FAST, US, FIRST, COPY = 1, 2, 4, 8  # msg.flags; COPY: repeated from the session this one was forked from
EDIT, READ, AGENT, COMMIT, PUSH, PRNEW, PRMERGE, RELEASE, DISCARD, WAIT, WRITE, COPIED, SHELL = (1 << i for i in range(13))  # tool.flags
CHANGES = EDIT | COMMIT | PUSH | PRNEW | PRMERGE | RELEASE | DISCARD | SHELL  # SHELL: a shell command that writes, moves or deletes files
WHY = {1: "cache expired", 2: "context changed", 3: "compacted or cleared", 4: "model switched"}
KIND = {0: "main conversation", 1: "subagents", 2: "workflow agents"}
HIGH = ("xhigh", "max")
CHARS_PER_TOKEN = 3.3  # rough: used only to size tool output
LONG_CTX = 150_000
BIG_OUTPUT = 20_000  # characters
MANY_CALLS = 400  # calls in one main conversation
SMALL = {"calls": 3, "tools": 3}


class Trouble(Exception):
    """Something the user has to know, in one plain sentence. Shown without a traceback."""


class OutOfTime(BaseException):
    """The script's own time limit. Not an Exception, so that the code that skips damaged files cannot swallow it."""


# --------------------------------------------------------------------------------------------- small helpers
def home_dir():
    return Path(os.environ.get("USAGE_AUDIT_HOME") or Path.home() / "usage-audit").expanduser()


def h64(s):
    return int.from_bytes(hashlib.blake2b(s.encode("utf-8", "replace"), digest_size=8).digest(), "big", signed=True)


def num(v):
    return int(v) if isinstance(v, (int, float)) and v > 0 else 0


def text(v, n=300):
    """A string that can be stored. Anything else becomes empty, and half an emoji becomes a question mark."""
    return v[:n].encode("utf-8", "replace").decode("utf-8") if isinstance(v, str) else ""


def iso_ms(s):
    """Milliseconds since 1970 from an ISO time or a number; 0 when it is unreadable or not between 2017 and 2100."""
    try:
        if isinstance(s, (int, float)):
            ms = int(s if s > 1e11 else s * 1000)
        elif len(s) >= 20 and s[10] == "T" and s[-1] == "Z":
            sec = calendar.timegm((int(s[:4]), int(s[5:7]), int(s[8:10]), int(s[11:13]), int(s[14:16]), int(s[17:19])))
            ms = sec * 1000 + int((s[20:-1] + "000")[:3])
        else:
            ms = int(dt.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp() * 1000)
    except (ValueError, TypeError, AttributeError, IndexError, OverflowError, OSError):
        return 0
    return ms if 1_483_228_800_000 < ms < 4_102_444_800_000 else 0


_days = {}


def day_of(ms):
    """Local calendar day as a number, 20261224."""
    q = ms // 900_000  # time zones move in quarter hours
    if q not in _days:
        d = dt.datetime.fromtimestamp(q * 900)
        _days[q] = d.year * 10000 + d.month * 100 + d.day
    return _days[q]


def dnum(d):
    return d.year * 10000 + d.month * 100 + d.day


def ddate(n):
    return dt.date(n // 10000, n // 100 % 100, n % 100)


def week_name(d):
    y, w, _ = d.isocalendar()
    return "%d-W%02d" % (y, w)


def week_days(name):
    y, w = name.split("-W")
    first = dt.date(int(y), 1, 4)
    first += dt.timedelta(days=-first.weekday(), weeks=int(w) - 1)
    return first, first + dt.timedelta(days=6)


def last_full_week(today=None):
    today = today or dt.date.today()
    return week_name(today - dt.timedelta(days=today.weekday() + 7))


def span(a, b):
    if a == b:
        return "%d %s" % (a.day, a.strftime("%b %Y"))
    if (a.year, a.month) == (b.year, b.month):
        return "%d–%d %s" % (a.day, b.day, b.strftime("%b %Y"))
    return "%d %s – %d %s" % (a.day, a.strftime("%b" if a.year == b.year else "%b %Y"), b.day, b.strftime("%b %Y"))


def money(x):
    if x and abs(x) < 10:
        return "$%.2f" % x
    return "${:,.0f}".format(x)


def big(n):
    for size, unit in ((1e9, "B"), (1e6, "M"), (1e3, "k")):
        if n >= size:
            return ("%.1f %s" if n < 100 * size else "%.0f %s") % (n / size, unit)
    return str(int(n))


def many(n, word, plural=None):
    return "{:,} {}".format(n, word if n == 1 else plural or word + "s")


def pct(a, b):
    return "%.0f%%" % (100.0 * a / b) if b else "–"


def versus(now, before):
    if not before:
        return "with nothing recorded the week before"
    c = float(now) / before - 1
    if abs(c) < 0.03:
        return "about the same as the week before"
    return "%.0f times the week before" % (c + 1) if c > 3 else "%s %.0f%% on the week before" % ("up" if c > 0 else "down", abs(c) * 100)


def change(now, before):
    if not before:
        return "new" if now else "–"
    c = 100.0 * (now - before) / before
    return "%+.0f%%" % c if abs(c) < 1000 else "×%.0f" % (now / before)


def norm_model(s):
    s = re.sub(r"\[.*?\]$", "", str(s or "").strip().lower()).rsplit("/", 1)[-1]
    s = re.sub(r"^(?:[a-z-]+\.)?anthropic\.", "", s)
    s = re.sub(r"[-@]20\d\d-?\d\d-?\d\d", "", s)
    return re.sub(r"(?:-v\d+(?::\d+)?|-latest)$", "", s) or "unknown"


def nice_model(s):
    m = re.match(r"claude-([a-z]+)-(\d+)(?:-(\d+))?$", s)
    return "%s %s%s" % (m.group(1).title(), m.group(2), "." + m.group(3) if m.group(3) else "") if m else s


SECRET = re.compile(r"""(?ix)
    \w+://\S+ | \S+@\S+                                                    # links, connection strings, e-mail addresses
  | (?:pass(?:word|wd|phrase)|pwd|secret|token|api[_-]?key|credential)\w*  # password=..., token: ..., password is ..., token abc123...
    (?: \s*[=:]\s*\S+ | \s+is\s+\S+ | \s+(?=\S*\d)\S{6,} )
  | (?: sk[-_] | [pr]k_ | gh[pousr]_ | github_pat_ | xox[a-z]- | glpat- | eyj | (?-i:AKIA|ASIA) )[\w.-]{8,}
  | \b[\w+/=-]{24,}\b | \b(?=\w*\d)(?=\w*[a-z])\w{12,}\b                  # long keys and ids
""")


def short_title(s):
    return SECRET.sub("…", re.sub(r"\s+", " ", text(s, 1000))).replace("|", "/").strip()[:60]


def run_out(cmd, timeout=30, cwd=None):
    """Standard output of a command, or None if it is missing, fails or takes too long."""
    try:
        r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL, timeout=timeout, cwd=cwd)
        return r.stdout.decode("utf-8", "replace") if r.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None


# --------------------------------------------------------------------------------------------- where the data is
def own_file(name):
    """config.json or prices.json from the data folder, {} when there is none. One that cannot be read stops the run, because it can hold
    a "no" to the Windows copy or to GitHub."""
    p = home_dir() / name
    try:
        c = json.loads(p.read_text("utf-8-sig"))
        if isinstance(c, dict):
            return c
        said = "it has to hold one {...} block"
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        said = str(e) if isinstance(e, json.JSONDecodeError) else type(e).__name__
    raise Trouble("%s could not be read (%s). Correct it or delete it, then try again." % (p, said))


def config():
    return own_file("config.json")


def windows_users():
    """Windows user folders, seen from WSL, that hold Claude or Codex data (or that we may write to)."""
    base, found = Path(os.environ.get("USAGE_AUDIT_WINUSERS") or "/mnt/c/Users"), []
    try:
        for p in sorted(base.iterdir()):
            if p.name.lower() in ("public", "default", "default user", "all users") or p.is_symlink():
                continue
            try:
                if p.is_dir() and ((p / ".claude").is_dir() or (p / ".codex").is_dir()):
                    found.append(p)
            except OSError:
                pass
    except OSError:
        pass
    return found


def sources(env=os.environ):
    """[(tool, label, folder)], each real folder once."""
    out, seen, home, cfg = [], set(), Path.home(), config()

    def add(tool, label, p):
        try:
            real = os.path.realpath(str(p))
            if os.path.isdir(real) and real not in seen:
                seen.add(real)
                out.append((tool, label, real))
        except OSError:
            pass

    for d in (env.get("CLAUDE_CONFIG_DIR") or "").split(","):
        if d.strip():
            add("claude", "live", Path(d.strip()).expanduser() / "projects")
    add("claude", "live", home / ".claude" / "projects")
    add("claude", "live", home / ".config" / "claude" / "projects")
    add("claude", "archive", home / ".claude" / "projects-archive")
    for u in windows_users():
        add("claude", "windows", u / ".claude" / "projects")
        add("claude", "windows archive", u / ".claude" / "projects-archive")
    for p in cfg.get("extra_claude_folders", []):
        add("claude", "extra", Path(local_path(p)).expanduser())
    chosen = [Path(env.get("CODEX_HOME")).expanduser()] if env.get("CODEX_HOME") else []
    for d in chosen + [home / ".codex"] + [u / ".codex" for u in windows_users()]:
        label = "windows" if d.parent in windows_users() else "live"
        add("codex", label, d / "sessions")
        add("codex", label + " archive", d / "archived_sessions")
    for p in cfg.get("extra_codex_folders", []):
        add("codex", "extra", Path(local_path(p)).expanduser())
    return out


PLAIN = (".jsonl", ".jsonl.gz", ".jsonl.bz2", ".jsonl.xz", ".jsonl.zst")
BUNDLE = (".zip", ".tar", ".tgz", ".tar.gz", ".tar.bz2", ".tar.xz", ".tar.zst")
ARCHIVES = (".7z", ".rar", ".lz4", ".br", ".zst", ".gz", ".bz2", ".xz", ".db", ".sqlite", ".parquet")  # reported when they cannot be read


def walk(root):
    """Yield (relative path, size, mtime) of readable files; count the rest by type."""
    other = Counter()
    jobs = []
    for folder, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d != "tool-results"]
        for f in files:
            low = f.lower()
            if low == "journal.jsonl":
                continue
            if low.endswith(PLAIN) or low.endswith(BUNDLE):
                p = os.path.join(folder, f)
                try:
                    st = os.stat(p)
                    jobs.append((os.path.relpath(p, root), st.st_size, st.st_mtime_ns))
                except OSError:
                    other["unreadable"] += 1
            elif not low.endswith((".json", ".md", ".txt", ".js")):
                other[os.path.splitext(low)[1] or "no extension"] += 1
    return jobs, other


# --------------------------------------------------------------------------------------------- reading transcripts
def members(path, rel):
    """Yield (name, iterator of lines) for a transcript or a bundle of transcripts."""
    low = path.lower()
    if low.endswith(".jsonl"):
        with open(path, "rb", 1 << 20) as f:
            yield rel, f
    elif low.endswith(".zip"):
        with zipfile.ZipFile(path) as z:
            for n in z.namelist():
                if n.lower().endswith(".jsonl") and not n.endswith("journal.jsonl"):
                    with z.open(n) as f:
                        yield n, f
    else:
        opener = {".gz": gzip.open, "tgz": gzip.open, "bz2": bz2.open, ".xz": lzma.open}.get(low[-3:])
        proc = None
        if low.endswith(".zst"):
            if not shutil.which("zstd"):
                raise RuntimeError("needs zstd")
            proc = subprocess.Popen(["zstd", "-dcq", "--", path], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            stream = proc.stdout
        else:
            stream = opener(path, "rb") if opener else open(path, "rb")
        try:
            if ".jsonl." in low:
                yield rel[:rel.lower().rindex(".jsonl") + 6], stream
            else:
                with tarfile.open(fileobj=stream, mode="r|") as t:
                    for m in t:
                        if m.isfile() and m.name.lower().endswith(".jsonl") and not m.name.endswith("journal.jsonl"):
                            yield m.name, t.extractfile(m)
        finally:
            stream.close()
            if proc:
                proc.wait()
        if proc and proc.returncode and ".jsonl." in low:
            raise EOFError("damaged archive")


GIT = r"\bgit(?:\s+-[Cc]\s+(?!-)(?:[^\s'\"]|'[^']*'|\"[^\"]*\")+|\s+(?!-[Cc]\s)-[\w-]+(?:=\S+)?)*\s+"
BASH = [(COMMIT, GIT + r"commit(?![\w-])"), (PUSH, GIT + r"push(?![\w-])"), (PRNEW, r"\bgh\s+pr\s+create\b"), (PRMERGE, r"\bgh\s+pr\s+merge\b"),
        (RELEASE, r"\bgh\s+release\s+create\b|\bnpm\s+publish\b|\brelease-kit\s+release\b|\bwrangler\s+(?:deploy|publish)\b|"
                  r"\bvercel\b[^|;&\n]*--prod\b|\bnpm\s+run\s+(?:release|deploy)\b(?!:check)"),
        (DISCARD, GIT + r"(?:reset\s+--hard|checkout\s+(?:--|\.)(?:\s|$)|restore\s+(?!--staged)|clean\s+-\w*f|stash\s+drop|revert\s)"),
        (WAIT, r"\bsleep\s+\d|\bgh\s+run\s+watch\b|(?i:\bstart-sleep\b)")]
BASH = [(bit, re.compile(rx)) for bit, rx in BASH]
PROGRAMS = set("""awk bash bun cargo cat cd cmake cp curl cut deno diff docker docker-compose du echo eslint fd find gh git go grep head
jq kubectl less ls make mkdir mv node npm npx pip playwright pnpm prettier psql pytest python python3 rg rm ruff rustc sed sh sort sqlite3
ssh tail tar tee test tree tsc tsx uv vitest wc wget wrangler xargs yarn""".split())
LOOKUPS = {"awk", "cat", "diff", "fd", "find", "grep", "head", "jq", "less", "ls", "rg", "sed", "tail", "tree", "wc"}
HARMLESS = {"cd", "cut", "date", "echo", "printf", "pwd", "sort", "tr", "true", "uniq", "which"}  # not sleep: whoever waits expects a change
WRITERS = {"cp", "ln", "mkdir", "mv", "patch", "rm", "rsync", "tee", "touch", "truncate", "unzip"}
PS_LOOKUPS = {"get-content", "get-childitem", "select-string", "gc", "gci", "dir", "type", "findstr"}  # PowerShell's own commands and short names
PS_HARMLESS = {"select-object", "where-object", "sort-object", "measure-object", "format-table", "format-list", "out-string", "write-output", "write-host", "test-path"}
PS_WRITERS = set("""set-content add-content clear-content out-file new-item remove-item copy-item move-item rename-item tee-object expand-archive export-csv
sc ac ni ri cpi mi rni copy move ren del erase md rd rmdir""".split())
PROGRAMS |= PS_LOOKUPS | PS_HARMLESS | PS_WRITERS
WRAPPERS = {"sudo", "time", "command", "env", "nohup", "exec", "do", "then", "else", "elif", "if", "while", "until", "!"}  # what follows is the command
SCRIPTS = {"bun", "deno", "node", "npx", "perl", "py", "python", "python3", "ruby", "tsx", "uv"}
SCRIPT_WRITES = re.compile(r"""\.write_(?:text|bytes)\(|\bopen\([^\n]{0,200}?,\s*(?:mode=)?['"][rb]*[wax+]|\b(?:write|append)File(?:Sync)?\(|\bBun\.write\("""
                           r"""|\bfs\.(?:rm|rename|unlink|copyFile|cp)\w*\(|\bshutil\.\w+\(|\bos\.(?:remove|rename|replace|unlink|rmdir|makedirs|mkdir)\(""")
GIT_LOOK = re.compile(GIT + r"(?:status|log|diff|show|blame|ls-files|rev-parse|grep|describe|cat-file)(?![\w-])")
# not add, commit, push, fetch, pull or switch: those move versions around, and a commit and a push have their own flags
GIT_WRITES = re.compile(GIT + r"(?:apply|am|merge|rebase|cherry-pick|rm|mv|stash(?!\s+(?:list|show|drop|clear)\b))(?![\w-])")
# quoted text, an escaped character, a comment
ASIDE = {"Bash": re.compile(r"'[^']*'|\"(?:[^\"\\]|\\.)*\"|\\.|(?<!\S)#[^\n]*", re.S),
         "PowerShell": re.compile(r"@(?P<q>['\"])[ \t]*\r?\n.*?\n(?P=q)@|'[^']*'|\"(?:[^\"`]|`.)*\"|`.|<#.*?#>|(?<!\S)#[^\n]*", re.S)}
SHELLS = re.compile(r"\b(?:bash|sh|zsh|pwsh|powershell)(?:\.exe)?\s", re.I)
PR_URL = re.compile(r"github\.com/([\w.-]+)/([\w.-]+)/pull/(\d+)")
SAFE_NAME = re.compile(r"[\w.:-]{1,80}")


def without_heredocs(cmd):
    """A shell command without the file contents and scripts written inside it."""
    out, end, inside = [], None, []
    for line in cmd[:200000].split("\n"):
        if end is not None:
            inside.append(line)
            if line.strip() == end:
                end, inside = None, []
            continue
        m = re.search(r"(?<!<)<<-?\s*(['\"]?)([A-Za-z_]\w*)\1", line)
        end = m.group(2) if m else None
        out.append(line)
    return "\n".join(out + inside)[:20000]  # without its last line it was no such text, but a shift such as 1 << n


def bare_command(cmd, tool, depth=0):
    """A command without its quoted text and comments, so that words in them are not taken for commands. A script handed to another shell
    (bash -c "...") stays."""
    def plain(m):
        q, at = m.group(), m.start()
        if q[0] in "'\"" and depth < 2 and re.search(r"\s-\w*c(?:ommand)?\s+$", cmd[max(0, at - 12):at], re.I) and SHELLS.search(re.split(r"[|;&\n]", cmd[max(0, at - 200):at])[-1]):
            return "\n" + bare_command(q[1:-1].replace('\\"', '"'), tool, depth + 1) + "\n"
        return "Q" if q[0] in "'\"@" else "" if q[0] in "#<" else " " if q[1:] == "\n" else "_"

    return ASIDE[tool].sub(plain, cmd)


def shell_facts(bare, tool, cmd):
    """(first program, only looks at files, changes files) for a bare command. Program names come from a fixed list, so that no other
    text is ever kept. The full command is only searched for scripts that write files."""
    ps = tool == "PowerShell"
    first, looks, writes, only = None, False, False, True
    for part in re.split(r"&&|\|\|?|;|\n|[{}]" if ps else r"&&|\|\|?|;|\n", bare):
        part = re.sub(r"^\s*\$[\w:.]+\s*\+?=", "", part) if ps else part
        words = [w for w in part.strip().lstrip("({$&! ").split() if not re.match(r"^\w+=", w)]
        while words and words[0] in WRAPPERS:
            words.pop(0)
        if words and words[0] == "timeout":
            words = words[2:]
        if words and words[0] == "xargs":
            words = words[1:]
            while words and (words[0][0] == "-" or words[0] in ("{}", "%") or words[0].isdigit()):
                words.pop(0)
        if not words:
            continue
        p = re.sub(r"\.exe$", "", re.split(r"[\\/]", words[0])[-1].lower()) if ps else words[0].rsplit("/", 1)[-1]
        if p != "cd":
            first = first or (p if p in PROGRAMS else "other")
        look = p in LOOKUPS or (ps and p in PS_LOOKUPS) or (p == "git" and bool(GIT_LOOK.search(part + " ")))
        looks, only = looks or look, only and (look or p in HARMLESS or (ps and p in PS_HARMLESS))
        writes = (writes or p in WRITERS or (ps and p in PS_WRITERS) or (p == "git" and bool(GIT_WRITES.search(part + " ")))
                  or (p in ("sed", "perl", "ruby") and bool(re.search(r"\s-(?:\w*i(?![\w-])|i[.Q]|-in-place)", part)))
                  or (p == "find" and bool(re.search(r"\s-(?:delete\b|exec(?:dir)?\s+(?:\S*/)?(?:rm|mv|cp|touch|truncate|sed\s+(?:-\w+\s+)*-i)\b)", part)))
                  or (p in SCRIPTS and bool(SCRIPT_WRITES.search(cmd[:200000]))))
    writes = writes or bool(re.search(r">\s*(?!&|/dev/null|\$null)[^\s>&|;]" + (r"|::(?:Write|Append)All\w*\(|::(?:Delete|Move|Copy|Replace)\(" if ps else ""), bare, re.I))
    return first or "other", looks and only and not writes, writes


def limit_kind(message):
    c = message.get("content")
    text = c if isinstance(c, str) else " ".join(b.get("text", "") for b in c or [] if isinstance(b, dict))
    t = text[:400].lower().replace("’", "'")
    if "not your usage limit" in t or (re.search(r"rate[ -]limit", t) and "hit your" not in t):
        return None  # the server was busy; that is not the plan's limit
    if "limit" not in t or not re.search(r"hit your|limit reached|reached your|out of (?:extra )?usage|usage limit", t):
        return None
    if "week" in t:
        return "weekly"
    if "spend" in t or "month" in t:
        return "spending"
    if "session" in t or "5-hour" in t or "five-hour" in t or "hour" in t:
        return "session"
    if "opus" in t or "fable" in t or "sonnet" in t:
        return "model"
    return "usage"


def usage_fields(u):
    """input, 5-minute writes, 1-hour writes, cache reads, output, thinking, web searches"""
    def split(x):
        cc = x.get("cache_creation")
        return (num(cc.get("ephemeral_5m_input_tokens")), num(cc.get("ephemeral_1h_input_tokens"))) if isinstance(cc, dict) else (0, 0)

    w5, w1 = split(u)
    total = max(num(u.get("cache_creation_input_tokens")), w5 + w1)
    turns = u.get("iterations") if isinstance(u.get("iterations"), list) else []
    # with an advisor the total covers every step, but the split only the first one
    w1 = min(total, max(w1, sum(split(i)[1] for i in turns if isinstance(i, dict) and i.get("type") == "message")))
    od, st = u.get("output_tokens_details"), u.get("server_tool_use")
    return [num(u.get("input_tokens")), total - w1, w1, num(u.get("cache_read_input_tokens")), num(u.get("output_tokens")),
            num(od.get("thinking_tokens")) if isinstance(od, dict) else 0,
            num(st.get("web_search_requests")) if isinstance(st, dict) else 0]


def fuller(a, b):
    """The larger of two copies of one message's usage. A write that only one copy labels must not count twice."""
    f = [max(x, y) for x, y in zip(a, b)]
    f[1] = max(a[1] + a[2], b[1] + b[2]) - f[2]
    return f


def text_len(c):
    if isinstance(c, str):
        return len(c)
    n = 0
    for b in c or []:
        if isinstance(b, dict):
            n += len(b.get("text") or "") if b.get("type") == "text" else 5000 if b.get("type") in ("image", "document") else 0
    return n


def result_text(c):
    return c if isinstance(c, str) else "\n".join(b.get("text") or "" for b in c or [] if isinstance(b, dict))


class Ctx:
    """One conversation context: the main thread, or one agent."""

    def __init__(self):
        self.order, self.calls, self.epoch, self.ends = [], 0, 0, []
        self.seen, self.ever, self.asked, self.turn, self.prompt = {}, set(), 0, None, None
        self.beside = False  # a background command or an agent was started, so files can change at any time

    def compact(self):
        self.order.append(None)
        self.ends.append(self.calls)
        self.epoch += 1
        self.seen.clear()
        self.ever.clear()

    def looked(self, path, sig):
        """0: new, 1: the same look-up again and nothing can have changed, 2: again, but something ran in between."""
        rep = 1 if sig in self.seen and not self.beside else 2 if sig in self.ever else 0
        self.seen[sig] = path
        self.ever.add(sig)
        return rep


def parse_claude(name, lines, path):
    """Counts, times and names from one transcript. Nothing it returns contains prompt, reply or output text."""
    parts = [text(x) for x in name.replace("\\", "/")[:-6].split("/")]
    stem = parts[-1]
    nested = "subagents" in parts[:-1] and parts.index("subagents") > 0
    agent_file = stem.startswith("agent-")
    kind = 2 if nested and "workflows" in parts else 1 if agent_file or nested else 0
    sid = parts[parts.index("subagents") - 1] if nested else None if agent_file else stem
    P = {"sid": sid, "kind": kind, "agent": stem[6:] if agent_file else stem if kind else "", "atype": "", "title": "", "entry": "",
         "bad": 0, "lines": 0, "cut": ""}
    if agent_file and path.endswith(".jsonl"):
        try:
            with open(path[:-6] + ".meta.json", encoding="utf-8") as f:
                P["atype"] = text(json.load(f).get("agentType"), 40)
        except (OSError, ValueError, AttributeError):
            pass
    cwds, branches, msgs, tools, turns, prs, limits, ctxs = {}, {}, {}, {}, [], [], [], {}

    def idx(table, v):
        return table.setdefault(text(v, 4096), len(table))

    def ctx(d):
        key = P["agent"] if kind else (text(d.get("agentId")) or "side") if d.get("isSidechain") else ""
        if key not in ctxs:
            ctxs[key] = Ctx()
        return key, ctxs[key]

    def every_line():
        it = iter(lines)
        while True:
            try:
                yield next(it)
            except StopIteration:
                return
            except (OSError, EOFError, lzma.LZMAError, zipfile.BadZipFile) as e:  # damaged archive: keep what was read
                P["cut"] = failure(e)
                return

    for raw in every_line():
        P["lines"] += 1
        if not (b'"assistant"' in raw or b'"tool_result"' in raw or b'"user"' in raw or b"pr-link" in raw
                or b'-title"' in raw or b"compact_boundary" in raw):
            continue
        try:
            d = json.loads(raw)
        except ValueError:
            P["bad"] += 1
            continue
        if not isinstance(d, dict):
            continue
        t = d.get("type")
        if t == "assistant":
            m = d.get("message")
            if not isinstance(m, dict):
                continue
            ms, model = iso_ms(d.get("timestamp")), text(m.get("model"))
            if d.get("isApiErrorMessage") or model == "<synthetic>":
                k = limit_kind(m)
                if k and ms:
                    limits.append((k, ms))
                continue
            u, mid, copy = m.get("usage"), text(m.get("id")) or text(d.get("uuid")), bool(d.get("forkedFrom"))
            if not isinstance(u, dict) or not mid or not ms:
                continue
            P["sid"] = P["sid"] or text(d.get("sessionId"))
            P["entry"] = P["entry"] or text(d.get("entrypoint"), 30)
            key, c = ctx(d)
            f = usage_fields(u)
            flags = (FAST if u.get("speed") == "fast" else 0) | (US if u.get("inference_geo") == "us" else 0) | (COPY if copy else 0)
            r = msgs.get(mid)
            if r is None:
                r = msgs[mid] = {"id": mid, "ms": ms, "ms2": ms, "ask": max(c.asked, 0) or ms, "ctx": key, "cwd": idx(cwds, d.get("cwd")),
                                 "br": idx(branches, d.get("gitBranch")), "model": norm_model(model), "effort": text(d.get("effort"), 10),
                                 "f": f, "flags": flags, "miss": 0, "why": 0, "gap": 0, "adv": {}}
                c.order.append(r)
                c.calls += 1
                if key == "" and c.prompt is not None:
                    c.turn = {"id": mid, "ms": ms, "model": r["model"], "effort": r["effort"], "msgs": [], "tools": 0, "edits": 0,
                              "agents": 0, "chars": c.prompt, "stop": 0, "cwd": r["cwd"]}
                    turns.append(c.turn)
                    c.prompt = None
                if key == "" and c.turn:
                    c.turn["msgs"].append(r)
            else:
                r["f"] = fuller(r["f"], f)
                r["ms"], r["ms2"], r["flags"] = min(r["ms"], ms), max(r["ms2"], ms), r["flags"] | flags
            for i, it in enumerate(u["iterations"] if isinstance(u.get("iterations"), list) else []):  # advisor calls are not part of the message's own usage
                if isinstance(it, dict) and it.get("type") == "advisor_message":
                    aid, af = "%s#advisor%d" % (mid, i), usage_fields(it)
                    r["adv"][aid] = (norm_model(text(it.get("model"))), fuller(r["adv"][aid][1], af) if aid in r["adv"] else af)
            for b in m.get("content") or []:
                if not isinstance(b, dict) or b.get("type") != "tool_use" or not b.get("id") or b["id"] in tools:
                    continue
                tools[b["id"]] = tool = tool_row(b, c)
                tool.update(ms=ms, ctx=key, cwd=r["cwd"], model=r["model"], at=c.calls, ep=c.epoch)
                tool["flags"] |= COPIED if copy else 0
                if key == "" and c.turn:
                    c.turn["tools"] += 1
                    c.turn["edits"] += 1 if tool["flags"] & EDIT else 0
                    c.turn["agents"] += 1 if tool["flags"] & AGENT else 0
        elif t == "user":
            m = d.get("message")
            if not isinstance(m, dict):
                continue
            key, c = ctx(d)
            c.asked = max(c.asked, iso_ms(d.get("timestamp")))
            body = m.get("content")
            results = [b for b in body if isinstance(b, dict) and b.get("type") == "tool_result"] if isinstance(body, list) else []
            for b in results:
                tool = tools.get(b.get("tool_use_id"))
                if tool:
                    tool["chars"] = max(tool["chars"], text_len(b.get("content")))
                    tool["err"] = 1 if b.get("is_error") else tool["err"]
                    if not b.get("is_error"):  # a failed `gh pr merge` merged nothing
                        prs += [(repo, k, how, b["tool_use_id"], tool["ms"]) for repo, k, how in tool.pop("merge", [])]
                        if tool["flags"] & PRNEW:
                            prs += [(o + "/" + n, int(k), "opened", b["tool_use_id"], tool["ms"]) for o, n, k in PR_URL.findall(result_text(b.get("content"))[:20000])]
            said = result_text(body)
            if "[Request interrupted by user" in said[:200]:
                if c.turn:
                    c.turn["stop"] = 1
            elif not results and not d.get("isMeta") and not d.get("isCompactSummary") and said.strip():
                origin = d.get("origin")
                if not (isinstance(origin, dict) and origin.get("kind", "human") != "human") and not re.match(
                        r"\s*<(?:task-notification|local-command|system-reminder|bash-|teammate-message)|\s*Caveat:", said):
                    c.prompt = len(said)
                    c.seen.clear()  # the person may have changed files before asking again
        elif t == "pr-link" and not d.get("forkedFrom"):
            prs += [(o + "/" + n, int(k), "linked", "", iso_ms(d.get("timestamp"))) for o, n, k in PR_URL.findall(raw.decode("utf-8", "replace"))]
        elif t in ("custom-title", "ai-title"):
            title = d.get("customTitle") or d.get("aiTitle") or d.get("title")
            if title and (t == "custom-title" or not P["title"]):
                P["title"] = short_title(title)
        elif t == "system" and d.get("subtype") == "compact_boundary":
            ctx(d)[1].compact()

    for c in ctxs.values():
        c.ends.append(c.calls)
        cache_cost(c.order)
    out_msgs = []
    for r in msgs.values():
        base = (r["ms"], r["ms2"], r["ctx"], r["cwd"], r["br"])
        out_msgs.append((r["id"],) + base + (r["model"], r["effort"], tuple(r["f"]), r["flags"], r["miss"], r["why"], r["gap"]))
        for aid, (amodel, af) in r["adv"].items():
            out_msgs.append((aid,) + base + (amodel, r["effort"], tuple(af), r["flags"] & COPY, 0, 0, 0))
    for tid, x in tools.items():
        x["id"], x["after"] = tid, max(0, ctxs[x["ctx"]].ends[x["ep"]] - x["at"])
    P.update(cwds=[k for k, _ in sorted(cwds.items(), key=lambda kv: kv[1])], branches=[k for k, _ in sorted(branches.items(), key=lambda kv: kv[1])],
             msgs=out_msgs, tools=list(tools.values()), limits=limits, prs=prs, ctxs=list(ctxs),
             turns=[(x["id"], x["ms"], x["model"], x["effort"], len(x["msgs"]), x["tools"], x["edits"], x["agents"], x["chars"], x["stop"], x["cwd"],
                     sum(r["f"][4] for r in x["msgs"]), sum(r["f"][5] for r in x["msgs"])) for x in turns])
    return P


def tool_row(b, c):
    """What a tool call did, as numbers and flags. File names are kept; commands and contents are not."""
    name, i = b.get("name"), b.get("input") if isinstance(b.get("input"), dict) else {}
    name = name if isinstance(name, str) and SAFE_NAME.fullmatch(name) else "other"
    x = {"name": name, "file": "", "fkey": 0, "flags": 0, "add": 0, "cut": 0, "chars": 0, "err": 0, "rep": 0, "merge": []}
    path = i.get("file_path") or i.get("notebook_path")
    path = path if isinstance(path, str) else ""
    if path:
        x["fkey"], x["file"] = h64(path), text(re.split(r"[\\/]", path)[-1], 80)
    if name in ("Read", "NotebookRead"):
        x["flags"] = READ
        x["rep"] = c.looked(path, "%s|%s|%s|%s" % (path, i.get("offset"), i.get("limit"), i.get("pages")))
    elif name in ("Edit", "MultiEdit", "Write", "NotebookEdit"):
        x["flags"] = EDIT | (WRITE if name == "Write" else 0)
        edits = i.get("edits") if isinstance(i.get("edits"), list) else [i]
        for e in edits:
            if isinstance(e, dict):
                x["add"] += str(e.get("new_string") or e.get("content") or e.get("new_source") or "").count("\n") + 1
                x["cut"] += str(e["old_string"]).count("\n") + 1 if e.get("old_string") else 0
        c.seen = {sig: p for sig, p in c.seen.items() if p and p != path}  # this file changed, and any search may now differ
    elif name in ("Agent", "Task", "Workflow"):
        x["flags"] = AGENT
        c.seen.clear()
        c.beside = True
    elif name in ("Bash", "PowerShell"):
        cmd = i.get("command") if isinstance(i.get("command"), str) else ""
        bare = bare_command(without_heredocs(cmd) if name == "Bash" else cmd[:20000], name)
        for bit, rx in BASH:
            if rx.search(bare):
                x["flags"] |= bit
        program, looks, writes = shell_facts(bare, name, cmd)
        x["name"] = name + ": " + program
        x["flags"] |= SHELL if writes else 0
        if x["flags"] & PRMERGE:
            for seg in re.findall(r"\bgh\s+pr\s+merge\b([^|;&\n]*)", bare):
                repo, how = re.search(r"(?:-R|--repo)[\s=]+([\w.-]+/[\w.-]+)", seg), "linked" if "--auto" in seg else "merged by command"
                x["merge"] += [(o + "/" + n, int(k), how) for o, n, k in PR_URL.findall(seg)] or [
                    (repo.group(1) if repo else "", int(k), how) for k in re.findall(r"(?<!\S)#?(\d{1,9})(?!\S)", seg)[:1]]
        if looks:
            x["flags"] |= READ
            x["rep"] = c.looked("", hashlib.blake2b(cmd.encode("utf-8", "replace"), digest_size=8).digest())
        else:
            c.seen.clear()
            c.beside = c.beside or bool(i.get("run_in_background"))
    elif name.startswith("mcp__"):
        c.seen.clear()  # a connector may change files too
        if name.endswith("create_pull_request"):
            x["flags"] = PRNEW
        elif name.endswith("merge_pull_request"):
            x["flags"] = PRMERGE
            repo, n = "%s/%s" % (i.get("owner"), i.get("repo")), num(i.get("pullNumber") or i.get("pull_number"))
            if n and re.fullmatch(r"[\w.-]{1,100}/[\w.-]{1,100}", repo):
                x["merge"] = [(repo, n, "merged by command")]
    return x


def cache_cost(order):
    """Mark how many already-sent tokens each call had to write to the cache again, and why."""
    prev, compacted, ttl = None, False, 300
    for r in order:
        if r is None:
            compacted = True
            continue
        tin, w5, w1, cr = r["f"][:4]
        size = tin + w5 + w1 + cr
        if not size:
            continue
        if prev is None:
            r["flags"] |= FIRST
        else:
            p = sum(prev["f"][:4])
            idle = max(0.0, (max(r["ask"], prev["ms2"]) - prev["ask"]) / 1000.0)  # the cache's clock restarts with each request
            r["gap"] = int(idle)
            lost = min(p, size) - cr
            if lost > max(2000, 0.05 * p):
                r["miss"] = lost
                r["why"] = 3 if compacted or size < 0.6 * p else 4 if r["model"] != prev["model"] else 1 if idle >= 0.97 * ttl else 2
        ttl = 3600 if w1 else 300 if w5 else ttl
        prev, compacted = r, False


ROLLOUT = re.compile(r"^rollout-[\dT-]{19}-([0-9a-fA-F-]{36})_([0-9a-fA-F-]{36})\.jsonl$")


def parse_codex(name, lines):
    """Usage events from one Codex rollout, following the rules in ccusage's source."""
    meta, seen_meta = {"sid": "", "parent": "", "forked": 0}, False
    events, model, effort, cwd, tier = [], "", "", "", 0
    prev, limits, pending, last_id, done = None, {}, {}, None, set()

    def raw_usage(u):
        if not isinstance(u, dict):
            return None
        cached = num(u.get("cached_input_tokens"))
        return (num(u.get("input_tokens")), min(cached, num(u.get("input_tokens"))), num(u.get("cache_creation_tokens") or u.get("cache_write_input_tokens")),
                num(u.get("output_tokens")), num(u.get("reasoning_output_tokens")))

    bad = n = 0
    for raw in lines:
        n += 1
        if not (b"token_count" in raw or b"turn_context" in raw or b"session_meta" in raw or b"token_usage_record" in raw or b"compact" in raw
                or b"thread_settings_applied" in raw):
            continue
        try:
            d = json.loads(raw)
        except ValueError:
            bad += 1
            continue
        t, p = (d.get("type"), d.get("payload")) if isinstance(d, dict) else (None, None)
        if not isinstance(p, dict):
            continue
        if t == "session_meta" and not seen_meta:  # later ones can be copied from the parent
            seen_meta, src = True, p.get("source")
            spawn = ((src.get("subagent") or {}) if isinstance(src, dict) else {})
            spawn = (spawn.get("thread_spawn") or {}) if isinstance(spawn, dict) else {}
            own, parent = text(p.get("id")), text(p.get("forked_from_id")) or (text(spawn.get("parent_thread_id")) if isinstance(spawn, dict) else "")
            second = ROLLOUT.match(re.split(r"[\\/]", name)[-1])  # a further file of the same thread holds new usage, not a copy
            if second and second.group(1) == own != second.group(2):
                own, parent = second.group(2), ""
            meta = {"sid": own, "parent": "" if isinstance(p.get("history_base"), dict) else parent, "forked": iso_ms(d.get("timestamp"))}
            cwd = text(p.get("cwd"), 4096)
        elif t == "turn_context":
            model, effort, cwd = text(p.get("model")) or model, text(p.get("effort"), 10) or effort, text(p.get("cwd"), 4096) or cwd
        elif t == "token_usage_record" and text(p.get("response_id")):
            use = raw_usage(p.get("usage"))
            if use and any(use) and p["response_id"] not in done:
                last_id = p["response_id"]
                pending[last_id] = (iso_ms(d.get("timestamp")), cwd, norm_model(text(p.get("model")) or model), effort, use, raw_usage(p.get("thread_token_usage")))
        elif t == "compacted" and text(p.get("compaction_response_id")) in pending:
            rid = p["compaction_response_id"]
            done.add(rid)
            if pending[rid][0]:
                events.append(pending[rid][:5] + (rid, tier))
            del pending[rid]
        elif t == "event_msg" and p.get("type") == "thread_settings_applied":
            chosen = p["thread_settings"].get("service_tier") if isinstance(p.get("thread_settings"), dict) else None
            tier = CODEX_TIERS.get(chosen, 0) if isinstance(chosen, str) else tier
        elif t == "event_msg" and p.get("type") == "token_count":
            info, ms = p.get("info"), iso_ms(d.get("timestamp"))
            rl = p.get("rate_limits")
            if isinstance(rl, dict) and ms:
                for w in ("primary", "secondary"):
                    win = rl.get(w)
                    if isinstance(win, dict) and isinstance(win.get("used_percent"), (int, float)):
                        k = (day_of(ms), num(win.get("window_minutes")))
                        limits[k] = max(limits.get(k, (0, ""))[0], float(win["used_percent"])), text(rl.get("plan_type"), 20)
            if not isinstance(info, dict):
                continue
            total, last = raw_usage(info.get("total_token_usage")), raw_usage(info.get("last_token_usage"))
            moved = total is None or total != prev
            use = last if last and moved else tuple(max(0, a - b) for a, b in zip(total, prev or (0,) * 5)) if total else None
            if total:
                prev = total
            if not use or not any(use) or not ms:
                continue
            if moved and last_id in pending and (pending[last_id][4] == use or (total and pending[last_id][5] == total)):
                pending.pop(last_id)
                done.add(last_id)
            events.append((ms, cwd, norm_model(text(p.get("model")) or text(info.get("model")) or model), effort, use, "", tier))
    meta["sid"] = meta["sid"] or text(name)
    return {"codex": True, "meta": meta, "events": events, "limits": limits, "bad": bad, "lines": n, "cut": ""}


def end_with_parent(parent):
    """A killed run must not leave its reading processes behind (Linux only; elsewhere nothing happens)."""
    try:
        import ctypes
        ctypes.CDLL(None).prctl(1, signal.SIGKILL)
    except (ImportError, AttributeError, OSError, TypeError):
        return
    if os.getppid() != parent:  # it ended before the lines above
        os._exit(1)


def failure(e):
    """A short name for an error. OSError: something outside the file went wrong (a drive that dropped out), so it is read again next time."""
    return ("OSError: " if isinstance(e, OSError) and not isinstance(e, gzip.BadGzipFile) else "") + type(e).__name__


def read_job(job):
    tool, label, root, rel, size, mtime = job
    out = {"job": job, "parts": [], "error": ""}
    path = os.path.join(root, rel)
    try:
        for name, lines in members(path, rel):
            out["parts"].append(parse_claude(name, lines, path) if tool == "claude" else parse_codex(name, lines))
    except Exception as e:  # one damaged file must not stop the audit; doctor lists it
        out["error"] = "needs zstd" if str(e) == "needs zstd" else failure(e)
    return out


# --------------------------------------------------------------------------------------------- the permanent ledger
SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS file(key INTEGER PRIMARY KEY, tool TEXT, label TEXT, rel TEXT, size INT, mtime INT, parser INT, lines INT, bad INT, error TEXT);
CREATE TABLE IF NOT EXISTS name(id INTEGER PRIMARY KEY, s TEXT UNIQUE);
CREATE TABLE IF NOT EXISTS place(id INTEGER PRIMARY KEY, cwd TEXT UNIQUE, project TEXT, repo TEXT, root TEXT);
CREATE TABLE IF NOT EXISTS session(key INTEGER PRIMARY KEY, sid TEXT, title TEXT, place INT, entry TEXT, label TEXT);
CREATE TABLE IF NOT EXISTS thread(key INTEGER PRIMARY KEY, session INT, kind INT, atype TEXT);
CREATE TABLE IF NOT EXISTS msg(key INTEGER PRIMARY KEY, ms INT, ms2 INT, day INT, thread INT, place INT, branch INT, model INT, effort INT,
  tin INT, cw5 INT, cw1 INT, cr INT, tout INT, think INT, web INT, flags INT, miss INT, why INT, gap INT);
CREATE TABLE IF NOT EXISTS tool(key INTEGER PRIMARY KEY, ms INT, day INT, thread INT, place INT, model INT, name INT, file INT, fkey INT, flags INT,
  added INT, cut INT, chars INT, err INT, rep INT, after INT);
CREATE TABLE IF NOT EXISTS turn(key INTEGER PRIMARY KEY, ms INT, day INT, thread INT, place INT, model INT, effort INT, calls INT, tools INT, edits INT,
  agents INT, chars INT, stop INT, tout INT, think INT);
CREATE TABLE IF NOT EXISTS pr(session INT, tool INT, repo TEXT, num INT, how TEXT, PRIMARY KEY(session, tool, repo, num, how));
CREATE TABLE IF NOT EXISTS hit(key INTEGER PRIMARY KEY, ms INT, day INT, kind TEXT, session INT);
CREATE TABLE IF NOT EXISTS codex(key INTEGER PRIMARY KEY, sid INT, seq INT, ms INT, day INT, place INT, model INT, effort INT, tin INT, cached INT,
  cwrite INT, tout INT, reason INT, copy INT, tier INT);
CREATE TABLE IF NOT EXISTS codex_fork(sid INTEGER PRIMARY KEY, parent INT, forked INT);
CREATE TABLE IF NOT EXISTS codex_limit(day INT, minutes INT, used REAL, plan TEXT, PRIMARY KEY(day, minutes));
CREATE TABLE IF NOT EXISTS shipped(repo TEXT, kind TEXT, id TEXT, ms INT, day INT, branch TEXT, title TEXT, PRIMARY KEY(repo, kind, id));
CREATE TABLE IF NOT EXISTS asked(repo TEXT PRIMARY KEY, ms INT, ok INT);
CREATE TABLE IF NOT EXISTS tip(week TEXT PRIMARY KEY, rule TEXT, title TEXT, saving REAL);
CREATE TABLE IF NOT EXISTS done(week TEXT PRIMARY KEY, at TEXT);
CREATE TABLE IF NOT EXISTS older(day TEXT, tool TEXT, row TEXT);
CREATE TABLE IF NOT EXISTS run(id INTEGER PRIMARY KEY, started TEXT, ended TEXT, how TEXT, command TEXT, ok INT, note TEXT);
CREATE INDEX IF NOT EXISTS msg_day ON msg(day); CREATE INDEX IF NOT EXISTS msg_thread ON msg(thread, ms);
CREATE INDEX IF NOT EXISTS tool_day ON tool(day); CREATE INDEX IF NOT EXISTS tool_thread ON tool(thread);
CREATE INDEX IF NOT EXISTS turn_day ON turn(day); CREATE INDEX IF NOT EXISTS codex_day ON codex(day); CREATE INDEX IF NOT EXISTS codex_sid ON codex(sid);
CREATE INDEX IF NOT EXISTS thread_session ON thread(session);
"""


class Ledger:
    def __init__(self):
        home = home_dir()
        home.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(home, 0o700)
        except OSError:
            pass
        self.path = home / "ledger.sqlite"
        self.con = sqlite3.connect(str(self.path), timeout=60)
        self.con.executescript("PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL;" + SCHEMA)
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass
        self.load()

    def load(self):
        self.names = {s: i for i, s in self.con.execute("SELECT id, s FROM name")}
        self.places = {c: i for i, c in self.con.execute("SELECT id, cwd FROM place")}
        self.git = {i: bool(r) for i, r in self.con.execute("SELECT id, root FROM place")}

    def get(self, k, default=""):
        return self.one("SELECT v FROM meta WHERE k=?", (k,)) or default

    def put(self, k, v):
        self.con.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (k, v))

    def q(self, sql, args=()):
        return self.con.execute(sql, args).fetchall()

    def one(self, sql, args=()):
        r = self.con.execute(sql, args).fetchone()
        return r[0] if r else None

    def name(self, s):
        s = s or ""
        if s not in self.names:
            self.names[s] = self.con.execute("INSERT INTO name(s) VALUES(?)", (s,)).lastrowid
        return self.names[s]

    def place(self, cwd):
        cwd = cwd or ""
        if cwd not in self.places:
            project, repo, root = [text(x, 4096) for x in find_project(cwd)]
            self.places[cwd] = i = self.con.execute("INSERT INTO place(cwd, project, repo, root) VALUES(?,?,?,?)", (cwd, project, repo, root)).lastrowid
            self.git[i] = bool(root)
        return self.places[cwd]

    def refresh_places(self):
        """A folder that was not a repository earlier may be one now."""
        for i, cwd in self.q("SELECT id, cwd FROM place WHERE root='' AND cwd<>''"):
            project, repo, root = [text(x, 4096) for x in find_project(cwd)]
            if root:
                self.con.execute("UPDATE place SET project=?, repo=?, root=? WHERE id=?", (project, repo, root, i))
                self.git[i] = True


# --- which project a folder belongs to
def local_path(p):
    """A Windows or \\\\wsl.localhost path as this machine sees it."""
    m = re.match(r"^\\\\(?:wsl\.localhost|wsl\$)\\[^\\]+(\\.*)?$", p, re.I)
    if m:
        return (m.group(1) or "/").replace("\\", "/")
    m = re.match(r"^([A-Za-z]):[\\/]*(.*)$", p)
    if m and os.name != "nt":
        return "/mnt/%s/%s" % (m.group(1).lower(), m.group(2).replace("\\", "/"))
    return p


def git_root(p):
    """(main working folder, git folder) for a path, following worktrees back to their main clone."""
    home, p = str(Path.home()), os.path.abspath(p)
    for _ in range(25):
        g = os.path.join(p, ".git")
        try:
            if os.path.isdir(g):
                return (None, None) if p == home else (p, g)
            if os.path.isfile(g):
                with open(g, encoding="utf-8", errors="replace") as f:
                    target = f.read(4096).partition("gitdir:")[2].strip()
                target = os.path.normpath(os.path.join(p, local_path(target)))
                if "/worktrees/" in target:
                    main = target.split("/worktrees/")[0]
                    return (os.path.dirname(main) if main.endswith(".git") else p), main
                return p, target
        except OSError:
            pass
        up = os.path.dirname(p)
        if up == p or p == home:
            break
        p = up
    return None, None


def find_project(cwd):
    """(project name, owner/repo or '', git root or '')"""
    if not cwd:
        return "unknown folder", "", ""
    p = local_path(cwd).rstrip("/") or "/"
    for trial in (p, re.sub(r"/(?:\.claude/|\.)?worktrees/.*$", "", p)):
        while not os.path.isdir(trial) and trial != os.path.dirname(trial):
            trial = os.path.dirname(trial)
        if os.path.isdir(trial):
            root, g = git_root(trial)
            if root:
                repo = ""
                try:
                    with open(os.path.join(g, "config"), encoding="utf-8", errors="replace") as f:
                        m = re.search(r'\[remote "origin"\][^\[]*?url\s*=\s*(\S+)', f.read())
                    m = re.search(r"github\.com[:/]+([\w.-]+)/([\w.-]+?)(?:\.git)?/?$", m.group(1)) if m else None
                    repo = "%s/%s" % m.groups() if m else ""
                except OSError:
                    pass
                return (repo.split("/")[1] if repo else os.path.basename(root)), repo, root
    p = re.sub(r"/(?:\.claude/|\.)?worktrees/.*$", "", p)
    if p == str(Path.home()) or re.match(r"^/mnt/c/Users/[^/]+$", p):
        return "home folder", "", ""
    if re.match(r"^/(?:tmp|var/tmp|private/tmp)(?:/|$)", p) or "/AppData/Local/Temp" in p:
        return "temporary folders", "", ""
    return os.path.basename(p) or "/", "", ""


# --- storing what a file held
def store(L, res):
    """Add one file. If something in it cannot be stored, that file is listed as an error and the rest goes on."""
    con, (tool, label, root, rel, size, mtime) = L.con, res["job"]
    lines, bad, error = sum(P["lines"] for P in res["parts"]), sum(P["bad"] for P in res["parts"]), res["error"]
    if not con.in_transaction:
        con.execute("BEGIN")
    con.execute("SAVEPOINT one_file")
    try:
        for P in res["parts"]:
            error = error or P["cut"]
            if P.get("codex"):
                store_codex(L, P)
            elif P["msgs"] or P["limits"]:
                store_claude(L, P, label)
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError, sqlite3.InterfaceError, sqlite3.ProgrammingError) as e:
        con.execute("ROLLBACK TO one_file")
        L.load()
        error = "not stored: " + type(e).__name__
    con.execute("RELEASE one_file")
    con.execute("INSERT OR REPLACE INTO file VALUES(?,?,?,?,?,?,?,?,?,?)", (h64(root + "\0" + rel), tool, label, text(rel, 4096), size, mtime, PARSER, lines, bad, error))


def store_claude(L, P, label):
    con, sid = L.con, P["sid"] or "unknown"
    skey = h64(sid)
    launch = L.place(P["cwds"][0] if P["cwds"] else "")
    cwd_ids = [L.place(c) for c in P["cwds"]]
    # a message counts for the repository it ran in; outside any repository, for the one the session started in
    place = [i if L.git.get(i) else launch for i in cwd_ids] or [launch]
    br = [L.name(b) for b in P["branches"]] or [L.name("")]
    threads = {k: h64(sid + "|" + k) for k in P["ctxs"]}
    for k, tkey in threads.items():
        con.execute("INSERT INTO thread VALUES(?,?,?,?) ON CONFLICT(key) DO UPDATE SET atype=CASE WHEN atype='' THEN excluded.atype ELSE atype END",
                    (tkey, skey, P["kind"] or (1 if k else 0), P["atype"] if P["kind"] else ""))
    con.execute("""INSERT INTO session VALUES(?,?,?,?,?,?) ON CONFLICT(key) DO UPDATE SET
        title=CASE WHEN excluded.title<>'' THEN excluded.title ELSE title END, place=CASE WHEN ? THEN excluded.place ELSE place END,
        entry=CASE WHEN entry='' THEN excluded.entry ELSE entry END""", (skey, sid, P["title"], launch, P["entry"], label, P["kind"] == 0))
    con.executemany("""INSERT INTO msg VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(key) DO UPDATE SET
        ms=min(ms, excluded.ms), ms2=max(ms2, excluded.ms2), tin=max(tin, excluded.tin),
        cw5=max(cw5+cw1, excluded.cw5+excluded.cw1)-max(cw1, excluded.cw1), cw1=max(cw1, excluded.cw1),
        cr=max(cr, excluded.cr), tout=max(tout, excluded.tout), think=max(think, excluded.think), web=max(web, excluded.web),
        why=CASE WHEN excluded.miss>miss THEN excluded.why ELSE why END, miss=max(miss, excluded.miss),
        thread=CASE WHEN flags & 8 AND NOT excluded.flags & 8 THEN excluded.thread ELSE thread END,
        place=CASE WHEN flags & 8 AND NOT excluded.flags & 8 THEN excluded.place ELSE place END,
        flags=CASE WHEN flags & 8 AND NOT excluded.flags & 8 THEN excluded.flags ELSE flags END""",
                    [(h64(i), ms, ms2, day_of(ms), threads[k], place[cw], br[b], L.name(model), L.name(effort)) + f + (flags, miss, why, gap)
                     for i, ms, ms2, k, cw, b, model, effort, f, flags, miss, why, gap in P["msgs"]])
    con.executemany("""INSERT INTO tool VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(key) DO UPDATE SET
        chars=max(chars, excluded.chars), err=max(err, excluded.err), after=max(after, excluded.after),
        thread=CASE WHEN flags & %(c)d AND NOT excluded.flags & %(c)d THEN excluded.thread ELSE thread END,
        flags=CASE WHEN flags & %(c)d AND NOT excluded.flags & %(c)d THEN excluded.flags ELSE flags END""" % {"c": COPIED},
                    [(h64(x["id"]), x["ms"], day_of(x["ms"]), threads[x["ctx"]], place[x["cwd"]], L.name(x["model"]), L.name(x["name"]), L.name(x["file"]),
                      x["fkey"], x["flags"], x["add"], x["cut"], x["chars"], x["err"], x["rep"], x["after"]) for x in P["tools"]])
    con.executemany("""INSERT INTO turn VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(key) DO UPDATE SET calls=max(calls, excluded.calls),
        tools=max(tools, excluded.tools), edits=max(edits, excluded.edits), agents=max(agents, excluded.agents), stop=max(stop, excluded.stop),
        tout=max(tout, excluded.tout), think=max(think, excluded.think)""",
                    [(h64(i), ms, day_of(ms), threads[""], place[cw], L.name(model), L.name(effort), calls, tools, edits, agents, chars, stop, tout, think)
                     for i, ms, model, effort, calls, tools, edits, agents, chars, stop, cw, tout, think in P["turns"]])
    if P["prs"]:  # a fork repeats its parent's lines: with a tool call the owner of that call gets the credit, without one the time decides
        first = L.one("SELECT min(ms) FROM msg WHERE thread IN (%s) AND NOT flags & %d" % (",".join("?" * len(threads)), COPY), tuple(threads.values())) or 0
        forked = any(m[9] & COPY for m in P["msgs"])
        con.executemany("INSERT OR IGNORE INTO pr VALUES(?,?,?,?,?)", [
            (skey, h64(tid) if tid else 0, repo, n, how) for repo, n, how, tid, ms in P["prs"] if tid or (first and ms >= first if ms else not forked)])
    con.executemany("INSERT OR IGNORE INTO hit VALUES(?,?,?,?,?)",
                    [(h64("%s|%s|%d" % (sid, k, ms // 3600000)), ms, day_of(ms), k, skey) for k, ms in P["limits"]])


def copied(parent, child):
    """How many leading events of a forked session repeat its parent's (same rule as ccusage: a prefix, or the parent's tail)."""
    n = 0
    while n < min(len(parent), len(child)) and parent[n] == child[n]:
        n += 1
    for k in range(min(len(parent), len(child)), n, -1):
        if parent[-k:] == child[:k]:
            return k
    return n


def store_codex(L, P):
    sid, rows = h64("codex|" + P["meta"]["sid"]), []
    for seq, (ms, cwd, model, effort, (tin, cached, cw, tout, reason), rid, tier) in enumerate(P["events"]):
        cw = min(cw, tin - cached)  # copy 2: a compaction request. It has its own id, so a fork cannot repeat it
        rows.append((h64("codex|response|" + rid if rid else "codex|%d|%d" % (sid, seq)), sid, seq, ms, day_of(ms), L.place(cwd), L.name(model), L.name(effort),
                     tin - cached - cw, cached, cw, tout, reason, 2 if rid else 0, tier))
    slots = "(" + ",".join("?" * 15) + ")"
    L.con.executemany("INSERT OR REPLACE INTO codex VALUES" + slots, [r for r in rows if r[13] == 0])
    L.con.executemany("INSERT OR IGNORE INTO codex VALUES" + slots, [r for r in rows if r[13] == 2])
    if P["meta"]["parent"]:
        L.con.execute("INSERT OR REPLACE INTO codex_fork VALUES(?,?,?)", (sid, h64("codex|" + P["meta"]["parent"]), P["meta"]["forked"]))
    L.con.executemany("""INSERT INTO codex_limit VALUES(?,?,?,?) ON CONFLICT(day, minutes) DO UPDATE SET used=max(used, excluded.used), plan=excluded.plan""",
                      [(d, w, u, plan) for (d, w), (u, plan) in P["limits"].items()])


def mark_codex_copies(L):
    """A forked or spawned Codex session starts with its parent's events. This runs after every file is stored, so the order of files does not matter."""
    use = "tin+cached+cwrite, cached, cwrite, tout, reason"
    for sid, parent, forked in L.q("SELECT sid, parent, forked FROM codex_fork"):
        theirs = L.q("SELECT %s FROM codex WHERE sid=? AND copy<2 AND ms<=? ORDER BY seq" % use, (parent, forked or 1 << 60))
        mine = L.q("SELECT %s, key, copy FROM codex WHERE sid=? AND copy<2 ORDER BY seq" % use, (sid,))
        n = copied(theirs, [r[:5] for r in mine[:len(theirs)]])
        L.con.executemany("UPDATE codex SET copy=? WHERE key=?", [(int(i < n), r[5]) for i, r in enumerate(mine) if r[6] != int(i < n)])


def all_sources(L):
    """The folders to read. The scheduled run does not see variables from your shell, so the two that matter are remembered."""
    env = {}
    for k in ("CLAUDE_CONFIG_DIR", "CODEX_HOME"):
        env[k] = os.environ.get(k) or L.get(k)
        L.put(k, env[k])
    out = sources(env)
    known = set(json.loads(L.get("roots", "[]"))) | {r for _, _, r in out}
    L.put("roots", json.dumps(sorted(known)))
    L.put("gone", json.dumps(sorted(r for r in known if not os.path.isdir(r))))
    return out


def snapshot(L, quiet=False):
    """Read every new or changed file once and add it to the ledger."""
    t0, before = time.time(), L.one("SELECT count(*) FROM msg") or 0
    known = {r[0]: r[1:] for r in L.q("SELECT key, size, mtime, parser FROM file WHERE error<>'needs zstd' AND error NOT LIKE 'OSError%'")}
    jobs, unread, found, seen = [], Counter(), 0, set()
    L.refresh_places()
    for tool, label, root in all_sources(L):
        files, other = walk(root)
        found += len(files)
        for ext, n in other.items():
            if ext in ARCHIVES:
                unread[ext] += n
        for rel, size, mtime in files:
            key = h64(root + "\0" + rel)
            seen.add(key)
            if known.get(key) != (size, mtime, PARSER):
                jobs.append((tool, label, root, rel, size, mtime))
    if L.get("gone") == "[]":  # deleted before it could be read: nothing left to try again
        L.con.executemany("DELETE FROM file WHERE key=?", [(k,) for k, in L.q("SELECT key FROM file WHERE error LIKE 'OSError%'") if k not in seen])
    # Oldest first, so that a copied message stays with the session that made it.
    jobs.sort(key=lambda j: (j[0], j[5]))
    todo = sum(j[4] for j in jobs)
    say = (lambda *a: None) if quiet else (lambda s: print(s, file=sys.stderr, flush=True))
    say("%d transcript files found, %d new or changed (%.1f GB to read)" % (found, len(jobs), todo / 1e9))
    workers = min(8, os.cpu_count() or 1)
    done = size_done = 0
    mark = time.time()

    def results():
        if workers < 2 or todo < POOL_FROM:
            for j in jobs:
                yield read_job(j)
            return
        way = multiprocessing.get_context("fork" if sys.platform == "linux" else None)
        with ProcessPoolExecutor(workers, mp_context=way, initializer=end_with_parent, initargs=(os.getpid(),)) as pool:
            queue, it = [], iter(jobs)
            for j in it:
                queue.append(pool.submit(read_job, j))
                if len(queue) >= workers * 4:
                    yield queue.pop(0).result()
            while queue:
                yield queue.pop(0).result()

    for res in results():
        store(L, res)
        done, size_done = done + 1, size_done + res["job"][4]
        if done % 200 == 0:
            L.con.commit()
        if time.time() - mark > 15:
            mark = time.time()
            say("  %d of %d files, %.0f%%" % (done, len(jobs), 100.0 * size_done / max(1, todo)))
    mark_codex_copies(L)
    L.put("unread", json.dumps(unread))
    L.put("last_snapshot", dt.datetime.now().isoformat(timespec="seconds"))
    L.con.commit()
    keep_stats_cache()
    write_csvs(L)
    new = (L.one("SELECT count(*) FROM msg") or 0) - before
    say("%d new messages counted in %.0f seconds" % (new, time.time() - t0))
    return len(jobs), new


def keep_stats_cache():
    """Claude Code's own per-day counts outlive its 30-day clean-up, so keep a merged copy. Totals only."""
    dst = home_dir() / "claude_stats_cache.json"
    try:
        kept = json.loads(dst.read_text("utf-8"))
    except (OSError, ValueError):
        kept = {}
    spots = [("wsl", Path.home() / ".claude" / "stats-cache.json")] + [("windows " + u.name, u / ".claude" / "stats-cache.json") for u in windows_users()]
    for label, p in spots:
        try:
            d = json.loads(p.read_text("utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(d, dict):
            continue
        k = kept.setdefault(label, {"days": {}})
        for row in d.get("dailyModelTokens") or []:
            if isinstance(row, dict) and isinstance(row.get("tokensByModel"), dict):
                old, new = k["days"].get(row.get("date"), {}), {m: num(v) for m, v in row["tokensByModel"].items()}
                k["days"][str(row.get("date"))[:10]] = new if sum(new.values()) >= sum(old.values()) else old
        k["firstSessionDate"] = str(d.get("firstSessionDate") or "")[:30]
        k["totalSessions"] = num(d.get("totalSessions"))
    if kept:
        write_text(dst, json.dumps(kept, indent=1, sort_keys=True))


def write_text(path, text):
    tmp = str(path) + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="") as f:
        f.write(text)
    os.replace(tmp, str(path))


# --------------------------------------------------------------------------------------------- adding up
_override = None


def prices(model):
    global _override
    if _override is None:
        try:
            _override = {k: tuple(float(x) for x in v) for k, v in own_file("prices.json").items() if len(v) == 5}
        except (ValueError, TypeError):
            raise Trouble("prices.json has to hold five numbers for each model, as shown near the top of the script.")
    return _override.get(model) or CLAUDE_PRICES.get(model)


def rate(model, long_prompt=False, flags=0):
    p = prices(model)
    if p is None:
        return None
    if model == "claude-haiku-5-5" and long_prompt and model not in (_override or {}):
        p = HAIKU55_LONG
    x = (FAST_PRICE.get(model, 2.0) if flags & FAST else 1.0) * (1.1 if flags & US else 1.0)
    return tuple(v * x / 1e6 for v in p)


class Sum:
    """Tokens and API-equivalent dollars."""
    FIELDS = ("calls", "tin", "cw5", "cw1", "cr", "tout", "think", "web")

    def __init__(self):
        for f in self.FIELDS:
            setattr(self, f, 0)
        self.usd = self.d_in = self.d_write = self.d_read = self.d_out = self.d_think = 0.0
        self.unpriced = Counter()

    def add(self, model, flags, long_prompt, vals):
        for f, v in zip(self.FIELDS, vals):
            setattr(self, f, getattr(self, f) + (v or 0))
        calls, tin, cw5, cw1, cr, tout, think, web = [v or 0 for v in vals]
        r = rate(model, long_prompt, flags)
        if r is None:
            self.unpriced[model] += tin + cw5 + cw1 + cr + tout
            return self
        self.d_in += tin * r[0]
        self.d_write += cw5 * r[1] + cw1 * r[2]
        self.d_read += cr * r[3]
        self.d_out += tout * r[4]
        self.d_think += think * r[4]
        self.usd += tin * r[0] + cw5 * r[1] + cw1 * r[2] + cr * r[3] + tout * r[4] + web * WEB_SEARCH
        return self

    def merge(self, o):
        for f in self.FIELDS + ("usd", "d_in", "d_write", "d_read", "d_out", "d_think"):
            setattr(self, f, getattr(self, f) + getattr(o, f))
        self.unpriced.update(o.unpriced)
        return self

    @property
    def tokens(self):
        return self.tin + self.cw5 + self.cw1 + self.cr + self.tout

    def driver(self):
        """The largest part of the cost, in words."""
        parts = [(self.d_write, "writing context to the cache"), (self.d_read, "re-reading earlier context"), (self.d_think, "thinking"),
                 (self.d_out - self.d_think, "written output"), (self.d_in, "new input")]
        top = max(parts)
        return "%s is %s of it" % (top[1], pct(top[0], self.usd)) if self.usd else "no priced usage"


BASE = """FROM msg m JOIN thread t ON t.key=m.thread JOIN session s ON s.key=t.session JOIN place p ON p.id=m.place
 JOIN name mo ON mo.id=m.model JOIN name ef ON ef.id=m.effort WHERE m.day BETWEEN ? AND ?"""


def totals(L, d0, d1, *keys):
    """{key tuple (or single key): Sum} for the days d0..d1"""
    cols = ", ".join(keys)
    out = defaultdict(Sum)
    n = len(keys)
    for r in L.con.execute("""SELECT %s mo.s, m.flags & 3, (m.tin+m.cw5+m.cw1+m.cr) > 100000 AS lng, count(*), sum(m.tin), sum(m.cw5), sum(m.cw1),
            sum(m.cr), sum(m.tout), sum(m.think), sum(m.web) %s GROUP BY %s mo.s, m.flags & 3, lng"""
                           % (cols + "," if n else "", BASE, cols + "," if n else ""), (d0, d1)):
        out[r[0] if n == 1 else r[:n]].add(r[n], r[n + 1], r[n + 2], r[n + 3:])
    return out


def codex_cost(model, tier, tin, cached, cw, tout, long_prompt):
    p = CODEX_PRICES.get(model)
    if p is None:
        return None
    lg = long_prompt and model not in CODEX_NO_LONG_TIER and re.match(r"gpt-(?:5\.[4-9]|[6-9])", model)
    a, b = (2.0, 1.5) if lg else (1.0, 1.0)
    x = {1: 2.5 if model == "gpt-5.5" else 2.0, 2: 0.5, 3: 3.0 if model.startswith("gpt-6.2") else 6.0}.get(tier, 1.0)
    return x * (a * (tin * p[0] + cached * p[1] + cw * p[2]) + b * tout * p[3]) / 1e6


def codex_totals(L, d0, d1, key="mo.s"):
    """{key: [calls, input, cached, cache write, output, reasoning, dollars, unpriced tokens]}"""
    out = defaultdict(lambda: [0, 0, 0, 0, 0, 0, 0.0, 0])
    for r in L.q("""SELECT %s, mo.s, (c.tin+c.cached+c.cwrite) > 272000 AS lng, count(*), sum(c.tin), sum(c.cached), sum(c.cwrite), sum(c.tout), sum(c.reason), c.tier
            FROM codex c JOIN place p ON p.id=c.place JOIN name mo ON mo.id=c.model WHERE c.copy<>1 AND c.day BETWEEN ? AND ? GROUP BY 1, 2, 3, c.tier""" % key, (d0, d1)):
        o = out[r[0]]
        for i in range(6):
            o[i] += r[3 + i] or 0
        usd = codex_cost(r[1], r[9], r[4], r[5], r[6], r[7], r[2])
        o[6] += usd or 0
        o[7] += 0 if usd is not None else r[4] + r[5] + r[6] + r[7]
    return out


CSV_HEAD = ["day", "week", "tool", "project", "model", "part", "calls", "input", "cache_write_5m", "cache_write_1h", "cache_read", "output", "thinking",
            "total_tokens", "api_equivalent_usd"]


def write_csvs(L):
    """Plain totals per day and week, made from the ledger, which never drops anything."""
    path = home_dir() / "daily_totals.csv"
    new = defaultdict(list)
    for (day, project, model, kind), s in totals(L, 0, 99999999, "m.day", "p.project", "mo.s", "t.kind").items():
        d = ddate(day)
        new[(d.isoformat(), "claude")].append([d.isoformat(), week_name(d), "claude", project, model, KIND[kind], s.calls, s.tin, s.cw5, s.cw1, s.cr, s.tout, s.think,
                                               s.tokens, "%.4f" % s.usd])
    for r in L.q("SELECT DISTINCT day FROM codex"):
        d = ddate(r[0])
        for key, o in codex_totals(L, r[0], r[0], "p.project || char(31) || mo.s").items():
            project, model = key.split("\x1f")
            new[(d.isoformat(), "codex")].append([d.isoformat(), week_name(d), "codex", project, model, "codex", o[0], o[1], o[3], 0, o[2], o[4], o[5],
                                                  o[1] + o[2] + o[3] + o[4], "%.4f" % o[6]])
    if not L.get("older"):  # a new ledger next to an older CSV: take its days over, because their transcripts may be gone
        try:
            with open(path, newline="", encoding="utf-8") as f:
                L.con.executemany("INSERT INTO older VALUES(?,?,?)", [(r[0], r[2], json.dumps(r)) for r in list(csv.reader(f))[1:] if len(r) == len(CSV_HEAD)])
        except OSError:
            pass
        L.put("older", "taken over")
        L.con.commit()
    old = defaultdict(list)
    for day, tool, row in L.q("SELECT day, tool, row FROM older"):
        old[(day, tool)].append(json.loads(row))
    for k, rows in old.items():
        if sum(int(r[13]) for r in rows) > sum(int(r[13]) for r in new.get(k, [])):
            new[k] = rows
    out = [r for k in sorted(new) for r in sorted(new[k], key=lambda r: [str(x) for x in r[:6]])]
    save_csv(path, CSV_HEAD, out)
    weekly = defaultdict(lambda: [0] * 8 + [0.0])
    for r in out:
        w = weekly[tuple(r[1:6])]
        for i in range(8):
            w[i] += int(r[6 + i])
        w[8] += float(r[14])
    save_csv(home_dir() / "weekly_totals.csv", CSV_HEAD[1:], [list(k) + v[:8] + ["%.2f" % v[8]] for k, v in sorted(weekly.items())])


def save_csv(path, head, rows):
    tmp = str(path) + ".tmp"
    with open(tmp, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(head)
        w.writerows(rows)
    os.replace(tmp, str(path))


# --------------------------------------------------------------------------------------------- waste
def measure(L, d0, d1):
    """Every waste measure for a period, in API-equivalent dollars, with the evidence for it."""
    M = {"all": Sum(), "kind": defaultdict(Sum), "effort": defaultdict(Sum)}
    end = int(dt.datetime.combine(ddate(d1) + dt.timedelta(days=1), dt.time()).timestamp() * 1000)  # later calls belong to a later period
    for (kind, effort), s in totals(L, d0, d1, "t.kind", "ef.s").items():
        M["all"].merge(s)
        M["kind"][kind].merge(s)
        M["effort"][effort or "not recorded"].merge(s)

    # context written to the cache a second time
    M["miss"] = defaultdict(lambda: [0.0, 0, 0])  # (agents?, why) -> dollars, tokens, times
    in_hour = defaultdict(int)
    for model, fl, kind, why, one_hour, soon, tok, n in L.q(
            """SELECT mo.s, m.flags & 3, t.kind>0, m.why, m.cw1>m.cw5, m.gap<3600, sum(m.miss), count(*) %s AND m.miss>0 GROUP BY 1,2,3,4,5,6""" % BASE, (d0, d1)):
        r = rate(model, False, fl)
        if r:
            x = M["miss"][(kind, why)]
            x[0] += tok * ((r[2] if one_hour else r[1]) - r[3])
            x[1] += tok
            x[2] += n
        if kind and why == 1 and soon and not one_hour:
            in_hour[(model, fl)] += tok
    # would a one-hour cache for agents have been cheaper?
    M["agent_ttl"] = 0.0
    for model, fl, w5 in L.q("SELECT mo.s, m.flags & 3, sum(m.cw5) %s AND t.kind>0 GROUP BY 1,2" % BASE, (d0, d1)):
        r, lost = rate(model, False, fl), in_hour.get((model, fl), 0)
        if r and w5:
            M["agent_ttl"] += w5 * r[1] - ((w5 - lost) * r[2] + lost * r[3])

    # reading very long context
    M["long"] = [0.0, 0]
    for model, fl, tok, n in L.q("SELECT mo.s, m.flags & 3, sum(m.cr-%d), count(*) %s AND m.cr>%d GROUP BY 1,2" % (LONG_CTX, BASE, LONG_CTX), (d0, d1)):
        r = rate(model, True, fl)
        M["long"][0] += tok * r[3] if r else 0
        M["long"][1] += n

    # what is loaded before any work starts: the first call as priced, then carried through the later calls
    M["start"] = {}
    for kind, model, fl, n, tin, w5, w1, cr, carried in L.q(
            """SELECT k, mo, fl, count(*), sum(tin), sum(cw5), sum(cw1), sum(cr), sum((tin+cw5+cw1+cr)*(calls-1)) FROM (
               SELECT t.kind>0 AS k, mo.s AS mo, m.flags & 3 AS fl, m.tin, m.cw5, m.cw1, m.cr,
               (SELECT count(*) FROM msg x WHERE x.thread=m.thread AND x.ms<%d) AS calls %s AND m.flags & %d) GROUP BY 1,2,3""" % (end, BASE, FIRST), (d0, d1)):
        r, x = rate(model, False, fl), M["start"].setdefault(kind, [0, 0, 0.0])
        x[0] += n
        x[1] += tin + w5 + w1 + cr
        x[2] += (tin * r[0] + w5 * r[1] + w1 * r[2] + cr * r[3] + carried * r[3]) if r else 0
    M["longest"] = L.q("""SELECT count(*), max(n) FROM (SELECT count(*) AS n FROM msg m JOIN thread t ON t.key=m.thread WHERE t.kind=0 AND m.day BETWEEN ? AND ?
        GROUP BY t.session HAVING count(*)>=%d)""" % MANY_CALLS, (d0, d1))[0]

    # top effort on small questions
    M["simple"] = [0.0, 0, 0.0]
    for model, effort, n, think, tout in L.q(
            """SELECT mo.s, ef.s, count(*), sum(u.think), sum(u.tout) FROM turn u JOIN name mo ON mo.id=u.model JOIN name ef ON ef.id=u.effort
               WHERE u.day BETWEEN ? AND ? AND u.calls<=%(calls)d AND u.tools<=%(tools)d AND u.edits=0 AND u.agents=0 GROUP BY 1,2""" % SMALL, (d0, d1)):
        r = rate(model)
        if effort in HIGH and r:
            M["simple"][0] += think * r[4]
            M["simple"][1] += n
            M["simple"][2] += tout * r[4]
    M["turns"] = L.one("SELECT count(*) FROM turn WHERE day BETWEEN ? AND ?", (d0, d1)) or 0
    M["think_high"] = sum(s.d_think for e, s in M["effort"].items() if e in HIGH)

    # many agents on a small job
    cost, wf_cost, agents = defaultdict(float), defaultdict(float), defaultdict(set)
    ro_now = ro_then = 0.0
    ro_threads = set()
    changed = {r[0] for r in L.q("SELECT DISTINCT thread FROM tool WHERE flags & ? AND thread IN (SELECT thread FROM msg WHERE day BETWEEN ? AND ?)", (CHANGES, d0, d1))}
    M["model_agents"] = defaultdict(Sum)
    for (skey, tkey, kind, model), s in totals(L, d0, d1, "s.key", "t.key", "t.kind", "mo.s").items():
        if not kind:
            continue
        cost[skey] += s.usd
        wf_cost[skey] += s.usd if kind == 2 else 0
        agents[skey].add(tkey)
        M["model_agents"][model].merge(s)
        p = prices(model)
        if p and p[4] >= 20 and tkey not in changed:
            ro_now += s.usd
            ro_threads.add(tkey)
            ro_then += Sum().add("claude-sonnet-5-6", 0, False, [getattr(s, f) for f in Sum.FIELDS]).usd
    M["readonly"] = [ro_now, ro_now - ro_then, len(ro_threads)]
    # over the whole life of the session; a shell command that writes counts as one more file
    work = {r[0]: r[1:] for r in L.q("""SELECT t.session, count(DISTINCT CASE WHEN o.flags & %d THEN o.fkey END) + count(CASE WHEN o.flags & %d THEN 1 END), sum(o.added+o.cut)
        FROM tool o JOIN thread t ON t.key=o.thread WHERE o.flags & %d GROUP BY 1""" % (EDIT, SHELL, EDIT | SHELL))}
    many = [(cost[k], len(v)) + tuple(work.get(k, (0, 0))) + (k,) for k, v in agents.items() if len(v) >= 4]
    M["small_jobs"] = sorted((x for x in many if 1 <= x[2] <= 2 and x[3] < 100), reverse=True)
    M["small_wf"] = sum(wf_cost[x[4]] for x in M["small_jobs"])  # already counted under small jobs
    M["no_edits"] = sorted((x for x in many if x[2] == 0), reverse=True)

    # the same look-ups again, and very large tool output
    M["again"], M["later"], M["bigout"], M["bigout_by"] = [0.0, 0, 0], [0.0, 0, 0], [0.0, 0, 0], Counter()
    for model, name, rep, isbig, n, chars, carry in L.q(
            """SELECT mo.s, na.s, o.rep, o.chars>=%d, count(*), sum(o.chars),
               sum(o.chars*min(o.after, (SELECT count(*) FROM msg x WHERE x.thread=o.thread AND x.ms>o.ms AND x.ms<%d)))
               FROM tool o JOIN name mo ON mo.id=o.model JOIN name na ON na.id=o.name
               WHERE o.day BETWEEN ? AND ? AND (o.rep>0 OR o.chars>=%d) GROUP BY 1,2,3,4""" % (BIG_OUTPUT, end, BIG_OUTPUT), (d0, d1)):
        r = rate(model)
        usd = (chars * r[1] + carry * r[3]) / CHARS_PER_TOKEN if r else 0
        for on, key in ((rep == 1, "again"), (rep == 2, "later"), (isbig, "bigout")):
            if on:
                M[key][0] += usd
                M[key][1] += n
                M[key][2] += int(chars / CHARS_PER_TOKEN)
        if isbig:
            M["bigout_by"][name] += usd
    M["files"] = L.q("""SELECT na.s, p.project, count(*), count(DISTINCT o.thread), sum(o.chars) FROM tool o JOIN thread t ON t.key=o.thread JOIN name na ON na.id=o.file
        JOIN place p ON p.id=o.place WHERE o.day BETWEEN ? AND ? AND o.flags & ? AND o.fkey<>0 GROUP BY t.session, o.fkey HAVING count(*)>=5 ORDER BY 5 DESC LIMIT 5""",
                     (d0, d1, READ))

    M["shared"] = [0.0, 0]
    for model, n, chars in L.q("""SELECT na.s, sum(k-1), sum(total-top) FROM (SELECT t.session, max(o.model) AS model, count(*) AS k, sum(o.c) AS total, max(o.c) AS top
            FROM (SELECT thread, fkey, model, max(chars) AS c FROM tool WHERE day BETWEEN ? AND ? AND flags & ? AND fkey<>0 GROUP BY thread, fkey) o
            JOIN thread t ON t.key=o.thread GROUP BY t.session, o.fkey HAVING count(*)>1) z JOIN name na ON na.id=z.model GROUP BY 1""", (d0, d1, READ)):
        r = rate(model)
        M["shared"][0] += chars * r[1] / CHARS_PER_TOKEN if r else 0
        M["shared"][1] += n
    M["waits"] = L.one("SELECT count(*) FROM tool o JOIN thread t ON t.key=o.thread WHERE t.kind>0 AND o.day BETWEEN ? AND ? AND o.flags & ?", (d0, d1, WAIT)) or 0

    # redone or thrown away
    M["discards"] = L.q("""SELECT count(*), count(DISTINCT t.session) FROM tool o JOIN thread t ON t.key=o.thread WHERE o.day BETWEEN ? AND ? AND o.flags & ?""", (d0, d1, DISCARD))[0]
    M["rewrites"] = L.q("""SELECT na.s, p.project, count(*), sum(o.added) FROM tool o JOIN thread t ON t.key=o.thread JOIN name na ON na.id=o.file JOIN place p ON p.id=o.place
        WHERE o.day BETWEEN ? AND ? AND o.flags & ? GROUP BY t.session, o.fkey HAVING count(*)>=4 ORDER BY 4 DESC LIMIT 5""", (d0, d1, WRITE))
    M["stopped"] = [0, 0.0]
    for model, n, tout in L.q("SELECT mo.s, count(*), sum(u.tout) FROM turn u JOIN name mo ON mo.id=u.model WHERE u.stop=1 AND u.day BETWEEN ? AND ? GROUP BY 1", (d0, d1)):
        r = rate(model)
        M["stopped"][0] += n
        M["stopped"][1] += tout * r[4] if r else 0
    M["hit_days"] = L.one("SELECT count(DISTINCT day) FROM hit WHERE day BETWEEN ? AND ?", (d0, d1)) or 0
    M["hits"] = {k: n for k, n in L.q("SELECT kind, count(DISTINCT day) FROM hit WHERE day BETWEEN ? AND ? GROUP BY 1", (d0, d1))}
    M["days"] = max(1, (ddate(d1) - ddate(d0)).days + 1)
    return M


def ideas(M):
    """Possible changes, best first. `waste` is what was measured; `saving` is a cautious share of it."""
    T, out = M["all"].usd, []
    if T <= 0:
        return out

    def add(rule, waste, share, title, why, lose, how):
        waste = min(waste, T)
        if waste * share >= max(0.5, 0.01 * T):
            out.append({"rule": rule, "waste": waste, "saving": waste * share, "title": title, "why": why, "lose": lose, "how": how})

    ex = M["miss"].get((1, 1), [0.0, 0, 0])
    waited = "Agents waited longer than five minutes %s times%s, so %s tokens of context were written to the cache again. That cost %s." % (
        "{:,}".format(ex[2]), " (%s of their commands were sleeps or watch loops)" % "{:,}".format(M["waits"]) if M["waits"] else "", big(ex[1]), money(ex[0]))
    if M["agent_ttl"] > 0.3 * ex[0] and M["agent_ttl"] > 0:
        add("agent-cache", ex[0], min(0.9, M["agent_ttl"] / ex[0]), "Give subagents the one-hour cache",
            waited, "One-hour cache writes cost 60% more than five-minute ones, so weeks with only quick agents would cost a little more. The saving shown already allows for that.",
            'Add "subagentPromptCacheTtl": "1h" to ~/.claude/settings.json (needs Claude Code 2.1.242 or newer).')
    else:
        add("agent-wait", ex[0], 0.5, "Stop agents from sitting in long waits",
            waited, "Slow builds and tests have to be started and checked by the main conversation, which keeps a one-hour cache.",
            "Tell agents not to sleep or poll, and to hand long builds and test runs back to the main conversation.")
    mx = M["miss"].get((0, 1), [0.0, 0, 0])
    add("main-cache", mx[0], 0.6, "Start fresh after a long break instead of picking up a big conversation",
        "%d times a conversation went on after its cache had expired, and %s tokens were processed again. That cost %s." % (mx[2], big(mx[1]), money(mx[0])),
        "The new conversation does not know the earlier details unless you ask for a short hand-over note first.",
        "Before a break of over an hour, ask for a hand-over note, then use /clear and paste the note when you return.")
    add("long-context", M["long"][0], 0.6, "Clear or compact the conversation before it passes %d,000 tokens" % (LONG_CTX // 1000),
        "%s calls re-read more than %d,000 tokens of earlier conversation. The part above that line cost %s." % ("{:,}".format(M["long"][1]), LONG_CTX // 1000, money(M["long"][0])),
        "Claude forgets details that are not in the summary or in files.", "Use /clear between unrelated tasks, and /compact at natural breaks.")
    add("simple-effort", M["simple"][0], 0.6, "Use medium effort for questions and small checks",
        "%d of %d prompts were short (up to %d calls, no edits, no agents) but ran at xhigh or max effort. Their thinking cost %s."
        % (M["simple"][1], M["turns"], SMALL["calls"], money(M["simple"][0])),
        "A question that turns out to be hard gets a shallower first answer; you can raise the effort and ask again.",
        "Type /effort medium at the start of a question session, or claude --effort medium.")
    add("effort", M["think_high"] - M["simple"][0], 0.3, "Keep max and xhigh effort for hard problems",
        "Thinking at xhigh and max effort cost %s, %s of the period. High effort also adds steps, which cannot be measured here." % (money(M["think_high"]), pct(M["think_high"], T)),
        "Fewer edge cases get checked on tricky work, so keep high or above for bugs in code you do not know.",
        "Start clear-scope work with /effort medium or /effort high.")
    small = sum(x[0] for x in M["small_jobs"])
    add("small-jobs", small, 0.6, "Do small jobs without a team of agents",
        "%s used 4 or more agents although only one or two files and fewer than 100 lines were changed, as far as the commands show. The agents cost %s." % (many(len(M["small_jobs"]), "session"), money(small)),
        "A small change can still need wide reading or a careful review, and some of these may have been worth it.",
        "Keep ultracode off, and ask for a workflow by name when a job needs one.")
    wf = M["kind"].get(2, Sum()).usd
    if wf > 0.35 * T:
        add("workflows", wf - M["small_wf"], 0.3, "Use workflows only for the biggest jobs",
            "Workflow agents cost %s, %s of the period." % (money(wf), pct(wf, T)),
            "Less parallel checking, so more mistakes can slip through on big changes.",
            "Keep ultracode off, and ask for a workflow by name when the job is large.")
    add("agent-model", M["readonly"][1], 0.7, "Run read-only agents on Sonnet",
        "%s on Opus or a dearer model changed no files, as far as their commands show. They cost %s; the same tokens on Sonnet 5.6 would cost %s."
        % (many(M["readonly"][2], "agent"), money(M["readonly"][0]), money(M["readonly"][0] - M["readonly"][1])),
        "Weaker findings on hard reviews. Keep the stronger model for the final check.",
        "Set model: sonnet in the agent files used for searching and reading.")
    st = M["start"].get(0)
    if st and st[0]:
        avg = st[1] / float(st[0])
        if avg > 40_000:
            add("startup", st[2] * (avg - 25_000) / avg, 0.5, "Load less before the work starts",
                "%s began with %s tokens on average, before any work. Loading and carrying that cost %s." % (many(st[0], "conversation"), big(avg), money(st[2])),
                "Tools you switch off are not there until you switch them on again.", "Turn off connectors, MCP servers and plugins that you rarely use, and shorten CLAUDE.md.")
    add("big-output", M["bigout"][0], 0.5, "Trim very large command output",
        "%s longer than %d,000 characters stayed in the conversation. That cost about %s (rough)." % (many(M["bigout"][1], "tool result"), BIG_OUTPUT // 1000, money(M["bigout"][0])),
        "Claude may need a second look for a detail that was cut.", "Ask for filtered output (tail, grep, --quiet), and let agents read long logs.")
    add("again", M["again"][0], 0.7, "Avoid reading unchanged files twice",
        "%s repeated an earlier one with no edit or command in between. That cost about %s (rough)." % (many(M["again"][1], "look-up"), money(M["again"][0])),
        "Little: the content is already in the conversation.", "Say in CLAUDE.md: do not read a file again unless it changed.")
    return sorted(out, key=lambda x: -x["saving"])


# --------------------------------------------------------------------------------------------- results: PRs and releases
def ask_github(L, repos, since_ms, budget=90):
    """Merged pull requests and releases for these repositories, through the user's own gh. Returns a short status."""
    if config().get("github") is False:
        return "off in config.json"
    if not repos:
        return "no GitHub repository was used in this period"
    tools = [x for x in (shutil.which("gh"), shutil.which("gh.exe")) if x]
    gh = next((x for x in tools if run_out([x, "api", "rate_limit"], 20) is not None), None)
    if not gh:
        return "gh is not signed in, or GitHub could not be reached" if tools else "gh is not installed"
    t0, ok, failed = time.time(), 0, []
    for repo in repos:
        if time.time() - t0 > budget:
            failed.append(repo)
            continue
        rows, good = [], False
        for page in (1, 2, 3):
            out = run_out([gh, "api", "repos/%s/pulls?state=closed&sort=updated&direction=desc&per_page=100&page=%d" % (repo, page)], 25)
            try:
                got = json.loads(out) if out else None
            except ValueError:
                got = None
            if not isinstance(got, list):
                break
            good = True
            for p in got:
                ms = iso_ms(p.get("merged_at"))
                if ms:
                    rows.append((repo, "pr", str(p.get("number")), ms, day_of(ms), text((p.get("head") or {}).get("ref"), 120), short_title(p.get("title"))))
            if len(got) < 100 or iso_ms(got[-1].get("updated_at")) < since_ms:
                break
        out = run_out([gh, "api", "repos/%s/releases?per_page=50" % repo], 25) if good else None
        try:
            for r in json.loads(out) if out else []:
                ms = iso_ms(r.get("published_at"))
                if ms:
                    rows.append((repo, "release", text(r.get("tag_name"), 60), ms, day_of(ms), "", short_title(r.get("name"))))
        except (ValueError, AttributeError):
            pass
        have = {r[2] for r in rows if r[1] == "pr"} | {r[0] for r in L.q("SELECT id FROM shipped WHERE repo=? AND kind='pr'", (repo,))}
        for n, in L.q("SELECT DISTINCT num FROM pr WHERE repo=? ORDER BY num DESC", (repo,)) if good else []:
            if str(n) not in have and time.time() - t0 < budget:
                try:
                    p = json.loads(run_out([gh, "api", "repos/%s/pulls/%d" % (repo, n)], 25) or "{}")
                except ValueError:
                    p = {}
                if p.get("number"):
                    ms = iso_ms(p.get("merged_at"))
                    rows.append((repo, "pr" if ms else "unmerged", str(n), ms, day_of(ms), text((p.get("head") or {}).get("ref"), 120), short_title(p.get("title"))))
        L.con.executemany("INSERT OR REPLACE INTO shipped VALUES(?,?,?,?,?,?,?)", rows)
        L.con.execute("INSERT OR REPLACE INTO asked VALUES(?,?,?)", (repo, int(time.time() * 1000), 1 if good else 0))
        ok += good
        if not good:
            failed.append(repo)
    L.con.commit()
    return "; ".join([many(ok, "repository", "repositories") + " checked"] * bool(ok) + ["not reachable: " + ", ".join(sorted(failed))] * bool(failed))


def busy_repos(L, d0, d1, top=15):
    cost = Counter()
    for repo, s in totals(L, d0, d1, "p.repo").items():
        if repo:
            cost[repo] += s.usd
    for repo, o in codex_totals(L, d0, d1, "p.repo").items():
        if repo:
            cost[repo] += o[6]
    return [r for r, _ in cost.most_common(top)]


def commits_on_main(root, a_ms, b_ms):
    """Commits that reached the default branch in a period, from the local clone. None when it cannot be told."""
    if not root or not os.path.isdir(root):
        return None
    git = ["git", "-c", "safe.directory=*", "-C", root]
    for ref in ("origin/HEAD", "origin/main", "origin/master", "main", "master"):
        out = run_out(git + ["rev-list", "--count", "--since=@%d" % (a_ms // 1000), "--until=@%d" % (b_ms // 1000), ref], 20)
        if out is not None:
            return int(out.strip() or 0)
    return None


def session_results(L, d0, d1, top=15):
    """The dearest sessions of a period, each with what it led to, as far as that can be shown."""
    per, places, kinds = defaultdict(Sum), defaultdict(Counter), defaultdict(lambda: defaultdict(float))
    for (skey, place, kind), s in totals(L, d0, d1, "s.key", "m.place", "t.kind").items():
        per[skey].merge(s)
        places[skey][place] += s.usd + 1e-9
        kinds[skey][kind] += s.usd
    rows = []
    for skey, s in sorted(per.items(), key=lambda kv: -kv[1].usd)[:top]:
        sid, title = L.q("SELECT sid, title FROM session WHERE key=?", (skey,))[0]
        first, last = L.q("SELECT min(m.ms), max(m.ms2) FROM msg m JOIN thread t ON t.key=m.thread WHERE t.session=?", (skey,))[0]
        project, repo, root = L.q("SELECT project, repo, root FROM place WHERE id=?", (places[skey].most_common(1)[0][0],))[0]
        repos = {r[0] for r in L.q("SELECT DISTINCT p.repo FROM msg m JOIN thread t ON t.key=m.thread JOIN place p ON p.id=m.place WHERE t.session=? AND p.repo<>''", (skey,))}
        branches = {r[0] for r in L.q("SELECT DISTINCT n.s FROM msg m JOIN thread t ON t.key=m.thread JOIN name n ON n.id=m.branch WHERE t.session=?", (skey,))} - {
            "", "HEAD", "main", "master"}
        flags = 0
        for f, in L.q("SELECT DISTINCT o.flags FROM tool o JOIN thread t ON t.key=o.thread WHERE t.session=? AND o.err=0", (skey,)):
            flags |= f
        files, lines_ = L.q("SELECT count(DISTINCT o.fkey), total(o.added) FROM tool o JOIN thread t ON t.key=o.thread WHERE t.session=? AND o.flags & ?", (skey, EDIT))[0]
        n_agents = L.one("SELECT count(*) FROM thread WHERE session=? AND kind>0", (skey,))
        checked = {r for r in repos if (L.one("SELECT ms FROM asked WHERE repo=? AND ok=1", (r,)) or 0) >= last}  # asked after the session ended
        found, sure = [], None
        for r, n, how in L.q("""SELECT DISTINCT p.repo, p.num, p.how FROM pr p LEFT JOIN tool o ON o.key=p.tool LEFT JOIN thread t ON t.key=o.thread
                WHERE ifnull(t.session, p.session)=?""", (skey,)):
            state = {k for k, in L.q("SELECT kind FROM shipped WHERE repo=? AND id=? AND kind<>'release'", (r or repo, str(n)))}
            if "pr" in state or (how == "merged by command" and not state):
                found.append("PR #%d merged" % n)
            elif state:
                asked_on = ddate(day_of(L.one("SELECT ms FROM asked WHERE repo=?", (r or repo,))))
                found.append("PR #%d not merged by %s" % (n, span(asked_on, asked_on)))
            else:
                found.append("PR #%d, merge not checked" % n)
            sure = "exact"
        day = 86_400_000
        if not any(x.endswith(" merged") for x in found):
            for r in checked:
                for n, ms, br in L.q("SELECT id, ms, branch FROM shipped WHERE repo=? AND kind='pr' AND ms BETWEEN ? AND ?", (r, first, last + 7 * day)):
                    if br in branches:
                        found.append("PR #%s merged (same branch)" % n)
                        sure = "likely"
                    elif ms <= last + day:
                        found.append("PR #%s merged within a day" % n)
                        sure = sure or "possible"
        for r in checked:
            for tag, in L.q("SELECT id FROM shipped WHERE repo=? AND kind='release' AND ms BETWEEN ? AND ?", (r, first, last + day)):
                found.append("release %s within a day" % tag)
                sure = sure or "possible"
        if not found:
            n = commits_on_main(root, first, last + day)
            if n:
                found.append("%s on the main branch within a day" % many(n, "commit"))
                sure = "possible"
        found = list(dict.fromkeys(found))
        if not found:
            sure = "none"
            found.append("release or deploy command run" if flags & RELEASE else
                         "pushed, no merge found" if flags & PUSH and checked else "pushed; GitHub not checked" if flags & PUSH else
                         "committed, no push seen" if flags & COMMIT else
                         "no files changed (research, planning or review)" if not files and not flags & SHELL else
                         "not in a GitHub repository" if not repos else "files changed, no commit found" if checked else "files changed; GitHub not checked")
        rows.append({"sid": sid, "title": title, "project": project, "day": ddate(day_of(first)), "end": ddate(day_of(last)), "sum": s, "agents": n_agents,
                     "agent_usd": kinds[skey][1] + kinds[skey][2], "files": files, "lines": int(lines_), "sure": sure, "found": "; ".join(found[:4]) + (" and %d more" % (len(found) - 4) if len(found) > 4 else "")})
    return rows


# --------------------------------------------------------------------------------------------- the weekly report
def table(head, rows, right=()):
    out = ["| " + " | ".join(head) + " |", "|" + "|".join(" ---: " if i in right else " --- " for i in range(len(head))) + "|"]
    return out + ["| " + " | ".join(str(c) for c in r) + " |" for r in rows]


def week_facts(L, week):
    a, b = week_days(week)
    d0, d1 = dnum(a), dnum(b)
    M = measure(L, d0, d1)
    cx = codex_totals(L, d0, d1)
    M["codex"] = [sum(o[i] for o in cx.values()) for i in range(8)]
    M["sessions"] = L.one("SELECT count(DISTINCT t.session) FROM msg m JOIN thread t ON t.key=m.thread WHERE m.day BETWEEN ? AND ?", (d0, d1)) or 0
    M["prs"] = L.one("SELECT count(*) FROM shipped WHERE kind='pr' AND day BETWEEN ? AND ?", (d0, d1)) or 0
    M["releases"] = L.one("SELECT count(*) FROM shipped WHERE kind='release' AND day BETWEEN ? AND ?", (d0, d1)) or 0
    M["by_day"] = totals(L, d0, d1, "m.day")
    M["span"] = (a, b)
    return M


def verdict(L, week, N, P):
    """Did last week's suggestion help? The dollars and the share of the week both have to move, so that a busier or quieter week does not decide it."""
    r = L.q("SELECT rule, title FROM tip WHERE week=?", (week_name(week_days(week)[0] - dt.timedelta(days=7)),))
    T, T0 = N["all"].usd, P["all"].usd
    if not r or not T0:
        return None
    rule, title = r[0]
    if T < 0.1 * T0:
        return title, "Too little usage this week to tell."
    now, was = rule_waste(N, rule), rule_waste(P, rule)
    word = ("It probably helped" if now < 0.85 * was and now / T < 0.85 * was / T0 else
            "It did not help" if now > 1.15 * was and now / T > 1.15 * was / T0 else "No clear change")
    return title, "%s: that cost was %s of the week before (%s) and %s of this week (%s)." % (word, pct(was, T0), money(was), pct(now, T), money(now))


def rule_waste(M, rule):
    small = sum(x[0] for x in M["small_jobs"])
    st = M["start"].get(0)
    avg = st[1] / float(st[0]) if st and st[0] else 0
    return max(0.0, min(M["all"].usd, {"agent-cache": M["miss"].get((1, 1), [0])[0], "agent-wait": M["miss"].get((1, 1), [0])[0], "main-cache": M["miss"].get((0, 1), [0])[0],
            "long-context": M["long"][0], "simple-effort": M["simple"][0], "effort": M["think_high"] - M["simple"][0], "small-jobs": small,
            "workflows": M["kind"].get(2, Sum()).usd - M["small_wf"], "agent-model": M["readonly"][1],
            "startup": st[2] * max(0.0, avg - 25_000) / avg if avg else 0.0, "big-output": M["bigout"][0], "again": M["again"][0]}.get(rule, 0.0)))


def weekly_report(L, week, how, github):
    a, b = week_days(week)
    N, P = week_facts(L, week), week_facts(L, week_name(a - dt.timedelta(days=7)))
    T, T0 = N["all"], P["all"]
    d0, d1 = dnum(a), dnum(b)
    out = ["# Claude Code usage, %s%s" % (span(a, b), "" if b < dt.date.today() else " (so far)"), ""]
    if T.usd or T.tokens:
        out.append("**About %s of usage at API prices, %s.** This is an estimate from token counts, not what you paid on your plan."
                   % (money(T.usd), versus(T.usd, T0.usd)))
    else:
        out.append("**No Claude Code usage was found on this computer for this week.**")
    out.append("")

    def row(name, f, show=money):
        x, y = f(N), f(P)
        return [name, show(x), show(y), change(x, y)]

    plain = lambda n: "{:,}".format(int(n))  # noqa: E731
    rows = [row("**All Claude Code**, API-equivalent", lambda m: m["all"].usd),
            row("Main conversations", lambda m: m["kind"].get(0, Sum()).usd), row("Subagents", lambda m: m["kind"].get(1, Sum()).usd),
            row("Workflow agents", lambda m: m["kind"].get(2, Sum()).usd), row("Tokens, all kinds", lambda m: m["all"].tokens, big),
            row("Sessions", lambda m: m["sessions"], plain), row("Days that hit a plan limit", lambda m: m["hit_days"], plain)]
    if re.match("[1-9]", github):  # at least one repository was checked
        rows.append(row("Pull requests merged", lambda m: m["prs"], plain))
        rows.append(row("Releases", lambda m: m["releases"], plain))
    if N["codex"][0] or P["codex"][0]:
        x, y = N["codex"], P["codex"]
        rows.append(["Codex (separate), API-equivalent"] + ["no price" if o[7] and not o[6] else money(o[6]) for o in (x, y)] + ["–" if x[7] or y[7] else change(x[6], y[6])])
    out += table(["", "This week", "Week before", "Change"], rows, (1, 2, 3))
    by = N["by_day"]
    out += ["", "By day: " + " · ".join("%s %s" % ((a + dt.timedelta(days=i)).strftime("%a"), money(by[dnum(a + dt.timedelta(days=i))].usd) if dnum(a + dt.timedelta(days=i)) in by else "–")
                                       for i in range(7))]
    parts = sorted(totals(L, d0, d1, "p.project", "t.kind").items(), key=lambda kv: -kv[1].usd)
    if parts and T.usd:
        out += ["", "## Top three costs", ""]
        for i, ((project, kind), s) in enumerate(parts[:3], 1):
            out.append("%d. **%s, %s: %s** (%s of the week). %s." % (i, project, KIND[kind], money(s.usd), pct(s.usd, T.usd), s.driver()[0].upper() + s.driver()[1:]))
    tips = ideas(N)
    if tips:
        t = tips[0]
        out += ["", "## One change for next week", "", "**%s.** It could save roughly %s of usage a week, at API prices." % (t["title"], money(t["saving"])), "",
                "- Why: " + t["why"], "- What you might lose: " + t["lose"], "- How: " + t["how"]]
        if L.one("SELECT rule FROM tip WHERE week=?", (week_name(a - dt.timedelta(days=7)),)) == t["rule"]:
            out.append("- This is the same suggestion as last week, because it is still the largest saving.")
        L.con.execute("INSERT OR REPLACE INTO tip VALUES(?,?,?,?)", (week, t["rule"], t["title"], t["saving"]))
    elif T.usd:
        out += ["", "## One change for next week", "", "Nothing stands out: no change would clearly save $0.50 and 1% of the week."]
        L.con.execute("DELETE FROM tip WHERE week=?", (week,))
    L.con.commit()
    v = verdict(L, week, N, P)
    out += ["", "## Last week's suggestion", "", "%s. %s This compares two weeks; it cannot show whether you followed the advice." % v if v
            else "There was no suggestion for the week before, so there is nothing to compare yet."]
    if N["codex"][0]:
        top = sorted(codex_totals(L, d0, d1, "p.project").items(), key=lambda kv: -kv[1][6])[:3]
        lim = L.q("SELECT minutes, max(used) FROM codex_limit WHERE day BETWEEN ? AND ? GROUP BY 1 ORDER BY 1", (d0, d1))
        unknown = sorted(((k, o[7]) for k, o in codex_totals(L, d0, d1).items() if o[7]), key=lambda x: -x[1])
        out += ["", "## Codex", "", "%s, %s tokens%s.%s%s" % (
            many(N["codex"][0], "call"), big(sum(N["codex"][1:5])),
            ", about %s at API prices. Most on %s" % (money(N["codex"][6]), ", ".join("%s (%s)" % (k, money(o[6])) for k, o in top if o[6])) if N["codex"][6] else "",
            " No price is known for %s, so those tokens are not in the dollar figure." % ", ".join("%s (%s tokens)" % (k, big(v)) for k, v in unknown[:4]) if unknown else "",
            " Highest use of a plan window: " + ", ".join("%.0f%% of the %s window" % (u, window(m)) for m, u in lim) + "." if lim else "")]
    out += ["", "## What this leaves out", ""] + blind_spots(L, N, github)
    out += ["", "Prices read %s. %s %s on %s." % (PRICES_READ, "Made", "by the weekly schedule" if how == "schedule" else "by hand", dt.datetime.now().strftime("%-d %b %Y at %H:%M"
                                                                                                             if os.name != "nt" else "%d %b %Y at %H:%M"))]
    return "\n".join(out) + "\n"


def window(minutes):
    return "weekly" if minutes == 10080 else "%g-hour" % (minutes / 60.0) if minutes else "plan"


def blind_spots(L, M, github):
    out = ["- Cloud sessions (claude.ai/code) and Claude chats. They run on Anthropic's computers and leave no transcript here, but they use the same plan limits."]
    if M["all"].unpriced:
        out.append("- No price is known for %s, so those tokens count as $0." % ", ".join("%s (%s tokens)" % (k, big(v)) for k, v in M["all"].unpriced.most_common(4)))
    bad = L.one("SELECT count(*) FROM file WHERE error<>''") or 0
    if bad:
        out.append("- %s could not be read in full. Run `doctor` for the list." % many(bad, "transcript file"))
    unread = json.loads(L.get("unread", "{}"))
    if unread:
        out.append("- Files in a format this script cannot open: " + ", ".join("%d %s" % (n, ext) for ext, n in sorted(unread.items())) + ".")
    gone = json.loads(L.get("gone", "[]"))
    if gone:
        out.append("- New sessions in folders that were read before and are missing now: %s." % ", ".join(gone))
    if not re.match(r"[1-9][^;]*checked$", github):
        out.append("- Merged pull requests: %s." % github)
    return out


CSS = """:root{color-scheme:light dark;--fg:#1d1d1f;--bg:#fff;--soft:#6b6b70;--line:#dcdce0;--tint:#f5f5f7}
@media(prefers-color-scheme:dark){:root{--fg:#ececee;--bg:#17171a;--soft:#a0a0a8;--line:#36363c;--tint:#212126}}
body{font:16px/1.5 system-ui,"Segoe UI",sans-serif;color:var(--fg);background:var(--bg);max-width:760px;margin:32px auto;padding:0 20px}
h1{font-size:26px;line-height:1.25;margin:0 0 12px}h2{font-size:18px;margin:26px 0 8px}p{margin:8px 0}
table{border-collapse:collapse;width:100%;margin:12px 0;font-variant-numeric:tabular-nums}.wide{overflow-x:auto}
th,td{text-align:left;padding:6px 10px;border-bottom:1px solid var(--line);vertical-align:top}th{color:var(--soft);font-weight:600;font-size:14px}
.r{text-align:right;white-space:nowrap}ul,ol{padding-left:22px;margin:8px 0}li{margin:4px 0}code{background:var(--tint);padding:1px 5px;border-radius:4px;font-size:.92em}
@media print{body{margin:0 auto;font-size:13px}}"""


def to_html(md):
    """The small part of Markdown these reports use, as one self-contained page."""
    def inline(s):
        s = html.escape(s, quote=False)
        s = re.sub(r"`([^`]+)`", r"<code>\1</code>", s)
        return re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", s)

    out, mode, right, title = [], None, [], "Usage report"

    def close():
        nonlocal mode
        if mode:
            out.append({"ul": "</ul>", "ol": "</ol>", "table": "</tbody></table></div>"}[mode])
        mode = None

    for line in md.splitlines():
        if line.startswith("|"):
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            if all(re.match(r"^:?-+:?$", c) for c in cells):
                right = [c.endswith(":") for c in cells]
                head = out.pop()
                out.append('<div class="wide"><table><thead><tr>' + "".join("<th%s>%s</th>" % (' class="r"' if r else "", inline(c)) for c, r in zip(head, right)) + "</tr></thead><tbody>")
                mode = "table"
            elif mode == "table":
                out.append("<tr>" + "".join("<td%s>%s</td>" % (' class="r"' if r else "", inline(c)) for c, r in zip(cells, right)) + "</tr>")
            else:
                close()
                out.append(cells)
            continue
        kind = "ul" if line.startswith("- ") else "ol" if re.match(r"\d+\. ", line) else None
        if kind:
            if mode != kind:
                close()
                out.append("<%s>" % kind)
                mode = kind
            out.append("<li>%s</li>" % inline(line.split(" ", 1)[1]))
            continue
        close()
        m = re.match(r"(#+) (.*)", line)
        if m:
            title = m.group(2) if len(m.group(1)) == 1 else title
            out.append("<h%d>%s</h%d>" % (len(m.group(1)), inline(m.group(2)), len(m.group(1))))
        elif line.strip():
            out.append("<p>%s</p>" % inline(line))
    close()
    return '<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>%s</title><style>%s</style></head><body>\n%s\n</body></html>\n' % (
        html.escape(title), CSS, "\n".join(out))


def save_report(name, md):
    folder = home_dir() / "reports"
    folder.mkdir(exist_ok=True)
    write_text(folder / (name + ".md"), md)
    write_text(folder / (name + ".html"), to_html(md))
    return folder / (name + ".md")


# --------------------------------------------------------------------------------------------- the long audit
def audit_report(L, days, github):
    b = dt.date.today()
    a = b - dt.timedelta(days=days - 1)
    first = None if L.one("SELECT 1 FROM msg WHERE day<? LIMIT 1", (dnum(a),)) else L.one("SELECT min(day) FROM msg")  # older records prove that a quiet start was quiet
    d0, d1 = dnum(a), dnum(b)
    M = measure(L, d0, d1)
    T = M["all"]
    covered = (b - max(a, ddate(first) if first else a)).days + 1
    month = 30.4 / covered
    out = ["# Claude Code audit, %s" % span(a, b), "",
           "**About %s of usage at API prices in %s, or %s a month at this pace.** This is an estimate from token counts, not what you paid on a plan." % (
               money(T.usd), many(covered, "day"), money(T.usd * month)), ""]
    if covered < days:
        out += ["The earliest record on this computer in this period is from %s." % span(ddate(first), ddate(first)), ""]

    def section(title, key, names=lambda k: k, top=12):
        rows = sorted(totals(L, d0, d1, key).items(), key=lambda kv: -kv[1].usd)
        body = [[names(k), money(s.usd), pct(s.usd, T.usd), big(s.tokens), "{:,}".format(s.calls)] for k, s in rows[:top]]
        if len(rows) > top:
            rest = Sum()
            for _, s in rows[top:]:
                rest.merge(s)
            body.append(["%d others" % (len(rows) - top), money(rest.usd), pct(rest.usd, T.usd), big(rest.tokens), "{:,}".format(rest.calls)])
        return ["### " + title, ""] + table([title.replace("By ", "").capitalize(), "API-equivalent", "Share", "Tokens", "Calls"], body, (1, 2, 3, 4)) + [""]

    out += ["## Where the tokens go", ""] + section("By project", "p.project") + section("By model", "mo.s", nice_model) + section("By part", "t.kind", lambda k: KIND[k])
    out += section("By effort", "ef.s", lambda k: k or "not recorded") + section("By app", "s.entry", lambda k: k or "not recorded", 6)
    kinds = [("Writing context to the cache", T.d_write), ("Re-reading context from the cache", T.d_read), ("Thinking", T.d_think), ("Written output", T.d_out - T.d_think), ("New input", T.d_in)]
    out += ["### By what the money buys", ""] + table(["", "API-equivalent", "Share"], [[n, money(v), pct(v, T.usd)] for n, v in sorted(kinds, key=lambda x: -x[1])], (1, 2)) + [""]
    per = totals(L, d0, d1, "m.day", "t.kind")
    rows = []
    for i in range(days):
        n = dnum(a + dt.timedelta(days=i))
        m, g = per.get((n, 0), Sum()), Sum().merge(per.get((n, 1), Sum())).merge(per.get((n, 2), Sum()))
        if m.calls or g.calls:
            rows.append([(a + dt.timedelta(days=i)).strftime("%a %d %b"), money(m.usd + g.usd), money(m.usd), money(g.usd), big(m.tokens + g.tokens)])
    out += ["### By day", ""] + table(["Day", "API-equivalent", "Main", "Agents", "Tokens"], rows, (1, 2, 3, 4)) + [""]

    names = {k: v for k, v in L.q("SELECT key, title FROM session")}
    miss = lambda k, w: M["miss"].get((k, w), [0.0, 0, 0])  # noqa: E731
    st, sa = M["start"].get(0, [0, 0, 0.0]), M["start"].get(1, [0, 0, 0.0])
    small = sum(x[0] for x in M["small_jobs"])
    waste = [  # what, dollars (None: cannot be priced), how many, evidence
        ["Agents' cache expired while they waited (over 5 minutes)", miss(1, 1)[0], miss(1, 1)[2], "%s, %s tokens written again" % (many(miss(1, 1)[2], "time"), big(miss(1, 1)[1]))],
        ["Main conversation's cache expired", miss(0, 1)[0], miss(0, 1)[2], "%s, %s tokens" % (many(miss(0, 1)[2], "time"), big(miss(0, 1)[1]))],
        ["Cache rebuilt for another reason", sum(miss(k, w)[0] for k in (0, 1) for w in (2, 3, 4)), sum(miss(k, w)[2] for k in (0, 1) for w in (2, 3, 4)),
         ", ".join("%s %s" % (WHY[w], many(miss(0, w)[2] + miss(1, w)[2], "time")) for w in (2, 3, 4) if miss(0, w)[2] + miss(1, w)[2])],
        ["Conversations with %d or more calls" % MANY_CALLS, None, M["longest"][0], "%s; the longest had %s calls" % (many(M["longest"][0], "conversation"), "{:,}".format(M["longest"][1] or 0))],
        ["Very long context", M["long"][0], M["long"][1], "%s re-read over %dk tokens; the part above that" % (many(M["long"][1], "call"), LONG_CTX // 1000)],
        ["Loaded before any work, main", st[2], st[0], "%s, %s tokens each on average" % (many(st[0], "conversation"), big(st[1] / st[0]) if st[0] else "0")],
        ["Loaded before any work, agents", sa[2], sa[0], "%s, %s tokens each on average" % (many(sa[0], "agent"), big(sa[1] / sa[0]) if sa[0] else "0")],
        ["xhigh or max effort on simple prompts", M["simple"][0], M["simple"][1], "%d of %s; thinking only" % (M["simple"][1], many(M["turns"], "prompt"))],
        ["Thinking at xhigh or max, all work", M["think_high"], M["think_high"], pct(M["think_high"], T.usd) + " of the period"],
        ["Many agents on a small change", small, len(M["small_jobs"]), "%s with 4+ agents, 1–2 files and under 100 lines changed" % many(len(M["small_jobs"]), "session")],
        ["Many agents and no file changed", sum(x[0] for x in M["no_edits"]), len(M["no_edits"]), "%s with 4+ agents: research, planning or review, so not always waste" % many(len(M["no_edits"]), "session")],
        ["Read-only agents on Opus or dearer", M["readonly"][1], M["readonly"][2], "%s; extra cost compared with Sonnet 5.6" % many(M["readonly"][2], "agent")],
        ["Very large tool output (rough)", M["bigout"][0], M["bigout"][1], "%s over %dk characters; most from %s" % (many(M["bigout"][1], "result"), BIG_OUTPUT // 1000, ", ".join(k for k, _ in M["bigout_by"].most_common(3)))],
        ["Same file or search again, nothing run in between (rough)", M["again"][0], M["again"][1], many(M["again"][1], "time")],
        ["Same file or search again after other work (rough)", M["later"][0], M["later"][1], "%s; often needed, because something may have changed" % many(M["later"][1], "time")],
        ["Same file read by several agents in a session (rough)", M["shared"][0], M["shared"][1], many(M["shared"][1], "extra read")],
        ["Prompts you interrupted", M["stopped"][1], M["stopped"][0], "%s; output only" % many(M["stopped"][0], "prompt")],
        ["Work discarded with git", None, M["discards"][0], "%s in %s" % (many(M["discards"][0], "reset, restore or revert command"), many(M["discards"][1], "session"))]]
    out += ["## Waste", "", "These overlap, so do not add them up. Each figure is what was measured, not what you would save.", ""]
    out += table(["What", "API-equivalent", "Evidence"], [[w, "–" if usd is None else money(usd), ev] for w, usd, n, ev in waste if n], (1,)) + [""]
    if any(not n for _, _, n, _ in waste):
        out += ["Not found in this period: " + "; ".join(w[0].lower() + w[1:] for w, _, n, _ in waste if not n) + ".", ""]
    if M["files"]:
        out += ["Files read most often within one session: " + "; ".join("`%s` in %s, %d times by %s" % (f, p, n, many(th, "agent or conversation", "agents or conversations")) for f, p, n, th, _ in M["files"]) + ".", ""]
    if M["rewrites"]:
        out += ["Files written from scratch most often within one session: " + "; ".join("`%s` in %s, %d times" % (f, p, n) for f, p, n, _ in M["rewrites"]) + ".", ""]
    if M["small_jobs"]:
        out += ["Largest small jobs with many agents: " + "; ".join("%s, %s (%d agents, %s)" % (names.get(k) or "untitled", money(c), n, many(f, "file")) for c, n, f, _, k in M["small_jobs"][:4]) + ".", ""]
    if M["hits"]:
        out += ["Plan limits hit: " + ", ".join("%s limit on %s" % (k, many(n, "day")) for k, n in sorted(M["hits"].items())) + ".", ""]

    out += ["## Which work paid off", "", "GitHub: %s. “Exact” means the session opened it, merged it or is linked to it. “Likely” means the same branch. “Possible” means it only happened within a day." % github, ""]
    res = session_results(L, d0, d1)
    out += table(["Session", "Cost", "Agents", "Changed", "Result", "Match"], [
        ["%s (%s, %s)" % (r["title"] or "untitled " + r["sid"][:8], r["project"], span(r["day"], r["end"])), money(r["sum"].usd), r["agents"],
         "%s, %s" % (many(r["files"], "file"), many(r["lines"], "line")) if r["files"] else "–", r["found"], r["sure"]] for r in res], (1, 2)) + [""]
    if res:
        spent = sum(r["sum"].usd for r in res)
        lost = sum(r["sum"].usd for r in res if r["sure"] == "none")
        out += ["These %d sessions are %s of the period. No result could be shown for %s of their cost." % (len(res), pct(spent, T.usd), pct(lost, spent)), ""]

    out += ["## Changes worth making", "", "Ranked by expected saving a month at this pace, at API prices. They overlap, so do not add them up.", ""]
    for i, t in enumerate(ideas(M)[:5], 1):
        out += ["### %d. %s: about %s a month" % (i, t["title"], money(t["saving"] * month)), "", "- Why: " + t["why"], "- What you might lose: " + t["lose"], "- How: " + t["how"], ""]
    weeks = defaultdict(Sum)
    for d, s in totals(L, d0, d1, "m.day").items():
        weeks[week_name(ddate(d))].merge(s)
    out += ["## Against a budget", "", "By week, API-equivalent: " + ", ".join("%s %s" % (w, money(s.usd)) for w, s in sorted(weeks.items())) + ".", ""]
    cx = codex_totals(L, d0, d1)
    out += ["## Codex", ""]
    if cx:
        out += table(["Model", "Calls", "Input", "Cached", "Output", "API-equivalent"], [[k, "{:,}".format(o[0]), big(o[1] + o[3]), big(o[2]), big(o[4]), money(o[6]) if not o[7] else "no price"]
                                                                                        for k, o in sorted(cx.items(), key=lambda kv: -kv[1][6])], (1, 2, 3, 4, 5)) + [""]
        lim = L.q("SELECT minutes, max(used), max(plan) FROM codex_limit WHERE day BETWEEN ? AND ? GROUP BY 1 ORDER BY 1", (d0, d1))
        if lim:
            out += ["Highest use of a plan window: " + ", ".join("%.0f%% of the %s window" % (u, window(m)) for m, u, _ in lim) + (" (plan: %s)." % lim[0][2] if lim[0][2] else "."), ""]
    else:
        out += ["No Codex usage was found for this period.", ""]
    out += ["## What this leaves out", ""] + blind_spots(L, M, github)
    out += ["- What a session was worth. Research, reviews and learning show up as “no result”.", "", "Claude prices from Anthropic's pricing page, Codex prices from LiteLLM's public list, both read %s." % PRICES_READ]
    return "\n".join(out) + "\n"


# --------------------------------------------------------------------------------------------- ccusage and VibeLog
def compare(L, days):
    """Count the live folders three ways, then hold those next to what ccusage and VibeLog say. Finished days only: a running session keeps adding."""
    b = dt.date.today() - dt.timedelta(days=1)
    a = b - dt.timedelta(days=days - 1)
    since = dt.datetime.combine(a, dt.time()).timestamp()
    d0, d1 = dnum(a), dnum(b)
    ours, first_copy, cc = {}, {}, {}
    forks = 0
    for tool, label, root in sources():
        if tool != "claude" or label != "live":
            continue
        for rel, size, mtime in walk(root)[0]:
            if mtime / 1e9 < since or not rel.endswith(".jsonl"):
                continue
            with open(os.path.join(root, rel), "rb", 1 << 20) as f:
                for raw in f:
                    if b'"assistant"' not in raw:
                        continue
                    try:
                        d = json.loads(raw)
                    except ValueError:
                        continue
                    m = d.get("message") if isinstance(d, dict) and d.get("type") == "assistant" else None
                    if not isinstance(m, dict) or not isinstance(m.get("usage"), dict):
                        continue
                    ms = iso_ms(d.get("timestamp"))
                    if not d0 <= day_of(ms) <= d1:
                        continue
                    f7 = usage_fields(m["usage"])
                    n = sum(f7[:5])
                    adv = sum(sum(usage_fields(i)[:5]) for i in m["usage"].get("iterations") or [] if isinstance(i, dict) and i.get("type") == "advisor_message")
                    mid, req = m.get("id") or d.get("uuid"), d.get("requestId")
                    old = ours.get(mid)
                    ours[mid] = (day_of(ms), fuller(old[1], f7) if old else f7, max(adv, old[2] if old else 0))
                    first_copy.setdefault((mid, req), (day_of(ms), n))
                    if isinstance(d.get("forkedFrom"), dict) and d["forkedFrom"].get("sessionId"):
                        forks += 1
                    else:
                        rank = (0 if d.get("isSidechain") else 1, n + adv)
                        if (mid, req) not in cc or rank > cc[(mid, req)][1]:
                            cc[(mid, req)] = (day_of(ms), rank)

    def by_day(pairs):
        out = Counter()
        for day, n in pairs:
            out[day] += n
        return out

    mine = by_day((d, sum(f[:5]) + adv) for d, f, adv in ours.values())
    vrule = by_day(first_copy.values())
    crule = by_day((d, r[1]) for d, r in cc.values())
    ledger = Counter({d: s.tokens for d, s in totals(L, d0, d1, "m.day").items()})
    tz = local_zone()
    got_cc, cc_note = run_ccusage(a, b, tz)
    got_vl, vl_note = run_vibelog()
    rows = []
    for i in range(days):
        n = dnum(a + dt.timedelta(days=i))
        rows.append([(a + dt.timedelta(days=i)).strftime("%a %d %b")] + ["{:,}".format(x) if x is not None else "–" for x in (
            ledger[n], mine[n], got_cc.get(n, 0) if got_cc is not None else None, got_vl.get(n, 0) if got_vl is not None else None)])
    tot = [sum(ledger.values()), sum(mine.values()), sum(v for k, v in got_cc.items() if d0 <= k <= d1) if got_cc is not None else None,
           sum(v for k, v in got_vl.items() if d0 <= k <= d1) if got_vl is not None else None]
    rows.append(["**Total**"] + ["**{:,}**".format(x) if x is not None else "–" for x in tot])
    out = ["# Token counts compared, %s" % span(a, b), "", "All kinds of tokens added together (input, output, cache writes, cache reads). Days are in %s." % (tz or "local time"), ""]
    out += table(["Day", "This audit", "Live WSL folder only", "ccusage", "VibeLog"], rows, (1, 2, 3, 4)) + [""]
    c2, v2 = sum(crule.values()), sum(vrule.values())
    if len({x for x in tot if x is not None} | {c2, v2}) == 1:
        out += ["All of these counts agree.", ""]
    else:
        out += ["## Why they differ", ""]
        parts = [
            (tot[0] - tot[1], "This audit also counts the Windows folder, the archive, and transcripts that have since been deleted: %s tokens."),
            (c2 - tot[1], "ccusage's own rules, applied here to the same files: %s tokens. It skips copied lines in forked sessions" + " ({:,} lines here).".format(forks)),
            (v2 - tot[1], "VibeLog's own rules, applied here to the same files: %s tokens. It keeps the first copy of each reply, which can be half written, and leaves out advisor calls."),
            (tot[2] - c2 if tot[2] is not None else 0, "What ccusage printed, compared with its own rules as applied here: %s tokens. This part is not explained."),
            (tot[3] - v2 if tot[3] is not None else 0, "What VibeLog counted, compared with its own rules as applied here: %s tokens. This part is not explained.")]
        out += ["- " + text % "{:+,}".format(n) for n, text in parts if n] + [""]
    out += ["ccusage: " + cc_note, "", "VibeLog: " + vl_note]
    return "\n".join(out) + "\n"


def local_zone():
    try:
        p = os.path.realpath("/etc/localtime")
        return p.split("/zoneinfo/")[1] if "/zoneinfo/" in p else os.environ.get("TZ") or Path("/etc/timezone").read_text().strip()
    except (OSError, IndexError):
        return os.environ.get("TZ") or ""


def run_ccusage(a, b, tz):
    if not shutil.which("ccusage"):
        return None, "not found on the PATH."
    ver = (run_out(["ccusage", "--version"], 60) or "?").strip().replace("ccusage ", "")[:40]
    extra = ["--json", "--offline", "--since", a.strftime("%Y%m%d"), "--until", b.strftime("%Y%m%d")] + (["--timezone", tz] if tz else [])
    for cmd in (["ccusage", "claude", "daily"], ["ccusage", "daily"]):
        out = run_out(cmd + extra, 900)
        try:
            d = json.loads(out) if out else None
        except ValueError:
            d = None
        if isinstance(d, dict) and isinstance(d.get("daily"), list):
            days = Counter()
            for r in d["daily"]:
                day = str(r.get("date") or r.get("period") or "").replace("-", "")[:8]
                if day.isdigit():
                    days[int(day)] += num(r.get("totalTokens"))
            note = "version %s, `%s`." % (ver, " ".join(cmd))
            return days, note + (" This form also counts other tools such as Codex." if len(cmd) == 2 else "")
    return None, "version %s did not return daily JSON." % ver


def run_vibelog():
    exe, node = shutil.which("vibe"), shutil.which("node")
    folder = config().get("vibelog_folder")
    if not folder and exe:
        folder = str(Path(os.path.realpath(exe)).parent.parent)
    folder = folder and local_path(folder)
    if not folder or not (Path(folder) / "src" / "usage.ts").is_file():
        return None, "its folder was not found. Put its path in config.json as \"vibelog_folder\"."
    if not node:
        return None, "node was not found."
    code = "const m=await import(process.argv[1]); console.log(JSON.stringify(await m.dailyUsageMap()))"
    out = run_out([node, "--experimental-transform-types", "--no-warnings", "--input-type=module", "-e", code, (Path(folder) / "src" / "usage.ts").as_uri()], 1800)
    try:
        d = json.loads((out or "").strip().splitlines()[-1])
        days = Counter({int(k.replace("-", "")): num(v.get("tokens")) for k, v in d.items()})
    except (ValueError, IndexError, AttributeError):
        return None, "its counter did not run."
    rev = run_out(["git", "-c", "safe.directory=*", "-C", folder, "log", "-1", "--format=%h, %cs"], 20)
    return days, "its own counter (dailyUsageMap), installed version %s." % (rev or "?").strip()


# --------------------------------------------------------------------------------------------- doctor
def doctor(L):
    out = ["# Doctor", "", "Python %s, time zone %s, data in %s" % (sys.version.split()[0], local_zone() or "local", home_dir()), ""]
    rows = []
    for tool, label, root in all_sources(L):
        files, other = walk(root)
        times = [f[2] for f in files]
        rows.append([tool, label, root, "{:,}".format(len(files)), "%.2f" % (sum(f[1] for f in files) / 1e9),
                     dt.date.fromtimestamp(min(times) / 1e9).isoformat() if times else "–", ", ".join("%s ×%d" % kv for kv in other.most_common(4)) or "–"])
    out += table(["Tool", "Kind", "Folder", "Files", "GB", "Oldest", "Not read"], rows, (3, 4)) if rows else ["No transcripts found."]
    out += ["", "In the ledger: {:,} messages, {:,} sessions, {:,} Codex events, from {} to {}.".format(
        L.one("SELECT count(*) FROM msg"), L.one("SELECT count(*) FROM session"), L.one("SELECT count(*) FROM codex WHERE copy<>1"), L.one("SELECT min(day) FROM msg"), L.one("SELECT max(day) FROM msg"))]
    bad = L.q("SELECT label, rel, error FROM file WHERE error<>'' LIMIT 20")
    out += ["", "Files not read in full: %s" % ("; ".join("%s %s (%s)" % r for r in bad) or "none")]
    out += ["", "Damaged lines skipped: {:,} of {:,}".format(int(L.one("SELECT total(bad) FROM file")), int(L.one("SELECT total(lines) FROM file")))]
    want = ("cleanupPeriodDays", "desktopSessionCleanupPeriodDays", "effortLevel", "ultracode", "model", "promptCacheTtl", "subagentPromptCacheTtl", "modelSettings")
    for label, p in [("WSL", Path.home() / ".claude" / "settings.json")] + [("Windows " + u.name, u / ".claude" / "settings.json") for u in windows_users()]:
        try:
            s = json.loads(p.read_text("utf-8-sig"))
            seen = {k: s[k] for k in want if k in s}
            if isinstance(seen.get("modelSettings"), dict):
                seen["modelSettings"] = {k: v.get("effortLevel", v.get("effort")) for k, v in seen["modelSettings"].items() if isinstance(v, dict)}
            out.append("- Settings, %s: %s" % (label, json.dumps(seen)))
        except (OSError, ValueError, AttributeError):
            pass
    for u in windows_users():  # Cowork keeps its own transcripts; they are not Claude Code, so they are only mentioned
        for p in list(u.glob("AppData/Roaming/Claude/local-agent-mode-sessions")) + list(u.glob("AppData/Local/Packages/Claude_*/LocalCache/Roaming/Claude/local-agent-mode-sessions")):
            out.append("- found but not counted: Cowork sessions in %s" % p)
    for exe in ("ccusage", "vibe", "node", "gh", "git", "zstd"):
        out.append("- %s: %s" % (exe, shutil.which(exe) or "not found"))
    out.append("- last runs: " + ("; ".join("%s %s by %s: %s" % (t[:16], c, "the schedule" if h == "schedule" else "hand", n if ok else "FAILED, " + n) for t, c, h, ok, n in L.q(
        "SELECT started, command, how, ok, note FROM run WHERE ended IS NOT NULL ORDER BY id DESC LIMIT 5")) or "none"))
    out.append("- free space: %.0f GB" % (shutil.disk_usage(str(home_dir())).free / 1e9))
    return "\n".join(out) + "\n"


# --------------------------------------------------------------------------------------------- Windows schedule
TASK = "Claude usage audit"
PS1 = r"""# %(task)s: its Windows Task Scheduler entry. Written by usage_audit.py. Safe to read; remove with: usage_audit.py schedule off
param([ValidateSet('on','test','settle','status','off')][string]$Do = 'status')
$ErrorActionPreference = 'Stop'
$Name = '%(task)s'
if ($Do -eq 'on' -or $Do -eq 'test' -or $Do -eq 'settle') {
  $Daily = New-ScheduledTaskTrigger -Daily -At '%(at)s'
}
if ($Do -eq 'on') {
  $Action = New-ScheduledTaskAction -Execute '%(exe)s' -Argument '%(args)s'
  $Rules  = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Hours 2)
  $Me     = New-ScheduledTaskPrincipal -UserId ([Security.Principal.WindowsIdentity]::GetCurrent().Name) -LogonType Interactive -RunLevel Limited
  Register-ScheduledTask -TaskName $Name -Action $Action -Trigger $Daily -Settings $Rules -Principal $Me -Force -Description 'Weekly token report. Runs a local script, no AI model.' | Out-Null
}
if ($Do -eq 'test') {
  $Soon = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(2)
  Set-ScheduledTask -TaskName $Name -Trigger @($Daily, $Soon) | Out-Null
}
if ($Do -eq 'settle') { Set-ScheduledTask -TaskName $Name -Trigger $Daily | Out-Null }
if ($Do -eq 'off') { Unregister-ScheduledTask -TaskName $Name -Confirm:$false }
$Task = Get-ScheduledTask -TaskName $Name -ErrorAction SilentlyContinue
if ($Task) {
  $Info = $Task | Get-ScheduledTaskInfo
  @{ state = "$($Task.State)"; last = "$($Info.LastRunTime)"; result = $Info.LastTaskResult; next = "$($Info.NextRunTime)"; missed = $Info.NumberOfMissedRuns } | ConvertTo-Json -Compress
} else { '{"state":"not installed"}' }
"""


def windows_home(always=False):
    """The Windows folder for copies. None when there is none, or when config.json turns copies off."""
    p = config().get("windows_copy")
    if p is False and not always:
        return None
    if p and isinstance(p, str):
        folder = Path(local_path(p)).expanduser()
        if not folder.is_absolute():
            raise Trouble("\"windows_copy\" in config.json has to be a full path, such as C:/Users/you/usage-audit.")
        return folder
    users = [u for u in windows_users() if os.access(str(u), os.W_OK)]
    return users[0] / "usage-audit" if users else None


def win_path(p):
    m = re.match(r"^/mnt/([a-z])/(.*)$", str(p))
    return "%s:\\%s" % (m.group(1).upper(), m.group(2).replace("/", "\\")) if m else str(p)


def schedule_parts(at, opens):
    distro = os.environ.get("WSL_DISTRO_NAME") or ""
    py = "/usr/bin/python3" if os.access("/usr/bin/python3", os.X_OK) else sys.executable
    script = os.path.abspath(__file__)
    launcher = next((p for p in ("/mnt/c/Program Files/WSL/wslg.exe", "/mnt/c/Windows/System32/wslg.exe") if os.path.exists(p)), "")
    words = "weekly --scheduled" + (" --open" if opens else "")
    user = getpass.getuser()
    if launcher:  # wslg.exe is WSL's own launcher without a console window; it waits and passes the exit code on
        return {"task": TASK, "at": at, "exe": win_path(launcher), "args": '-d %s -u %s --shell-type none -- %s "%s" %s' % (distro, user, py, script, words)}, distro
    return {"task": TASK, "at": at, "exe": r"C:\Windows\System32\wsl.exe", "args": '-d %s -u %s --exec %s "%s" %s' % (distro, user, py, script, words)}, distro


def schedule_text(at, opens):
    parts, _ = schedule_parts(at, opens)
    copy = windows_home()
    return "\n".join([
        "The weekly schedule", "",
        "Where:        Windows Task Scheduler, one entry named \"%s\", under your own account, no admin rights." % TASK,
        "When:         a check every day at %s. It does the work only when a finished week has not been delivered yet," % at,
        "              so normally on Mondays. On other days it stops within seconds.",
        "PC was off:   Windows runs the missed check about 10 minutes after the PC is back on. If you were not signed in",
        "              at that moment Windows skips it, and the next day's check does the week instead.",
        "What it runs: %s %s" % (parts["exe"], parts["args"]),
        "              No AI model. Low priority. " + ("No window." if "wslg" in parts["exe"] else "A console window shows while it runs, because WSL's windowless launcher was not found."),
        "Limits:       stops itself after 2 hours, never runs twice at once, also runs on battery.",
        "It writes:    %s%s" % (home_dir(), " and a copy in " + win_path(copy) if copy else ". No copy on the Windows side."),
        "It opens:     " + ("the new report in your browser, once a week. Add --no-open if you do not want that." if opens and copy else "nothing."),
        "It sends:     nothing, except asking GitHub for merged pull requests and releases through your own gh sign-in.",
        "To remove:    python3 %s schedule off" % os.path.abspath(__file__)])


def powershell(do, at, opens):
    folder = windows_home(always=True)
    if not folder:
        raise Trouble("No Windows user folder with Claude or Codex data was found under /mnt/c/Users. Run this inside WSL.")
    folder.mkdir(parents=True, exist_ok=True)
    parts, distro = schedule_parts(at, opens)
    if not distro:
        raise Trouble("WSL_DISTRO_NAME is not set. Run this in a normal WSL terminal.")
    ps1 = folder / "schedule.ps1"
    with open(str(ps1), "w", encoding="utf-8-sig", newline="\r\n") as f:
        f.write(PS1 % {k: v.replace("'", "''") for k, v in parts.items()})
    exe = "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe"
    r = subprocess.run([exe if os.path.exists(exe) else "powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", win_path(ps1), "-Do", do],
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, timeout=120)
    text = r.stdout.decode("utf-8", "replace").strip()
    if r.returncode:
        raise Trouble("Windows refused: " + (r.stderr.decode("utf-8", "replace").strip()[:600] or text[:600]))
    return json.loads(text.splitlines()[-1])


def schedule(L, a):
    saved = json.loads(L.get("schedule", "{}"))  # what was turned on, so that a later test or status keeps the time you chose
    asks = a.do in ("show", "on")
    at = (a.at if asks else None) or saved.get("at") or "09:10"
    opens = a.opens if asks and a.opens is not None else saved.get("open", True)
    if a.do == "show" or (a.do == "on" and not a.yes):
        print(schedule_text(at, opens))
        if a.do == "show":
            return 0
        print("\nNothing has been turned on. To turn it on, run the same command with: schedule on --yes")
        return 2
    if a.do == "test" and powershell("status", at, opens)["state"] == "not installed":
        raise Trouble("The schedule is not turned on yet, so there is nothing to test. First: schedule on --yes")
    if a.do in ("on", "status", "off"):
        s = powershell(a.do, at, opens)
        if a.do == "on":
            L.put("schedule", json.dumps({"at": at, "open": opens}))
            if windows_home():
                L.put("windows", str(windows_home()))  # from now on a missing Windows drive is a failure
            L.con.commit()
        print("%s: %s. Last run %s, result %s. Next run %s." % (TASK, s["state"], s.get("last", "–"), s.get("result", "–"), s.get("next", "–")) if "last" in s else "%s: %s." % (TASK, s["state"]))
        return 0
    # test: let Windows start the job by itself in two minutes, then show the proof
    before = L.one("SELECT max(id) FROM run WHERE how='schedule'") or 0
    proof = lambda: L.q("SELECT started, ended, ok, note FROM run WHERE how='schedule' AND id>? AND ended IS NOT NULL ORDER BY id DESC LIMIT 1", (before,))  # noqa: E731
    powershell("test", at, opens)
    flag = home_dir() / "make-report-now"
    flag.write_text("The next scheduled run writes the latest report again, then deletes this file.\n")
    print("Windows will start the job by itself in about two minutes. Waiting...", flush=True)
    try:
        for i in range(1, 121):
            time.sleep(15)
            if proof() or (i > 16 and i % 4 == 0 and powershell("status", at, opens)["state"] != "Running"):
                break
        time.sleep(5)
    finally:
        s = powershell("settle", at, opens)
    row, said = proof(), "Task Scheduler says: last run %s, result %s (0 is success). Next check %s." % (s.get("last"), s.get("result"), s.get("next"))
    if not row and s.get("state") == "Running":  # the job deletes the flag itself
        print("The job is still running after half an hour, which can happen when it has a lot to read. %s\nLook again later with: schedule status" % said)
        return 4
    if not row:
        if flag.exists():
            flag.unlink()
        print("The job did not report back, so this test FAILED. %s\nThe script's own log is %s" % (said, home_dir() / "log.txt"))
        return 1
    print("Started by Windows at %s, finished at %s, %s: %s\n%s" % (row[0][0], row[0][1], "worked" if row[0][2] else "FAILED", row[0][3], said))
    return 0 if row[0][2] and s.get("result") == 0 else 1


# --------------------------------------------------------------------------------------------- commands
def copy_to_windows(L, pages=(), latest=False):
    """Copies for the Windows side, one by one, so that a file held open in Excel does not stop the others. Returns (folder, what failed)."""
    folder, failed, arrived = windows_home(), [], []
    if not folder:
        return None, failed

    def put(src, name, write=shutil.copyfile):
        tmp = folder / (name + ".tmp")
        try:
            folder.mkdir(parents=True, exist_ok=True)
            write(str(src), str(tmp))
            os.replace(str(tmp), str(folder / name))  # an earlier copy stays as it is until the new one is complete
            arrived.append(name)
        except OSError as e:
            failed.append("%s (%s)" % (name, type(e).__name__))
            try:
                tmp.unlink()
            except OSError:
                pass

    def pack(src, dst):
        with open(src, "rb") as f, gzip.open(dst, "wb", 6) as g:
            shutil.copyfileobj(f, g, 1 << 20)

    pages = [p.with_suffix(".html") for p in pages]
    for p in pages:
        put(p, p.name)
    if pages and latest:
        put(pages[-1], "latest.html")
    for n in ("weekly_totals.csv", "daily_totals.csv"):
        if (home_dir() / n).exists():
            put(home_dir() / n, n)
    tmp = home_dir() / "ledger-copy.tmp"
    L.con.commit()  # a backup would wait forever for a write of our own that is still open
    try:  # a consistent copy, even while the ledger is in use
        dst = sqlite3.connect(str(tmp))
        try:
            L.con.backup(dst)
        finally:
            dst.close()
        put(tmp, "ledger.sqlite.gz", pack)
    except (OSError, sqlite3.Error) as e:
        failed.append("ledger.sqlite.gz (%s)" % type(e).__name__)
    if tmp.exists():
        tmp.unlink()
    if arrived:
        L.put("windows", str(folder))
        L.con.commit()
    if failed:
        log("not copied to Windows: " + ", ".join(failed))
    return folder, failed


def log(said):
    p = home_dir() / "log.txt"
    p.parent.mkdir(parents=True, exist_ok=True)
    old = p.read_text("utf-8").splitlines()[-500:] if p.exists() else []
    write_text(p, "\n".join(old + [dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S ") + said]) + "\n")


CATCH_UP = 26  # weeks


def weeks_due(L):
    """Finished weeks that have not been delivered, oldest first, starting with the week this job first looked at."""
    tomorrow = (dt.datetime.now() + dt.timedelta(days=1)).isoformat(timespec="seconds")
    L.con.execute("DELETE FROM done WHERE at>?", (tomorrow,))  # written while the clock was ahead, so before those weeks were over
    done, week, due = {w for w, in L.q("SELECT week FROM done")}, last_full_week(), []
    start = min(L.get("first_week") or min(done or [week]), week)
    L.put("first_week", start)
    L.con.commit()
    while week >= start:
        if week not in done:
            due.append(week)
        week = week_name(week_days(week)[0] - dt.timedelta(days=7))
    return due[::-1]


def weekly(L, a):
    how, flag = "schedule" if a.scheduled else "hand", home_dir() / "make-report-now"
    due = weeks_due(L)
    if a.scheduled and not due and not flag.exists():
        log("checked: nothing due")
        return "nothing due"
    if len(due) > CATCH_UP:
        log("not written: %s to %s, more than %d weeks ago. To get one: report --week %s" % (due[0], due[-CATCH_UP - 1], CATCH_UP, due[0]))
        due = due[-CATCH_UP:]
        L.put("first_week", due[0])
    snapshot(L, quiet=a.scheduled)
    due = due or [last_full_week()]
    first, last = week_days(due[0])[0] - dt.timedelta(days=7), week_days(due[-1])[1]
    github = "not checked" if a.no_github else ask_github(L, busy_repos(L, dnum(first), dnum(last)), int(time.mktime(first.timetuple()) * 1000))
    pages = [save_report(week, weekly_report(L, week, how, github)) for week in due]
    folder, failed = copy_to_windows(L, pages, latest=True)
    if not a.scheduled:
        print(pages[-1].read_text("utf-8"))
        print("Saved: %s" % pages[-1])
    # A week is only done when its page is where you read it. Otherwise the next daily check tries again.
    lost = not folder and L.get("windows") and config().get("windows_copy") is not False
    if lost or any(".html" in x for x in failed):
        raise Trouble("Report %s was written in %s, but %s. The next daily check tries again." % (
            ", ".join(due), home_dir(), "the Windows drive could not be reached" if lost else "its page could not be copied to Windows"))
    if folder and not a.scheduled:
        print("Windows copy: " + win_path(folder / "latest.html"))
    L.con.executemany("INSERT OR REPLACE INTO done VALUES(?,?)", [(w, dt.datetime.now().isoformat(timespec="seconds")) for w in due])
    L.con.commit()
    if flag.exists():
        flag.unlink()
    note = "report %s written%s" % (", ".join(due), " and copied to Windows" if folder else "")
    log(note)
    if a.open and folder:
        explorer = "/mnt/c/Windows/explorer.exe"  # wait for it: WSL may close as soon as this script ends
        run_out([explorer if os.path.exists(explorer) else "explorer.exe", win_path(folder / "latest.html")], 30)
    return note


def week_text(v):
    if not re.fullmatch(r"20\d\d-W\d\d", v) or week_name(week_days(v)[0]) != v:  # 2025 has no week 53
        raise argparse.ArgumentTypeError("write it like 2026-W51")
    return v


def time_text(v):
    if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", v):
        raise argparse.ArgumentTypeError("write it like 09:10")
    return v


def main():
    p = argparse.ArgumentParser(description="Weekly Claude Code and Codex token totals, with no model involved.", epilog="See the top of this file for what is read and kept.")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("snapshot", help="read the transcripts and save the totals permanently")
    w = sub.add_parser("weekly", help="snapshot, then the one-page report for the last finished week")
    w.add_argument("--scheduled", action="store_true", help="started by the schedule: quiet, and stop at once if nothing is due")
    w.add_argument("--open", action="store_true", help="open the new report in the Windows browser")
    r = sub.add_parser("report", help="write one week's report again from the saved totals")
    r.add_argument("--week", type=week_text, help="such as 2026-W51; default: the last finished week")
    au = sub.add_parser("audit", help="the long audit")
    o = sub.add_parser("outcomes", help="heavy sessions against merged pull requests and releases")
    c = sub.add_parser("compare", help="this count against ccusage and VibeLog")
    sub.add_parser("doctor", help="what was found and what could not be read")
    s = sub.add_parser("schedule", help="the Windows schedule")
    s.add_argument("do", choices=["show", "on", "test", "status", "off"])
    s.add_argument("--at", type=time_text, help="time of the daily check, default 09:10")
    s.add_argument("--open", dest="opens", action="store_true", default=None, help="open each new report in the browser (default)")
    s.add_argument("--no-open", dest="opens", action="store_false", help="do not open the browser")
    s.add_argument("--yes", action="store_true", help="really turn it on")
    for x, d in ((au, 30), (o, 30), (c, 7)):
        x.add_argument("--days", type=int, choices=range(1, 3661), metavar="N", default=d)
    for x in (w, r, au, o):
        x.add_argument("--no-github", action="store_true", help="do not ask GitHub")
    a = p.parse_args()
    os.environ["PATH"] = os.pathsep.join([os.environ.get("PATH", "/usr/bin:/bin"), str(Path.home() / ".local/bin"), "/usr/local/bin", "/home/linuxbrew/.linuxbrew/bin"])
    try:
        os.nice(10)
    except (OSError, AttributeError):
        pass
    try:
        L = Ledger()
    except Exception as e:
        log("FAILED %s: the ledger could not be opened (%s)" % (a.cmd, type(e).__name__))
        raise
    try:
        if a.cmd == "schedule":
            return schedule(L, a)
        with open(str(home_dir() / "lock"), "w") as lock:
            return locked(L, a, lock)
    except Trouble as e:
        print(e, file=sys.stderr)
        return 1
    finally:
        L.con.close()


def out_of_time(*_):
    raise OutOfTime("stopped after two hours")


def locked(L, a, lock):
    if getattr(a, "scheduled", False) and hasattr(signal, "SIGALRM"):
        signal.signal(signal.SIGALRM, out_of_time)
        signal.alarm(2 * 3600 - 300)
    if fcntl:
        try:
            fcntl.lockf(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)  # unlike flock, not handed on to the reading processes
        except OSError:
            log("skipped %s: another run holds the lock" % a.cmd)
            print("Another usage_audit.py is running. Try again when it has finished.", file=sys.stderr)
            return 3
    now = lambda: dt.datetime.now().isoformat(sep=" ", timespec="seconds")  # noqa: E731
    how = "schedule" if getattr(a, "scheduled", False) else "hand"
    for i, started, cmd in L.q("SELECT id, started, command FROM run WHERE ended IS NULL"):  # we hold the lock, so nobody is still working on these
        L.con.execute("UPDATE run SET ended=started, ok=0, note='killed or shut down before it finished' WHERE id=?", (i,))
        log("FAILED %s, started %s: killed or shut down before it finished" % (cmd, started))
    run = L.con.execute("INSERT INTO run(started, how, command) VALUES(?,?,?)", (now(), how, a.cmd)).lastrowid
    L.con.commit()
    ok, note = 0, "stopped"
    try:
        n, new = snapshot(L) if a.cmd in ("snapshot", "report", "audit", "outcomes", "compare") else (0, 0)  # weekly first looks whether a week is due
        if a.cmd == "snapshot":
            note = "%d files read, %d new messages" % (n, new)
            folder, failed = copy_to_windows(L)
            print("Saved in %s%s" % (home_dir(), "" if not folder else ". Not copied to Windows: " + ", ".join(failed) if failed else ", with a copy in " + win_path(folder)))
        elif a.cmd == "weekly":
            note = weekly(L, a)
        elif a.cmd == "report":
            week = a.week or last_full_week()
            x, y = week_days(week)
            github = "not checked" if a.no_github else ask_github(L, busy_repos(L, dnum(x - dt.timedelta(days=7)), dnum(y)), int(time.mktime((x - dt.timedelta(days=7)).timetuple()) * 1000))
            path = save_report(week if y < dt.date.today() else week + "-so-far", weekly_report(L, week, "hand", github))
            print(path.read_text("utf-8"))
            note = "report %s written" % week
        elif a.cmd in ("audit", "outcomes"):
            since = dt.date.today() - dt.timedelta(days=a.days - 1)
            github = "not checked" if a.no_github else ask_github(L, busy_repos(L, dnum(since), 99999999), int(time.mktime(since.timetuple()) * 1000), 180)
            if a.cmd == "audit":
                path = save_report("audit-%s" % dt.date.today().isoformat(), audit_report(L, a.days, github))
                print(path.read_text("utf-8"))
                copy_to_windows(L, [path])
                note = "audit written"
            else:
                rows = session_results(L, dnum(since), 99999999, 30)
                print("GitHub: %s\n" % github)
                print("\n".join(table(["Session", "Project", "Days", "Cost", "Agents", "Files", "Lines", "Result", "Match"], [
                    [r["title"] or r["sid"][:8], r["project"], span(r["day"], r["end"]), money(r["sum"].usd), r["agents"], r["files"], r["lines"], r["found"], r["sure"]] for r in rows], (3, 4, 5, 6))))
                note = "outcomes shown"
        elif a.cmd == "compare":
            path = save_report("compare-%s" % dt.date.today().isoformat(), compare(L, a.days))
            print(path.read_text("utf-8"))
            note = "comparison written"
        elif a.cmd == "doctor":
            print(doctor(L))
            note = "doctor"
        ok = 1
    except (Exception, OutOfTime) as e:
        note = str(e)[:300] if isinstance(e, Trouble) else "%s: %s" % (type(e).__name__, str(e)[:200])
        log("FAILED %s: %s" % (a.cmd, note))
        raise
    finally:
        L.con.execute("UPDATE run SET ended=?, ok=?, note=? WHERE id=?", (now(), ok, note, run))
        L.con.commit()
    return 0


if __name__ == "__main__":
    sys.exit(main())
