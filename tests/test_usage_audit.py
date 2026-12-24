"""Tests for usage_audit.py with made-up transcripts. Run: python3 -m unittest discover -s tests"""
import contextlib
import csv
import datetime as dt
import gzip
import importlib.util
import io
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
import zipfile
from pathlib import Path

SCRIPT = Path(os.environ.get("UA_SCRIPT") or Path(__file__).resolve().parent.parent / "usage_audit.py")
CANARY = "CANARY-do-not-keep-7391"
OPUS, SONNET, HAIKU = "claude-opus-5-6", "claude-sonnet-5-6", "claude-haiku-5-5"
opened = []
sys.addaudithook(lambda name, args: opened.append(str(args[0])) if name == "open" else None)


def load():
    spec = importlib.util.spec_from_file_location("usage_audit", str(SCRIPT))
    m = importlib.util.module_from_spec(spec)
    sys.modules["usage_audit"] = m
    spec.loader.exec_module(m)
    return m


def iso(t):
    return t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + "%03dZ" % (t.microsecond // 1000)


class Chat:
    """Builds one transcript, a line at a time."""

    def __init__(self, sid, start, cwd="/home/me/proj", model=OPUS, side=False, agent=None, branch="feature-x"):
        self.sid, self.t, self.cwd, self.model, self.side, self.agent, self.branch = sid, start, cwd, model, side, agent, branch
        self.lines, self.n = [], 0

    def wait(self, seconds):
        self.t += dt.timedelta(seconds=seconds)
        return self

    def base(self, kind):
        d = {"parentUuid": None, "isSidechain": self.side, "type": kind, "timestamp": iso(self.t), "cwd": self.cwd, "sessionId": self.sid,
             "gitBranch": self.branch, "version": "2.1.358", "entrypoint": "cli", "uuid": "u%d" % len(self.lines)}
        if self.agent:
            d["agentId"] = self.agent
        return d

    def raw(self, d):
        self.lines.append(d)
        return self

    def ask(self, text="please " + CANARY, **extra):
        self.wait(1)
        d = self.base("user")
        d.update(message={"role": "user", "content": text}, origin={"kind": "human"})
        d.update(extra)
        return self.raw(d)

    def reply(self, tin=10, w5=0, w1=0, cr=0, out=100, think=0, mid=None, model=None, tools=(), effort="max", copies=1, usage=None, secs=5, **extra):
        self.wait(secs)
        self.n += 1
        mid = mid or "msg_%s_%s_%d" % (self.sid, self.agent or "", self.n)
        u = {"input_tokens": tin, "cache_creation_input_tokens": w5 + w1, "cache_read_input_tokens": cr, "output_tokens": out,
             "cache_creation": {"ephemeral_5m_input_tokens": w5, "ephemeral_1h_input_tokens": w1}, "output_tokens_details": {"thinking_tokens": think}}
        u.update(usage or {})
        blocks = [{"type": "text", "text": "reply " + CANARY}] + [dict({"type": "tool_use"}, **t) for t in tools]
        for i in range(max(copies, len(blocks))):
            d = self.base("assistant")
            d.update(requestId="req_" + mid, effort=effort, message={"id": mid, "role": "assistant", "model": model or self.model, "content": [blocks[min(i, len(blocks) - 1)]], "usage": u})
            d.update(extra)
            self.raw(d)
        return self

    def tool(self, name, inp, result="output " + CANARY, tid=None, err=False, secs=2, **usage):
        tid = tid or "toolu_%s_%s_%d" % (self.sid, self.agent or "", len(self.lines))
        self.reply(tools=[{"id": tid, "name": name, "input": inp}], **usage)
        self.wait(secs)
        d = self.base("user")
        d["message"] = {"role": "user", "content": [{"type": "tool_result", "tool_use_id": tid, "content": result, "is_error": err}]}
        return self.raw(d)

    def limit(self, text="You've hit your weekly limit · resets Dec 27, 4am"):
        d = self.base("assistant")
        d.update(isApiErrorMessage=True, message={"id": "x", "model": "<synthetic>", "content": [{"type": "text", "text": text}], "usage": {"input_tokens": 0, "output_tokens": 0}})
        return self.raw(d)

    def text(self):
        return "".join(json.dumps(x) + "\n" for x in self.lines)

    def save(self, path, mtime=None):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(self.text(), "utf-8")
        t = (mtime or self.t).timestamp()
        os.utime(str(path), (t, t))
        return path


class Case(unittest.TestCase):
    tz = "Europe/Berlin"

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ua-test-"))
        self.home, self.win, self.data, self.bin = self.tmp / "home", self.tmp / "Users", self.tmp / "home/usage-audit", self.tmp / "bin"
        for p in (self.home, self.win, self.bin):
            p.mkdir()
        self.old = dict(os.environ)
        os.environ.update(HOME=str(self.home), USAGE_AUDIT_HOME=str(self.data), USAGE_AUDIT_WINUSERS=str(self.win), TZ=self.tz,
                          PATH=str(self.bin) + ":/usr/bin:/bin")
        for k in ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "WSL_DISTRO_NAME"):
            os.environ.pop(k, None)
        time.tzset()
        self.ua = load()
        self.projects = self.home / ".claude/projects"
        self.a, self.b = self.ua.week_days(self.ua.last_full_week())
        self.d0, self.d1 = self.ua.dnum(self.a), self.ua.dnum(self.b)
        self.addCleanup(self.clean)

    def clean(self):
        os.environ.clear()
        os.environ.update(self.old)
        time.tzset()
        shutil.rmtree(str(self.tmp), ignore_errors=True)

    def at(self, day=0, hour=12, minute=0):
        """A local time in the last finished week; day 0 is Monday."""
        d = self.a + dt.timedelta(days=day)
        return dt.datetime(d.year, d.month, d.day, hour, minute).astimezone()

    def snap(self):
        L = self.ledger()
        with contextlib.redirect_stderr(io.StringIO()):
            self.ua.snapshot(L)
        return L

    def ledger(self):
        L = self.ua.Ledger()
        self.addCleanup(L.con.close)
        return L

    def days_csv(self):
        with open(str(self.data / "daily_totals.csv"), newline="") as f:
            return list(csv.DictReader(f))

    def run_main(self, *args):
        out, err, argv = io.StringIO(), io.StringIO(), sys.argv
        sys.argv = ["usage_audit.py"] + list(args)
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = self.ua.main()
        except SystemExit as e:
            code = e.code
        finally:
            sys.argv = argv
        return code, out.getvalue(), err.getvalue()

    def fake(self, name, body):
        p = self.bin / name
        p.write_text("#!%s\n%s" % (sys.executable, body))
        p.chmod(p.stat().st_mode | stat.S_IEXEC)

    def sum(self, L, *keys):
        return self.ua.totals(L, 0, 99999999, *keys)

    def all(self, L):
        s = self.ua.Sum()
        for v in self.sum(L).values():
            s.merge(v)
        return s


class Counting(Case):
    def test_one_message_on_several_lines_counts_once(self):
        Chat("s1", self.at()).ask().reply(tin=5, w1=1000, cr=2000, out=300, copies=4).save(self.projects / "p/s1.jsonl")
        s = self.all(self.snap())
        self.assertEqual((s.calls, s.tin, s.cw5, s.cw1, s.cr, s.tout), (1, 5, 0, 1000, 2000, 300))
        self.assertAlmostEqual(s.usd, (5 * 4 + 1000 * 8 + 2000 * 0.2 + 300 * 20) / 1e6)

    def test_resumed_and_forked_sessions_do_not_repeat(self):
        first = Chat("old", self.at()).ask().reply(w1=1000, out=50).ask().reply(w1=500, cr=1000, out=60)
        first.save(self.projects / "p/old.jsonl")
        again = Chat("new", self.at())
        again.lines = [dict(x, sessionId="new") for x in first.lines]  # a resumed session copies the earlier lines under its own id
        again.t = first.t
        again.wait(100).ask().reply(w1=10, cr=1500, out=70).save(self.projects / "p/new.jsonl")
        L = self.snap()
        s = self.all(L)
        self.assertEqual((s.calls, s.cw1, s.tout), (3, 1510, 180))
        by = {k: v.tout for k, v in self.sum(L, "s.sid").items()}
        self.assertEqual(by, {"old": 110, "new": 70})

    def test_fork_read_before_its_parent_gives_the_messages_back(self):
        parent = Chat("parent", self.at()).ask().reply(w1=1000, out=50)
        fork = Chat("fork", self.at())
        fork.lines = [dict(x, sessionId="fork", forkedFrom={"sessionId": "parent", "messageUuid": x["uuid"]}) for x in parent.lines]
        fork.t = parent.t
        fork.wait(50).ask().reply(w1=20, out=5).save(self.projects / "p/fork.jsonl", self.at(0, 13))
        self.assertEqual({k: v.tout for k, v in self.sum(self.snap(), "s.sid").items()}, {"fork": 55})  # parent gone: still counted once
        parent.wait(9000).ask().reply(w1=30, out=7).save(self.projects / "p/parent.jsonl", self.at(0, 15))
        L = self.snap()
        self.assertEqual({k: v.tout for k, v in self.sum(L, "s.sid").items()}, {"parent": 57, "fork": 5})
        self.assertEqual(self.all(L).calls, 3)

    def test_partial_and_zeroed_copies_use_the_largest_value(self):
        c = Chat("s", self.at()).ask()
        c.reply(w1=900, cr=100, out=3, mid="m1").reply(w1=900, cr=100, out=400, mid="m1").reply(w1=0, cr=0, out=0, tin=0, mid="m1")
        c.save(self.projects / "p/s.jsonl")
        s = self.all(self.snap())
        self.assertEqual((s.calls, s.cw1, s.cr, s.tout), (1, 900, 100, 400))

    def test_a_message_still_being_written_is_completed_later(self):
        c = Chat("s", self.at()).ask().reply(w1=900, out=3, mid="m1")
        c.save(self.projects / "p/s.jsonl")
        self.assertEqual(self.all(self.snap()).tout, 3)
        c.reply(w1=900, out=400, mid="m1").save(self.projects / "p/s.jsonl")
        self.assertEqual(self.all(self.snap()).tout, 400)

    def test_unlabelled_cache_writes_count_as_five_minute(self):
        c = Chat("s", self.at()).ask().reply(usage={"cache_creation_input_tokens": 700, "cache_creation": None})
        c.save(self.projects / "p/s.jsonl")
        self.assertEqual(self.all(self.snap()).cw5, 700)

    def test_main_subagent_workflow_and_old_layouts(self):
        p = self.projects / "p"
        c = Chat("s", self.at()).ask().reply(out=1)
        c.side, c.agent = True, "inline"
        c.reply(out=2, mid="side1")
        c.save(p / "s.jsonl")
        Chat("s", self.at(), side=True, agent="a1").reply(out=4).save(p / "s/subagents/agent-a1.jsonl")
        (p / "s/subagents/agent-a1.meta.json").write_text('{"agentType": "Explore", "description": "%s"}' % CANARY)
        Chat("s", self.at(), side=True, agent="w1").reply(out=8).save(p / "s/subagents/workflows/wf_1/agent-w1.jsonl")
        (p / "s/subagents/workflows/wf_1/journal.jsonl").write_text('{"type":"assistant","message":{"id":"no","usage":{"output_tokens":999}},"timestamp":"%s"}\n' % iso(self.at()))
        Chat("s", self.at(), side=True, agent="old").reply(out=16).save(p / "agent-old.jsonl")
        L = self.snap()
        self.assertEqual({k: v.tout for k, v in self.sum(L, "t.kind").items()}, {0: 1, 1: 22, 2: 8})
        self.assertEqual(set(self.sum(L, "s.sid")), {"s"})
        self.assertEqual(L.one("SELECT atype FROM thread WHERE kind=1 AND atype<>''"), "Explore")

    def test_unknown_model_is_reported_not_guessed(self):
        Chat("s", self.at(), model="claude-next-9").ask().reply(tin=0, w1=0, out=1234).save(self.projects / "p/s.jsonl")
        L = self.snap()
        s = self.all(L)
        self.assertEqual((s.usd, s.unpriced["claude-next-9"]), (0, 1234))
        self.assertIn("No price is known for claude-next-9", self.ua.weekly_report(L, self.ua.last_full_week(), "hand", "off"))

    def test_model_names(self):
        n = self.ua.norm_model
        self.assertEqual([n("claude-opus-4-1-20250805"), n("claude-sonnet-4-5-20250929[1m]"), n("us.anthropic.claude-opus-4-20250514-v1:0"), n("claude-opus-5-6"), n("anthropic/claude-haiku-5-5")],
                         ["claude-opus-4-1", "claude-sonnet-4-5", "claude-opus-4", "claude-opus-5-6", "claude-haiku-5-5"])

    def test_haiku_price_depends_on_each_prompt(self):
        c = Chat("s", self.at(), model=HAIKU).ask()
        c.reply(tin=0, cr=100000, out=0).reply(tin=1, cr=100000, out=0).save(self.projects / "p/s.jsonl")
        self.assertAlmostEqual(self.all(self.snap()).usd, (100000 * 0.01 + 100000 * 0.05 + 1 * 0.5) / 1e6)

    def test_fast_mode_and_web_search(self):
        c = Chat("s", self.at()).ask().reply(tin=0, out=1000, usage={"speed": "fast", "server_tool_use": {"web_search_requests": 3}})
        c.save(self.projects / "p/s.jsonl")
        self.assertAlmostEqual(self.all(self.snap()).usd, 1000 * 40 / 1e6 + 0.03)

    def test_advisor_calls_are_added(self):
        it = [{"type": "message", "output_tokens": 10}, {"type": "advisor_message", "model": "claude-fable-5-2", "input_tokens": 100, "output_tokens": 50}]
        Chat("s", self.at()).ask().reply(tin=0, out=10, usage={"iterations": it}).save(self.projects / "p/s.jsonl")
        by = {k: v.tokens for k, v in self.sum(self.snap(), "mo.s").items()}
        self.assertEqual(by, {OPUS: 10, "claude-fable-5-2": 150})

    def test_nested_progress_lines_and_bad_lines_are_ignored(self):
        c = Chat("s", self.at()).ask().reply(out=5)
        inner = c.lines[-1]
        c.raw({"type": "progress", "data": {"message": dict(inner, message=dict(inner["message"], id="nested"))}, "timestamp": iso(c.t)})
        p = c.save(self.projects / "p/s.jsonl")
        with open(str(p), "a") as f:
            f.write('{"type":"assistant","broken\n[1,2]\n"assistant"\n')
        L = self.snap()
        self.assertEqual(self.all(L).calls, 1)
        self.assertEqual(L.one("SELECT sum(bad) FROM file"), 1)

    def test_unchanged_files_are_not_read_again(self):
        Chat("s", self.at()).ask().reply().save(self.projects / "p/s.jsonl")
        L = self.snap()
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(self.ua.snapshot(L), (0, 0))

    def test_archives_and_windows_folder(self):
        arch = self.home / ".claude/projects-archive"
        arch.mkdir(parents=True)
        live = Chat("live", self.at()).ask().reply(out=1)
        live.save(self.projects / "p/live.jsonl")
        with gzip.open(str(arch / "one.jsonl.gz"), "wt") as f:
            f.write(Chat("one", self.at()).ask().reply(out=2).text())
        with zipfile.ZipFile(str(arch / "two.zip"), "w") as z:
            z.writestr("p/two.jsonl", Chat("two", self.at()).ask().reply(out=4).text())
            z.writestr("p/live.jsonl", live.text())  # also still in the live folder
        Chat("s3", self.at()).ask().reply(out=8).save(self.tmp / "x/p/three.jsonl")
        Chat("s3", self.at(), side=True, agent="z").reply(out=16).save(self.tmp / "x/p/three/subagents/agent-z.jsonl")
        with tarfile.open(str(arch / "three.tar.gz"), "w:gz") as t:
            t.add(str(self.tmp / "x/p"), "p")
        Chat("w", self.at(), cwd="C:\\Users\\me\\code\\winapp").ask().reply(out=32).save(self.win / "me/.claude/projects/C--x/w.jsonl")
        with gzip.open(str(arch / "cut.jsonl.gz"), "wb") as f:
            f.write((Chat("cut", self.at()).ask().reply(out=64).text() * 1).encode() + os.urandom(200000))
        whole = (arch / "cut.jsonl.gz").read_bytes()
        (arch / "cut.jsonl.gz").write_bytes(whole[:len(whole) // 2])
        (arch / "old.7z").write_bytes(b"7z")
        L = self.snap()
        self.assertEqual({k: v.tout for k, v in self.sum(L, "s.sid").items()}, {"live": 1, "one": 2, "two": 4, "three": 24, "w": 32, "cut": 64})
        self.assertIn("winapp", {k for k in self.sum(L, "p.project")})
        self.assertEqual(L.q("SELECT rel, error FROM file WHERE error<>''"), [("cut.jsonl.gz", "EOFError")])
        text = self.ua.weekly_report(L, self.ua.last_full_week(), "hand", "off")
        self.assertIn("1 transcript file could not be read in full", text)
        self.assertIn("1 .7z", text)

    def test_folder_from_an_environment_variable_is_remembered(self):
        os.environ["CLAUDE_CONFIG_DIR"] = str(self.tmp / "custom")
        c = Chat("s", self.at()).ask().reply(out=5)
        c.save(self.tmp / "custom/projects/p/s.jsonl")
        self.snap()
        del os.environ["CLAUDE_CONFIG_DIR"]
        c.ask().reply(out=6).save(self.tmp / "custom/projects/p/s.jsonl")
        self.assertEqual(self.all(self.snap()).tout, 11)


class Days(Case):
    tz = "America/Los_Angeles"

    def test_week_starts_on_monday_in_local_time(self):
        utc = dt.timezone.utc
        for i, t in enumerate((dt.datetime(2026, 12, 14, 7, 59, 50, tzinfo=utc), dt.datetime(2026, 12, 14, 8, 0, 10, tzinfo=utc),
                               dt.datetime(2026, 11, 1, 8, 30, tzinfo=utc), dt.datetime(2026, 11, 1, 9, 30, tzinfo=utc))):
            self.assertEqual(self.ua.day_of(int(t.timestamp() * 1000)), (20261213, 20261214, 20261101, 20261101)[i])
        self.assertEqual(self.ua.week_name(dt.date(2026, 12, 13)), "2026-W50")
        self.assertEqual(self.ua.week_days("2026-W51"), (dt.date(2026, 12, 14), dt.date(2026, 12, 20)))
        self.assertEqual(self.ua.week_days("2026-W53"), (dt.date(2026, 12, 28), dt.date(2027, 1, 3)))
        self.assertEqual(self.ua.week_days("2027-W01"), (dt.date(2027, 1, 4), dt.date(2027, 1, 10)))
        self.assertEqual(self.ua.last_full_week(dt.date(2026, 12, 24)), "2026-W51")
        self.assertEqual(self.ua.last_full_week(dt.date(2026, 12, 21)), "2026-W51")
        self.assertEqual(self.ua.last_full_week(dt.date(2026, 12, 20)), "2026-W50")
        self.assertEqual(self.ua.last_full_week(dt.date(2027, 1, 4)), "2026-W53")

    def test_times(self):
        f = self.ua.iso_ms
        self.assertEqual(f("2026-12-24T21:41:05.123Z"), 1798148465123)
        self.assertEqual(f("2026-12-24T21:41:05Z"), 1798148465000)
        self.assertEqual(f("2026-12-24T22:41:05.123+01:00"), 1798148465123)
        self.assertEqual((f(None), f("yesterday"), f({}), f(1798148465123)), (0, 0, 0, 1798148465123))


class Permanent(Case):
    def test_totals_outlive_the_transcripts_and_the_ledger(self):
        c = Chat("s", self.at()).ask().reply(w1=1000, out=500)
        c.save(self.projects / "p/s.jsonl")
        self.snap()
        before = (self.data / "weekly_totals.csv").read_text()
        self.assertIn(",500,", before)
        shutil.rmtree(str(self.projects))
        self.assertEqual(self.all(self.snap()).tout, 500)
        for f in self.data.glob("ledger.sqlite*"):
            f.unlink()
        Chat("t", self.at(1)).ask().reply(out=9).save(self.projects / "p/t.jsonl")
        self.snap()
        rows = self.days_csv()
        self.assertEqual(sorted((r["day"], r["output"]) for r in rows), [(self.a.isoformat(), "500"), ((self.a + dt.timedelta(days=1)).isoformat(), "9")])

    def test_stats_cache_history_is_merged_and_never_shrinks(self):
        p = self.home / ".claude/stats-cache.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({"dailyModelTokens": [{"date": "2026-09-01", "tokensByModel": {OPUS: 100}}], "firstSessionDate": "2025-07-01", "totalSessions": 9}))
        self.snap()
        p.write_text(json.dumps({"dailyModelTokens": [{"date": "2026-09-01", "tokensByModel": {OPUS: 40}}, {"date": "2026-09-02", "tokensByModel": {OPUS: 7}}]}))
        self.snap()
        d = json.loads((self.data / "claude_stats_cache.json").read_text())["wsl"]["days"]
        self.assertEqual(d, {"2026-09-01": {OPUS: 100}, "2026-09-02": {OPUS: 7}})


class Privacy(Case):
    def test_no_transcript_text_or_secret_is_kept(self):
        me = self.win / "me"
        (me / ".claude").mkdir(parents=True)
        claude = self.home / ".claude"
        c = Chat("s", self.at()).ask("my key is sk-ant-api03-" + "A" * 40 + " " + CANARY)
        c.raw({"type": "ai-title", "aiTitle": "Rotate sk-ant-api03-%s for bob@example.com" % ("B" * 40), "sessionId": "s"})
        c.tool("Bash", {"command": "export TOKEN=%s && curl -H 'x: %s' https://x.test && git commit -m '%s'" % (CANARY, CANARY, CANARY), "description": CANARY})
        c.tool("Write", {"file_path": "/home/me/proj/app.py", "content": CANARY + "\nline"})
        c.tool("Edit", {"file_path": "/home/me/proj/app.py", "old_string": CANARY, "new_string": CANARY})
        c.tool("Agent", {"prompt": CANARY, "description": CANARY, "subagent_type": "Explore"})
        c.tool("Read", {"file_path": "/home/me/proj/app.py"}, result=[{"type": "text", "text": CANARY * 3000}])
        c.tool("mcp__mail__send", {"to": CANARY, "body": CANARY})
        c.limit().save(self.projects / "p/s.jsonl")
        for n in (".credentials.json", "settings.json"):
            (claude / n).write_text(json.dumps({"env": {"SECRET": CANARY}, "effortLevel": "xhigh", "claudeAiOauth": CANARY, "modelSettings": {OPUS: {"effortLevel": "max", "x": CANARY}}}))
        (self.home / ".vibelog").mkdir()
        (self.home / ".vibelog/secrets.json").write_text(CANARY)
        opened.clear()
        for args in (("snapshot",), ("doctor",), ("audit", "--days", "30", "--no-github"), ("outcomes", "--no-github"), ("weekly", "--no-github"), ("compare",)):
            code, out, err = self.run_main(*args)
            self.assertEqual(code, 0, (args, err))
            self.assertNotIn(CANARY, out + err)
        self.assertIn('"effortLevel": "xhigh"', self.run_main("doctor")[1])
        self.assertFalse([p for p in opened if p.endswith((".credentials.json", "secrets.json", "tokens.json"))])
        seen = 0
        for folder in (self.data, me / "usage-audit"):
            for f in folder.rglob("*"):
                if f.is_file():
                    data = f.read_bytes()
                    data = gzip.decompress(data) if f.suffix == ".gz" else data
                    self.assertNotIn(CANARY.encode(), data, f)
                    self.assertNotIn(b"sk-ant", data, f)
                    self.assertNotIn(b"bob@example", data, f)
                    seen += 1
        self.assertGreater(seen, 10)
        self.assertEqual(stat.S_IMODE(os.stat(str(self.data)).st_mode), 0o700)

    def test_report_escapes_names(self):
        Chat("s", self.at(), cwd="/home/me/<script>alert(1)<").ask().reply(w1=99999, out=9999).save(self.projects / "p/s.jsonl")
        L = self.snap()
        page = self.ua.to_html(self.ua.weekly_report(L, self.ua.last_full_week(), "hand", "off"))
        self.assertNotIn("<script", page)
        self.assertIn("&lt;", page)


class Waste(Case):
    def misses(self, L):
        return {(k, w): (n, tok) for k, w, n, tok in L.q("SELECT t.kind, m.why, count(*), sum(m.miss) FROM msg m JOIN thread t ON t.key=m.thread WHERE m.miss>0 GROUP BY 1,2")}

    def test_why_the_cache_was_written_again(self):
        p = self.projects / "p"
        a = Chat("s", self.at(), side=True, agent="a")  # an agent with a five-minute cache
        a.reply(tin=0, w5=50000).tool("Bash", {"command": "npm test"}, tin=0, w5=1000, cr=50000, secs=400)
        a.reply(tin=0, w5=52000, cr=0)
        a.save(p / "s/subagents/agent-a.jsonl")
        m = Chat("s", self.at())  # the main conversation with a one-hour cache
        m.ask().reply(tin=0, w1=60000).wait(1500).ask().reply(tin=0, w1=500, cr=60000)  # 25 minutes: still there
        m.wait(4000).ask().reply(tin=0, w1=60800)  # over an hour: gone
        m.raw(dict(m.base("system"), subtype="compact_boundary")).ask().reply(tin=0, w1=9000, cr=15000)  # compacted
        m.ask().reply(tin=0, w1=24500, model=SONNET)  # another model
        m.ask().reply(tin=0, w1=20000, cr=5000, model=SONNET)  # something early in the context changed
        m.save(p / "s.jsonl")
        self.assertEqual(self.misses(self.snap()), {(1, 1): (1, 51000), (0, 1): (1, 60500), (0, 3): (1, 9000), (0, 4): (1, 24000), (0, 2): (1, 19500)})

    def test_cost_of_waiting_agents_and_the_one_hour_choice(self):
        for i in range(3):
            a = Chat("s", self.at(i), side=True, agent="a%d" % i).reply(tin=0, w5=400000)
            for _ in range(6):
                a.tool("Bash", {"command": "sleep 500"}, tin=0, w5=400000, cr=0, secs=500)
            a.save(self.projects / ("p/s/subagents/agent-a%d.jsonl" % i))
        Chat("s", self.at()).ask().reply().save(self.projects / "p/s.jsonl")
        L = self.snap()
        M = self.ua.measure(L, self.d0, self.d1)
        # the first call after the start is not a wait; the five after it are
        self.assertEqual(M["miss"][(1, 1)][2], 3 * 5)
        self.assertAlmostEqual(M["miss"][(1, 1)][0], 15 * 400000 * (5 - 0.2) / 1e6, places=4)
        tips = self.ua.ideas(M)
        self.assertEqual(tips[0]["rule"], "agent-cache")
        self.assertIn("subagentPromptCacheTtl", tips[0]["how"])
        self.assertIn("18 of their commands were sleeps", tips[0]["why"])

    def test_repeated_reads(self):
        c = Chat("s", self.at()).ask()
        f = {"file_path": "/home/me/proj/a.py"}
        c.tool("Read", f).tool("Read", f)  # again
        c.tool("Read", dict(f, offset=100, limit=50))  # another part
        c.tool("Edit", dict(f, old_string="a", new_string="b\nc")).tool("Read", f)  # changed since
        c.tool("Bash", {"command": "cat a.py | head"}).tool("Bash", {"command": "cat a.py | head"})  # again
        c.tool("Bash", {"command": "npm test"}).tool("Bash", {"command": "npm test"})  # not a look-up
        c.save(self.projects / "p/s.jsonl")
        L = self.snap()
        self.assertEqual(dict(L.q("SELECT rep, count(*) FROM tool WHERE rep>0 GROUP BY 1")), {1: 2, 2: 1})  # 2: read again after an edit
        self.assertEqual(L.q("SELECT added, cut FROM tool WHERE cut>0"), [(2, 1)])

    def test_effort_on_simple_prompts(self):
        c = Chat("s", self.at())
        c.ask().reply(out=5000, think=4000, effort="max")
        c.ask().reply(out=5000, think=4000, effort="medium")
        c.ask().tool("Edit", {"file_path": "/x", "old_string": "a", "new_string": "b"}, out=5000, think=4000, effort="max").reply(effort="max")
        c.save(self.projects / "p/s.jsonl")
        M = self.ua.measure(self.snap(), self.d0, self.d1)
        self.assertEqual((M["simple"][1], M["turns"]), (1, 3))
        self.assertAlmostEqual(M["simple"][0], 4000 * 20 / 1e6)

    def test_what_starts_a_prompt(self):
        c = Chat("s", self.at())
        c.ask("<command-message>review</command-message>\n<command-name>/review</command-name>").reply()
        c.ask("<task-notification>done</task-notification>").reply()
        c.ask("meta", isMeta=True).reply()
        c.ask("hello", origin={"kind": "task"}).reply()
        c.ask([{"type": "text", "text": "[Request interrupted by user]"}]).reply()
        c.save(self.projects / "p/s.jsonl")
        self.assertEqual(self.snap().q("SELECT calls, stop FROM turn"), [(5, 1)])

    def test_many_agents_on_a_small_job(self):
        for sid, files in (("small", 1), ("large", 5), ("research", 0)):
            c = Chat(sid, self.at()).ask()
            for i in range(files):
                c.tool("Edit", {"file_path": "/home/me/proj/%d.py" % i, "old_string": "a", "new_string": "b"})
            c.save(self.projects / ("p/%s.jsonl" % sid))
            for i in range(5):
                Chat(sid, self.at(), side=True, agent="%s%d" % (sid, i)).reply(w5=100000).save(self.projects / ("p/%s/subagents/agent-%s%d.jsonl" % (sid, sid, i)))
        M = self.ua.measure(self.snap(), self.d0, self.d1)
        self.assertEqual([(x[1], x[2]) for x in M["small_jobs"]], [(5, 1)])
        self.assertEqual([(x[1], x[2]) for x in M["no_edits"]], [(5, 0)])
        self.assertEqual(M["readonly"][2], 15)

    def test_commands_become_flags_only(self):
        u = self.ua
        c = Chat("s", self.at()).ask()
        cases = {"cd /x && git -C a commit -m 'x'": u.COMMIT, "git push -u origin b": u.PUSH, "gh pr create --fill": u.PRNEW, "gh pr merge 12 --squash": u.PRMERGE,
                 "gh release create v1": u.RELEASE, "npm run deploy:check": 0, "npm run deploy": u.RELEASE, "git reset --hard HEAD~1": u.DISCARD,
                 "git checkout -- a.py": u.DISCARD, "git checkout main": 0, "git restore --staged a": 0, "git restore a.py": u.DISCARD,
                 "sleep 30; gh run view": u.WAIT, "secret-tool lookup x": 0, "FOO=bar rg x": u.READ, "sed -i s/a/b/ f": u.SHELL, "cat a > b": u.SHELL, "rm -rf x": u.SHELL,
                 "git commit-graph write": 0, "git log --grep push": u.READ, "cat a 2>/dev/null | grep -E 'x|y' 2>&1": u.READ, "grep '=> x' a": u.READ, "cat a; npm test; cat a": 0,
                 "cat > t.sh <<'EOF'\ngit push\ngh pr merge 99\nEOF\necho ok": u.SHELL, "git commit -m \"$(cat <<'EOF'\nsleep 5\nEOF\n)\"": u.COMMIT,
                 "git --no-pager -c a=b push": u.PUSH, "git -c user.name='A B' commit -m x": u.COMMIT}
        for cmd in cases:
            c.tool("Bash", {"command": cmd})
        c.save(self.projects / "p/s.jsonl")
        L = self.snap()
        got = [r[0] for r in L.q("SELECT flags FROM tool ORDER BY ms")]
        self.assertEqual(dict(zip(cases, got)), cases)
        names = {r[0] for r in L.q("SELECT s FROM name JOIN tool ON tool.name=name.id")}
        self.assertIn("Bash: other", names)
        self.assertFalse([n for n in names if "secret" in n])
        self.assertEqual(L.q("SELECT repo, num, how FROM pr"), [("", 12, "merged by command")])

    def test_limit_messages(self):
        k = lambda t: self.ua.limit_kind({"content": [{"type": "text", "text": t}]})  # noqa: E731
        self.assertEqual([k("You've hit your weekly limit · resets 4am"), k("You’ve hit your session limit · resets 3pm"), k("5-hour limit reached ∙ resets 3pm"),
                          k("You've hit your monthly spend limit"), k("Claude AI usage limit reached|1760000000"), k("You've hit your Opus limit · resets 1pm"),
                          k("API Error: 529 overloaded"), k("API Error: 400 prompt is too long: over the limit")],
                         ["weekly", "session", "session", "spending", "usage", "model", None, None])
        Chat("s", self.at()).ask().reply().limit().limit().save(self.projects / "p/s.jsonl")
        self.assertEqual(self.ua.measure(self.snap(), self.d0, self.d1)["hits"], {"weekly": 1})


GH = r'''
import json, os, sys
a = sys.argv[1:]
if a[:2] == ["api", "rate_limit"]:
    sys.exit(1 if os.environ.get("GH_OFF") else 0)
path = a[1]
data = json.load(open(os.environ["GH_DATA"]))
if path in data:
    print(json.dumps(data[path]))
else:
    key = path.split("?")[0] + ("" if "page=1" in path or "releases" in path else "-none")
    print(json.dumps(data[key])) if key in data else sys.exit("404")
'''


class Results(Case):
    def repo(self, name, slug):
        p = self.home / "code" / name
        (p / ".git").mkdir(parents=True)
        (p / ".git/config").write_text('[remote "origin"]\n\turl = https://user:%s@github.com/%s.git\n' % (CANARY, slug))
        return str(p)

    def test_sessions_are_matched_to_pull_requests(self):
        self.fake("gh", GH)
        one, two, gone = self.repo("one", "me/one"), self.repo("two", "me/two"), self.repo("gone", "me/gone")
        t = lambda d, h=0: iso(self.at(d, 12) + dt.timedelta(hours=h))  # noqa: E731
        pr = lambda n, when, ref: {"number": n, "merged_at": when, "updated_at": when or t(0), "head": {"ref": ref}, "title": "T%d" % n}  # noqa: E731
        os.environ["GH_DATA"] = str(self.tmp / "gh.json")
        (self.tmp / "gh.json").write_text(json.dumps({
            "repos/me/one/pulls": [pr(7, t(0, 2), "a"), pr(8, t(2, 20), "same-branch"), pr(9, None, "c")], "repos/me/one/releases": [],
            "repos/me/one/pulls/5": dict(pr(5, None, "z")), "repos/me/two/pulls": [pr(3, t(4, 5), "other")], "repos/me/two/releases": [{"tag_name": "v2", "published_at": t(4, 6), "name": "x"}]}))
        P = self.projects / "p"
        Chat("exact", self.at(0), cwd=one, branch="a").ask().tool("Bash", {"command": "gh pr create"}, result="https://github.com/me/one/pull/7\n", w1=900000).save(P / "exact.jsonl")
        Chat("likely", self.at(1), cwd=one + "/sub", branch="same-branch").ask().tool("Edit", {"file_path": one + "/a", "old_string": "a", "new_string": "b"}, w1=800000).save(P / "likely.jsonl")
        c = Chat("open", self.at(5), cwd=one, branch="z").ask().reply(w1=700000)
        c.raw({"type": "pr-link", "url": "https://github.com/me/one/pull/5", "sessionId": "open"}).save(P / "open.jsonl")
        Chat("possible", self.at(4), cwd=two, branch="main").ask().reply(w1=600000).save(P / "possible.jsonl")
        Chat("none", self.at(4), cwd="/home/me/ideas").ask().reply(w1=500000).save(P / "none.jsonl")
        Chat("lost", self.at(4), cwd=gone).ask().tool("Edit", {"file_path": gone + "/a", "old_string": "a", "new_string": "b"}, w1=400000).save(P / "lost.jsonl")
        L = self.snap()
        note = self.ua.ask_github(L, self.ua.busy_repos(L, self.d0, self.d1), 0)
        self.assertEqual(note, "2 repositories checked; not reachable: me/gone")
        got = {r["sid"]: (r["sure"], r["found"]) for r in self.ua.session_results(L, self.d0, self.d1)}
        self.assertEqual(got, {"exact": ("exact", "PR #7 merged"), "likely": ("likely", "PR #8 merged (same branch)"), "open": ("exact", "PR #5 not merged by " + self.ua.span(dt.date.today(), dt.date.today())),
                               "possible": ("possible", "PR #3 merged within a day; release v2 within a day"), "none": ("none", "no files changed (research, planning or review)"),
                               "lost": ("none", "files changed; GitHub not checked")})
        self.assertNotIn(CANARY, json.dumps(L.q("SELECT * FROM place")))
        text = self.ua.weekly_report(L, self.ua.last_full_week(), "hand", note)
        self.assertIn("| Pull requests merged | 3 | 0 |", text)
        self.assertIn("me/gone", text)

    def test_a_resumed_session_is_not_credited_with_older_pull_requests(self):
        self.fake("gh", GH)
        one = self.repo("one", "me/one")
        os.environ["GH_DATA"] = str(self.tmp / "gh.json")
        (self.tmp / "gh.json").write_text(json.dumps({"repos/me/one/pulls": [{"number": 1, "merged_at": iso(self.at(1)), "updated_at": iso(self.at(1)), "head": {"ref": "b"}}], "repos/me/one/releases": []}))
        old = Chat("old", self.at(0), cwd=one, branch="b").ask().reply(w1=1000)
        old.save(self.projects / "p/old.jsonl")
        new = Chat("new", self.at(4), cwd=one, branch="b")
        new.lines = [dict(x, sessionId="new") for x in old.lines]
        new.ask().reply(w1=1000).save(self.projects / "p/new.jsonl")
        L = self.snap()
        self.ua.ask_github(L, ["me/one"], 0)
        self.assertEqual({r["sid"]: r["sure"] for r in self.ua.session_results(L, self.d0, self.d1)}, {"old": "likely", "new": "none"})

    def test_without_github(self):
        L = self.snap()
        self.assertEqual(self.ua.ask_github(L, ["a/b"], 0), "gh is not installed" if not shutil.which("gh") else "gh is not signed in, or GitHub could not be reached")
        self.fake("gh", GH)
        os.environ["GH_OFF"] = "1"
        self.assertIn("not signed in", self.ua.ask_github(L, ["a/b"], 0))

    def test_projects(self):
        f = self.ua.find_project
        one = self.repo("one", "me/renamed")
        wt = self.home / "code/one/.claude/worktrees/fix"
        wt.mkdir(parents=True)
        (self.home / "code/one/.git/worktrees/fix").mkdir(parents=True)
        (wt / ".git").write_text("gitdir: %s/.git/worktrees/fix\n" % one)
        self.assertEqual(f(str(wt)), ("renamed", "me/renamed", one))
        self.assertEqual(f(one + "/.claude/worktrees/deleted/src"), ("renamed", "me/renamed", one))
        self.assertEqual(f("/home/me/code/thing/.claude/worktrees/x")[0], "thing")
        self.assertEqual(f("C:\\Users\\me\\code\\App")[0], "App")
        self.assertEqual(f("\\\\wsl.localhost\\Ubuntu" + one.replace("/", "\\"))[1], "me/renamed")
        self.assertEqual([f(str(self.home))[0], f("/tmp/x/y")[0], f("")[0], f("/mnt/c/Users/me")[0]], ["home folder", "temporary folders", "unknown folder", "home folder"])

    def test_commits_on_the_main_branch(self):
        p = self.home / "code/local"
        p.mkdir(parents=True)
        g = lambda *x: self.assertIsNotNone(self.ua.run_out(["git", "-C", str(p), "-c", "user.name=t", "-c", "user.email=t@t"] + list(x)))  # noqa: E731
        g("init", "-q", "-b", "main")
        os.environ["GIT_COMMITTER_DATE"] = os.environ["GIT_AUTHOR_DATE"] = iso(self.at(1, 13))
        g("commit", "-q", "--allow-empty", "-m", "x")
        ms = lambda t: int(t.timestamp() * 1000)  # noqa: E731
        self.assertEqual(self.ua.commits_on_main(str(p), ms(self.at(1, 12)), ms(self.at(1, 14))), 1)
        self.assertEqual(self.ua.commits_on_main(str(p), ms(self.at(1, 14)), ms(self.at(1, 15))), 0)
        self.assertIsNone(self.ua.commits_on_main(str(self.tmp / "nothing"), 0, 1))


class Codex(Case):
    def roll(self, sid, events, parent=None, model="gpt-6.2-sol", extra=()):
        t = self.at() + dt.timedelta(minutes=10 if parent else 0)
        rows = [{"type": "session_meta", "payload": dict({"id": sid, "cwd": "/home/me/cx"}, **({"forked_from_id": parent} if parent else {}))},
                {"type": "turn_context", "payload": {"model": model, "effort": "high", "cwd": "/home/me/cx"}},
                {"type": "response_item", "payload": {"text": CANARY}}] + list(extra)
        total = [0] * 4
        for e in events:
            if e == "repeat":
                rows.append(rows[-1])
                continue
            total = [a + b for a, b in zip(total, e)]
            f = lambda v: dict(zip(("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens"), v))  # noqa: E731
            rows.append({"type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": f(total), "last_token_usage": f(e)},
                                                         "rate_limits": {"primary": {"used_percent": 40.5, "window_minutes": 300}, "secondary": {"used_percent": 71, "window_minutes": 10080}, "plan_type": "plus"}}})
        for i, r in enumerate(rows):
            r = rows[i] = dict(r, timestamp=iso(t + dt.timedelta(seconds=i)))
        p = self.home / (".codex/sessions/2026/12/14/rollout-%s.jsonl" % sid)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("".join(json.dumps(r) + "\n" for r in rows))
        os.utime(str(p), (t.timestamp() + len(sid), t.timestamp() + len(sid)))

    def test_events_repeats_and_forks(self):
        self.roll("a", [(1000, 600, 50, 20), "repeat", (2000, 1500, 70, 30)])
        self.roll("fork", [(1000, 600, 50, 20), (2000, 1500, 70, 30), (500, 400, 10, 0)], parent="a")
        L = self.snap()
        o = self.ua.codex_totals(L, 0, 99999999)["gpt-6.2-sol"]
        self.assertEqual(o[:6], [3, 400 + 500 + 100, 600 + 1500 + 400, 0, 130, 50])
        self.assertAlmostEqual(o[6], (1000 * 2 + 2500 * 0.1 + 130 * 10) / 1e6)
        self.assertEqual(L.q("SELECT minutes, used, plan FROM codex_limit ORDER BY 1"), [(300, 40.5, "plus"), (10080, 71.0, "plus")])
        text = self.ua.weekly_report(L, self.ua.last_full_week(), "hand", "off")
        self.assertIn("Highest use of a plan window: 40% of the 5-hour window, 71% of the weekly window", text)

    def test_long_prompts_unknown_models_and_compaction(self):
        self.roll("big", [(300000, 0, 1000, 0)], model="gpt-5.5")
        self.roll("odd", [(100, 0, 10, 0)], model="gpt-9")
        u = {"input_tokens": 400, "cached_input_tokens": 100, "output_tokens": 40}
        self.roll("compact", [(1000, 0, 5, 0)], extra=[{"type": "token_usage_record", "payload": {"response_id": "r1", "usage": u, "thread_token_usage": u}},
                                                       {"type": "compacted", "payload": {"compaction_response_id": "r1", "message": CANARY}}])
        o = self.ua.codex_totals(self.snap(), 0, 99999999)
        self.assertAlmostEqual(o["gpt-5.5"][6], (300000 * 10 + 1000 * 45) / 1e6)
        self.assertEqual((o["gpt-9"][6], o["gpt-9"][7]), (0, 110))
        self.assertEqual(o["gpt-6.2-sol"][:5], [2, 1300, 100, 0, 45])
        rows = self.days_csv()
        self.assertEqual({r["tool"] for r in rows}, {"codex"})


class Weekly(Case):
    def week(self, back, waste, rest):
        """Main work plus agents whose cache expires; `waste` and `rest` are thousands of tokens."""
        base = self.at() - dt.timedelta(days=7 * back)
        tag = "w%d" % back
        Chat(tag, base).ask().reply(tin=0, w1=20000, out=rest * 400).save(self.projects / ("p/%s.jsonl" % tag))
        a = Chat(tag, base, side=True, agent=tag).reply(tin=0, w5=waste * 1000)
        for _ in range(4):
            a.tool("Bash", {"command": "sleep 600"}, tin=0, w5=waste * 1000, secs=600)
        a.reply(tin=0, w5=waste * 1000).save(self.projects / ("p/%s/subagents/agent-%s.jsonl" % (tag, tag)))

    def test_first_report_then_nothing_due(self):
        (self.win / "me/.claude").mkdir(parents=True)
        self.week(0, 300, 500)
        self.week(1, 100, 500)
        code, out, err = self.run_main("weekly", "--scheduled", "--no-github")
        self.assertEqual((code, out, err), (0, "", ""))
        week = self.ua.last_full_week()
        self.assertEqual([p.name for p in sorted((self.data / "reports").iterdir())], [week + ".html", week + ".md"])
        text = (self.data / "reports" / (week + ".md")).read_text("utf-8")
        for want in ("up ", "on the week before", "## Top three costs", "## One change for next week", "There was no suggestion for the week before", "not what you paid", "by the weekly schedule"):
            self.assertIn(want, text)
        self.assertTrue((self.win / "me/usage-audit/latest.html").exists())
        self.assertTrue((self.win / "me/usage-audit/weekly_totals.csv").exists())
        L = self.ledger()
        self.assertEqual(L.q("SELECT how, command, ok FROM run"), [("schedule", "weekly", 1)])
        reads = L.one("SELECT count(*) FROM file")
        self.assertEqual(self.run_main("weekly", "--scheduled", "--no-github")[0], 0)
        self.assertEqual(L.one("SELECT note FROM run ORDER BY id DESC LIMIT 1"), "nothing due")
        self.assertEqual(L.one("SELECT count(*) FROM file"), reads)
        (self.data / "make-report-now").write_text("x")
        self.run_main("weekly", "--scheduled", "--no-github")
        self.assertIn("report %s written" % week, L.one("SELECT note FROM run ORDER BY id DESC LIMIT 1"))
        self.assertFalse((self.data / "make-report-now").exists())

    def test_missed_weeks_are_caught_up(self):
        L, w = self.ledger(), [self.ua.week_name(self.a - dt.timedelta(days=7 * i)) for i in range(12)]

        def due(*done):
            L.con.execute("DELETE FROM done")
            L.con.execute("DELETE FROM meta WHERE k='first_week'")
            L.con.executemany("INSERT INTO done VALUES(?, '')", [(w[i],) for i in done])
            return self.ua.weeks_due(L)

        self.assertEqual(due(), [w[0]])  # a first run does not write old weeks
        self.assertEqual(due(3), [w[2], w[1], w[0]])
        self.assertEqual(due(3, 1), [w[2], w[0]])  # a gap in the middle is filled too
        self.assertEqual(due(3, 2, 1, 0), [])
        self.assertEqual(due(11), w[10::-1])

    def verdict_for(self, waste_before, waste_now):
        self.week(1, waste_before, 500)
        self.week(0, waste_now, 500)
        L = self.snap()
        last = self.ua.last_full_week()
        prev = self.ua.week_name(self.a - dt.timedelta(days=7))
        self.assertIn("## One change for next week", self.ua.weekly_report(L, prev, "hand", "off"))
        self.assertEqual(L.one("SELECT rule FROM tip WHERE week=?", (prev,)), "agent-cache")
        return self.ua.weekly_report(L, last, "hand", "off").split("## Last week's suggestion")[1]

    def test_suggestion_helped(self):
        self.assertIn("It probably helped", self.verdict_for(400, 50))

    def test_suggestion_changed_nothing(self):
        self.assertIn("No clear change", self.verdict_for(400, 410))

    def test_suggestion_got_worse(self):
        self.assertIn("It did not help", self.verdict_for(100, 900))

    def test_empty_week(self):
        text = self.ua.weekly_report(self.snap(), self.ua.last_full_week(), "hand", "off")
        self.assertIn("No Claude Code usage was found", text)
        self.assertNotIn("One change", text)

    def test_an_unfinished_week_says_so(self):
        week = self.ua.week_name(dt.date.today())
        self.assertIn("(so far)", self.run_main("report", "--week", week, "--no-github")[1])
        self.assertTrue((self.data / "reports" / (week + "-so-far.md")).exists())

    def test_a_scheduled_run_ends_itself(self):
        self.ua.signal.alarm(0)
        self.run_main("weekly", "--scheduled", "--no-github")
        self.assertGreater(self.ua.signal.alarm(0), 6000)
        with self.assertRaises(self.ua.OutOfTime):
            self.ua.out_of_time()

    def test_a_failure_is_logged(self):
        self.ua.snapshot = lambda *a, **k: 1 / 0
        with self.assertRaises(ZeroDivisionError):
            self.run_main("weekly", "--no-github")
        self.assertIn("FAILED weekly: ZeroDivisionError", (self.data / "log.txt").read_text())
        self.assertEqual(self.ledger().q("SELECT ok, note FROM run"), [(0, "ZeroDivisionError: division by zero")])


class Schedule(Case):
    def setUp(self):
        Case.setUp(self)
        (self.win / "me/.claude").mkdir(parents=True)
        self.fake("powershell.exe", 'import sys, os\nopen(os.environ["PS_LOG"], "a").write(" ".join(sys.argv[1:]) + "\\n")\n'
                  'print(\'{"state":"Ready","last":"a","result":0,"next":"b","missed":0}\')')
        os.environ["PS_LOG"] = str(self.tmp / "ps.log")

    def test_show_changes_nothing_and_on_needs_yes(self):
        os.environ["WSL_DISTRO_NAME"] = "Ubuntu"
        code, out, _ = self.run_main("schedule", "show")
        self.assertEqual(code, 0)
        self.assertIn("Windows Task Scheduler", out)
        code, out, _ = self.run_main("schedule", "on")
        self.assertEqual(code, 2)
        self.assertIn("Nothing has been turned on", out)
        self.assertFalse((self.tmp / "ps.log").exists())
        self.assertFalse((self.win / "me/usage-audit").exists())

    def test_on_writes_a_readable_file_and_calls_windows(self):
        os.environ["WSL_DISTRO_NAME"] = "Ubuntu"
        code, out, err = self.run_main("schedule", "on", "--yes", "--at", "08:05")
        self.assertEqual(code, 0, err)
        ps = (self.win / "me/usage-audit/schedule.ps1").read_bytes()
        self.assertTrue(ps.startswith(b"\xef\xbb\xbf"))
        text = ps.decode("utf-8-sig")
        self.assertIn("-At '08:05'", text)
        self.assertIn("-d Ubuntu -u ", text)
        self.assertIn("weekly --scheduled --open", text)
        self.assertNotIn("%(", text)
        self.assertEqual(text.count("\r\n"), text.count("\n"))
        self.assertTrue((self.tmp / "ps.log").read_text().endswith("-Do on\n"))

    def test_outside_wsl(self):
        code, _, err = self.run_main("schedule", "on", "--yes")
        self.assertEqual(code, 1)
        self.assertIn("WSL_DISTRO_NAME", err)


class Compare(Case):
    def test_three_ways_of_counting(self):
        today = dt.datetime.now().astimezone() - dt.timedelta(days=1)
        c = Chat("s", today).ask()
        c.reply(tin=0, w1=100, out=1, mid="m1").reply(tin=0, w1=100, out=50, mid="m1")  # the first copy is half written
        c.save(self.projects / "p/s.jsonl")
        f = Chat("f", today)
        f.lines = [dict(x, sessionId="f", forkedFrom={"sessionId": "gone"}) for x in Chat("g", today).ask().reply(tin=0, out=7, mid="m2").lines]
        f.save(self.projects / "p/f.jsonl")
        self.fake("ccusage", 'import sys, json\nif "--version" in sys.argv: print("ccusage 20.1.4"); sys.exit()\n'
                  'assert sys.argv[1:3] == ["claude", "daily"] and "--timezone" in sys.argv, sys.argv\n'
                  'print(json.dumps({"daily": [{"date": "%s", "totalTokens": 150}]}))' % today.strftime("%Y-%m-%d"))
        code, out, err = self.run_main("snapshot")
        code, out, err = self.run_main("compare", "--days", "2")
        self.assertEqual(code, 0, err)
        self.assertIn("| **Total** | **157** | **157** | **150** | – |", out)
        self.assertIn("ccusage's own rules, applied here to the same files: -7 tokens", out)  # copied lines are left out, even when the original is gone
        self.assertIn("VibeLog's own rules, applied here to the same files: -49 tokens", out)  # the half-written copy is kept
        self.assertNotIn("not explained", out)

    def test_partial_copies_are_joined_as_in_the_ledger(self):
        c = Chat("s", dt.datetime.now().astimezone() - dt.timedelta(days=1)).ask()
        c.reply(usage={"cache_creation_input_tokens": 1000, "cache_creation": None}, out=5, mid="m1").reply(w1=1000, out=5, mid="m1").save(self.projects / "p/s.jsonl")
        self.assertIn("All of these counts agree", self.run_main("compare", "--days", "2")[1])

    def test_agreement_is_said_plainly(self):
        self.assertIn("All of these counts agree", self.run_main("compare", "--days", "2")[1])


class Pages(Case):
    def test_markdown_to_html(self):
        page = self.ua.to_html("# T & U\n\n**Bold** `x`\n\n| A | B |\n| --- | ---: |\n| a | 1 |\n\n1. one\n2. two\n\n- x\n\nend\n")
        for want in ("<title>T &amp; U</title>", "<strong>Bold</strong> <code>x</code>", '<th class="r">B</th>', '<td class="r">1</td>', "<ol>\n<li>one</li>\n<li>two</li>\n</ol>", "<ul>\n<li>x</li>\n</ul>", "<p>end</p>"):
            self.assertIn(want, page)
        self.assertEqual(page.count("<table>"), page.count("</table>"))

    def test_audit_answers_every_question(self):
        Chat("s", self.at()).ask().reply(w1=500000, out=5000, think=4000).save(self.projects / "p/s.jsonl")
        text = self.ua.audit_report(self.snap(), 30, "off in config.json")
        for want in ("By project", "By model", "By part", "By day", "By effort", "## Waste", "## Which work paid off", "## Changes worth making", "## Codex", "No Codex usage was found", "## What this leaves out", "Cloud sessions"):
            self.assertIn(want, text)
        self.assertLessEqual(text.count("- What you might lose:"), 5)
        days = (dt.date.today() - self.a).days + 1
        self.assertIn("in %d days, or" % days, text)

    def test_a_second_copy_does_not_start(self):
        self.run_main("snapshot")
        hold = "import fcntl, sys, time; f = open(sys.argv[1], 'w'); fcntl.lockf(f, fcntl.LOCK_EX); print('held', flush=True); time.sleep(60)"
        with subprocess.Popen([sys.executable, "-c", hold, str(self.data / "lock")], stdout=subprocess.PIPE) as other:
            other.stdout.readline()
            code, _, err = self.run_main("snapshot")
            other.kill()
        self.assertEqual(code, 3)
        self.assertIn("Another usage_audit.py is running", err)
        self.assertIn("skipped snapshot: another run holds the lock", (self.data / "log.txt").read_text())

    def test_ledger_is_a_normal_database(self):
        self.run_main("snapshot")
        with contextlib.closing(sqlite3.connect(str(self.data / "ledger.sqlite"))) as con:
            self.assertEqual(con.execute("PRAGMA integrity_check").fetchone()[0], "ok")


HALF = "half \ud83d"  # the first half of an emoji, as cut-off text in JavaScript leaves it


class ReviewCounting(Case):
    def test_half_an_emoji_or_an_odd_type_stops_nothing(self):
        P = self.projects / "p"
        Chat("good", self.at()).ask().reply(out=1).save(P / "good.jsonl")
        c = Chat("half", self.at(), cwd="/home/me/" + HALF, branch=HALF).ask()
        c.tool("Read", {"file_path": "/x/" + HALF}, out=2).raw({"type": "custom-title", "customTitle": HALF, "sessionId": "half"}).save(P / "half.jsonl")
        c = Chat("odd", self.at()).ask().reply(out=4, cwd=7, gitBranch=["x"], effort={"a": 1})
        c.reply(out=8, timestamp=1e300).reply(out=16, timestamp="1999-01-01T00:00:00Z").save(P / "odd.jsonl")
        Chat("name", self.at()).ask().reply(out=32).save(P / os.fsdecode(b"name\xff.jsonl"))
        self.assertEqual(self.run_main("weekly", "--scheduled", "--no-github")[0], 0)
        L = self.ledger()
        self.assertEqual(sorted(v.tout for v in self.sum(L, "s.sid").values()), [1, 2, 4, 32])
        self.assertEqual(L.one("SELECT count(*) FROM file WHERE error<>''"), 0)
        self.assertEqual(self.run_main("doctor")[0], 0)

    def test_a_file_that_cannot_be_stored_is_listed_and_the_rest_goes_on(self):
        for sid in ("a", "b", "c"):
            Chat(sid, self.at(), cwd="/home/me/" + sid).ask().reply(out=5).save(self.projects / ("p/%s.jsonl" % sid))
        real = self.ua.store_claude

        def store(L, P, label):
            real(L, P, label)
            if P["sid"] == "b":
                raise ValueError(CANARY)

        self.ua.store_claude = store
        L = self.snap()
        self.assertEqual(set(self.sum(L, "s.sid")), {"a", "c"})
        self.assertEqual(L.q("SELECT rel, error FROM file WHERE error<>''"), [("p/b.jsonl", "not stored: ValueError")])
        self.assertEqual(set(self.sum(L, "p.project")), {"a", "c"})  # ids handed out while storing b were taken back

    def test_one_hour_writes_with_an_advisor(self):
        split = lambda n: {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": n}  # noqa: E731
        it = [{"type": "message", "cache_creation": split(1000)}, {"type": "advisor_message", "model": "claude-fable-5-2", "output_tokens": 5}, {"type": "message", "cache_creation": split(2000)}]
        Chat("s", self.at()).ask().reply(usage={"cache_creation_input_tokens": 3000, "cache_creation": split(1000), "iterations": it}).save(self.projects / "p/s.jsonl")
        s = self.sum(self.snap(), "mo.s")[OPUS]
        self.assertEqual((s.cw5, s.cw1), (0, 3000))

    def test_a_write_labelled_in_only_one_copy_counts_once(self):
        bare = {"cache_creation_input_tokens": 1000, "cache_creation": None}
        Chat("s", self.at()).ask().reply(usage=bare, mid="m1").reply(w1=1000, mid="m1").reply(usage=bare, mid="m2").save(self.projects / "p/s.jsonl")
        Chat("t", self.at(1)).ask().reply(w1=1000, mid="m2").save(self.projects / "p/t.jsonl")
        s = self.all(self.snap())
        self.assertEqual((s.cw5, s.cw1), (0, 2000))

    def test_fast_mode_of_older_models(self):
        self.assertAlmostEqual(self.ua.rate("claude-opus-4-6", flags=self.ua.FAST)[4] * 1e6, 150)
        self.assertAlmostEqual(self.ua.rate("claude-opus-4-8", flags=self.ua.FAST)[4] * 1e6, 50)


A, B, C, D, E = (1000, 600, 50, 20), (2000, 1500, 70, 30), (500, 400, 10, 0), (900, 100, 90, 0), (700, 0, 9, 0)
THREAD, SECOND = "01a0cc9d-d8d1-8741-ae93-971c986041a1", "01a0ddae-e9e2-7852-bfa4-a82da97152b2"


class ReviewCodex(Case):
    def roll(self, name, sid, events, parent=None, start=0, end=None, meta=None):
        """events: (minute, usage), (minute, "compact", response id) or (minute, "tier", name)"""
        at = lambda m: iso(self.at() + dt.timedelta(minutes=m))  # noqa: E731
        f = lambda v: dict(zip(("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens"), v))  # noqa: E731
        rows = [{"type": "session_meta", "timestamp": at(start), "payload": dict({"id": sid, "cwd": "/home/me/cx"}, **dict({"forked_from_id": parent} if parent else {}, **(meta or {})))},
                {"type": "turn_context", "timestamp": at(start), "payload": {"model": "gpt-6.2-sol", "effort": "high"}}]
        for e in events:
            if e[1] == "compact":
                rows.append({"type": "token_usage_record", "timestamp": at(e[0]), "payload": {"response_id": e[2], "usage": f((400, 100, 40, 0))}})
                rows.append({"type": "compacted", "timestamp": at(e[0]), "payload": {"compaction_response_id": e[2]}})
            elif e[1] == "tier":
                rows.append({"type": "event_msg", "timestamp": at(e[0]), "payload": {"type": "thread_settings_applied", "thread_settings": {"service_tier": e[2]}}})
            else:
                rows.append({"type": "event_msg", "timestamp": at(e[0]), "payload": {"type": "token_count", "info": {"last_token_usage": f(e[1])}}})
        p = self.home / (".codex/sessions/2026/12/14/%s.jsonl" % name)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("".join(json.dumps(r) + "\n" for r in rows))
        t = (self.at() + dt.timedelta(minutes=end if end is not None else events[-1][0])).timestamp()
        os.utime(str(p), (t, t))

    def totals(self):
        o = self.ua.codex_totals(self.snap(), 0, 99999999)["gpt-6.2-sol"]
        self.assertEqual(sum(int(r["total_tokens"]) for r in self.days_csv()), sum(o[1:5]))
        return o[0], o[4]

    def test_a_parent_written_after_its_fork(self):
        self.roll("child", "child", [(1, A), (2, B), (6, C)], parent="parent", start=5)
        self.assertEqual(self.totals(), (3, 130))  # the parent is not there yet: everything counts
        self.roll("parent", "parent", [(1, A), (2, B), (60, D)])
        self.assertEqual(self.totals(), (4, 220))  # corrected, in the CSV as well

    def test_a_fork_with_only_the_latest_events(self):
        self.roll("parent", "parent", [(1, A), (2, B), (3, D), (60, E)])
        self.roll("child", "child", [(6, B), (6, D), (70, C)], parent="parent", start=5)
        self.assertEqual(self.totals()[0], 5)

    def test_a_second_file_of_the_same_thread(self):
        self.roll("rollout-2026-12-14T12-00-00-" + THREAD, THREAD, [(1, A), (2, B)])
        self.roll("rollout-2026-12-14T13-00-00-%s_%s" % (THREAD, SECOND), THREAD, [(60, D)], parent="parent")
        self.assertEqual(self.totals(), (3, 210))

    def test_history_kept_by_reference_is_not_a_copy(self):
        self.roll("parent", "parent", [(1, A)])
        self.roll("child", "child", [(6, A)], parent="parent", start=5, meta={"history_base": {"thread_id": "parent"}})
        self.assertEqual(self.totals()[0], 2)

    def test_a_copied_compaction_counts_once(self):
        self.roll("parent", "parent", [(1, A), (2, "compact", "r1")])
        self.roll("child", "child", [(1, A), (2, "compact", "r1"), (9, C)], parent="parent", start=5)
        self.assertEqual(self.totals(), (3, 50 + 40 + 10))

    def test_fast_and_flex_tiers(self):
        self.roll("s", "s", [(1, (0, 0, 1000, 0)), (2, "tier", "fast"), (3, (0, 0, 1000, 0)), (4, "tier", "flex"), (5, (0, 0, 1000, 0))])
        o = self.ua.codex_totals(self.snap(), 0, 99999999)["gpt-6.2-sol"]
        self.assertAlmostEqual(o[6], 1000 * 10 * (1 + 2 + 0.5) / 1e6)


class ReviewTruth(Case):
    week, verdict_for = Weekly.week, Weekly.verdict_for

    def team(self, sid, day, n, cmds=(), edit=False, wf=False, out=300000):
        c = Chat(sid, self.at(day)).ask().reply()
        if edit:
            c.tool("Edit", {"file_path": "/x", "old_string": "a", "new_string": "b"})
        for k in cmds:
            c.tool("Bash", {"command": k})
        c.save(self.projects / ("p/%s.jsonl" % sid))
        for i in range(n):
            a = Chat(sid, self.at(day), side=True, agent="%s%d" % (sid, i)).tool("Edit", {"file_path": "/y%d" % i, "old_string": "a", "new_string": "b"}, out=out) if wf else \
                Chat(sid, self.at(day), side=True, agent="%s%d" % (sid, i)).reply(out=out)
            a.save(self.projects / ("p/%s/subagents/%sagent-%s%d.jsonl" % (sid, "workflows/wf_1/" if wf else "", sid, i)))

    def test_fetching_and_committing_are_not_changed_files(self):
        self.team("review", 1, 5, ["git fetch origin && git diff origin/main...HEAD"])
        self.team("fix", 1, 5, ["git add x", "git commit -m x", "git push"], edit=True)
        L = self.snap()
        M = self.ua.measure(L, self.d0, self.d1)
        names = dict(L.q("SELECT key, sid FROM session"))
        self.assertEqual(([names[x[4]] for x in M["small_jobs"]], [names[x[4]] for x in M["no_edits"]]), (["fix"], ["review"]))

    def test_the_verdict_on_workflows_never_goes_below_zero(self):
        self.team("a", -7, 3, wf=True, out=1000000)
        self.team("b", 1, 4, edit=True)
        L = self.snap()
        self.ua.weekly_report(L, self.ua.week_name(self.a - dt.timedelta(days=7)), "hand", "off")
        self.assertEqual(L.q("SELECT rule FROM tip"), [("workflows",)])
        self.assertIn("It probably helped: that cost was 100% of the week before ($60) and 0% of this week ($0).", self.ua.weekly_report(L, self.ua.week_name(self.a), "hand", "off"))

    def test_a_busy_server_is_not_a_plan_limit(self):
        k = lambda t: self.ua.limit_kind({"content": [{"type": "text", "text": t}]})  # noqa: E731
        self.assertEqual([k("API Error: Server is temporarily limiting requests (not your usage limit) · Rate limited"), k("API Error: Rate limit reached"),
                          k("API Error: Request rejected (429) · this may be a temporary capacity issue"), k("You've hit your weekly limit · resets 4am")], [None, None, None, "weekly"])

    def test_an_own_edit_between_two_looks(self):
        c, f = Chat("s", self.at(1)), {"file_path": "/x.py"}
        c.ask("look").tool("Read", f).tool("Read", f).ask("I changed it, look again").tool("Read", f).save(self.projects / "p/s.jsonl")
        self.assertEqual(self.snap().q("SELECT rep FROM tool ORDER BY ms"), [(0,), (1,), (2,)])

    def test_a_busier_week_is_not_called_a_success(self):
        Chat("x", self.at(1), cwd="/home/me/other").ask().reply(w1=20000, out=2000000).save(self.projects / "q/x.jsonl")
        self.assertIn("No clear change: that cost was 47% of the week before", self.verdict_for(400, 480))

    def test_waste_of_a_week_stops_at_its_end(self):
        for i in range(2):
            c = Chat("s%d" % i, self.at(6, 23, 50)).ask().tool("Bash", {"command": "npm test"}, result="x" * 100000, tin=0, w1=40000, out=10)
            c.reply(tin=0, cr=40000, out=10).wait(1200)
            for _ in range(300):
                c.reply(tin=0, cr=70000, out=10, secs=1)
            c.save(self.projects / ("p/s%d.jsonl" % i))
        M = self.ua.measure(self.snap(), self.d0, self.d1)
        self.assertEqual(M["all"].calls, 4)
        self.assertAlmostEqual(M["start"][0][2], 2 * 40000 * (8 + 0.2) / 1e6)  # carried through one later call, not 301
        self.assertAlmostEqual(M["bigout"][0], 2 * 100000 / self.ua.CHARS_PER_TOKEN * (5 + 0.2) / 1e6)
        for t in self.ua.ideas(M):
            self.assertLess(t["saving"], M["all"].usd)

    def test_a_fork_gets_no_credit_for_its_parents_pull_request(self):
        parent = Chat("parent", self.at()).ask().tool("Bash", {"command": "gh pr create"}, result="https://github.com/me/one/pull/7", w1=1000)
        parent.raw({"type": "pr-link", "prUrl": "https://github.com/me/one/pull/7", "sessionId": "parent", "timestamp": iso(parent.t)})
        fork = Chat("fork", self.at())
        fork.lines = [dict(x, sessionId="fork", **({"forkedFrom": {"sessionId": "parent", "messageUuid": "u"}} if x["type"] != "pr-link" else {})) for x in parent.lines]
        fork.t = parent.t
        fork.wait(50).ask().reply(w1=900000).save(self.projects / "p/fork.jsonl", self.at(0, 13))
        parent.wait(9000).ask().reply().save(self.projects / "p/parent.jsonl", self.at(0, 15))
        L = self.snap()
        self.assertEqual({r["sid"]: r["sure"] for r in self.ua.session_results(L, self.d0, self.d1)}, {"fork": "none", "parent": "exact"})

    def test_merges_that_did_not_happen(self):
        def one(sid, cmd, **more):
            Chat(sid, self.at(), cwd=self.one).ask().tool("Bash", {"command": cmd}, **more).save(self.projects / ("p/%s.jsonl" % sid))

        self.one = Results.repo(self, "one", "me/one")
        one("failed", "gh pr merge 12 --squash", result="X not mergeable", err=True)
        one("queued", "gh pr merge 13 --auto")
        one("merged", "gh pr merge --squash 14")
        L = self.snap()
        L.con.execute("INSERT INTO asked VALUES('me/one', 1500000000000, 1)")  # GitHub was asked long before these sessions
        L.con.commit()
        self.assertEqual({r["sid"]: r["found"] for r in self.ua.session_results(L, self.d0, self.d1)},
                         {"failed": "no files changed (research, planning or review)", "queued": "PR #13, merge not checked", "merged": "PR #14 merged"})
        Chat("pushed", self.at(), cwd=self.one).ask().tool("Bash", {"command": "git push"}).save(self.projects / "p/pushed.jsonl")
        L = self.snap()
        self.assertEqual({r["sid"]: r["found"] for r in self.ua.session_results(L, self.d0, self.d1)}["pushed"], "pushed; GitHub not checked")

    def test_the_fixed_sentences_are_true(self):
        for i, said in enumerate(("weekly", "session", "Opus")):
            Chat("s%d" % i, self.at(i)).ask().reply().limit("You've hit your %s limit" % said).save(self.projects / ("p/s%d.jsonl" % i))
        L, week = self.snap(), self.ua.last_full_week()
        text = self.ua.weekly_report(L, week, "hand", self.ua.ask_github(L, [], 0))
        self.assertIn("| Days that hit a plan limit | 3 | 0 |", text)
        self.assertNotIn("| Pull requests merged |", text)
        self.assertIn("- Merged pull requests: no GitHub repository was used in this period.", text)
        self.assertIn("no change would clearly save $0.50", text)

    def test_the_monthly_pace_counts_idle_days(self):
        now = dt.datetime.now().astimezone()
        for back in (60, 2):
            Chat("s%d" % back, now - dt.timedelta(days=back)).ask().reply(tin=0, out=1000000).save(self.projects / ("p/s%d.jsonl" % back))
        text = self.ua.audit_report(self.snap(), 30, "off")
        self.assertIn("**About $20 of usage at API prices in 30 days, or $20 a month at this pace.**", text)

    def test_agents_that_write_through_the_shell_are_not_read_only(self):
        for name, cmd in (("w", "cat > x.py <<'EOF'\nx\nEOF"), ("s", "sed -i s/a/b/ x"), ("g", "git commit -am x"), ("r", "grep -rn x . | head")):
            Chat("s", self.at(), side=True, agent=name).tool("Bash", {"command": cmd}, w5=100000).save(self.projects / ("p/s/subagents/agent-%s.jsonl" % name))
        self.assertEqual(self.ua.measure(self.snap(), self.d0, self.d1)["readonly"][2], 1)

    def test_a_look_while_something_runs_is_not_a_wasted_one(self):
        f = {"file_path": "/home/me/proj/a.py"}
        for sid, name, inp in (("bg", "Bash", {"command": "npm run build", "run_in_background": True}), ("agent", "Agent", {"prompt": "x"}), ("mcp", "mcp__editor__replace", {"x": 1}), ("wait", "Bash", {"command": "sleep 9; tail x"})):
            c = Chat(sid, self.at()).ask()
            if sid in ("mcp", "wait"):
                c.tool("Read", f)
            c.tool(name, inp)
            c.tool(name, inp) if sid == "wait" else c.tool("Read", f)
            if sid not in ("mcp", "wait"):
                c.tool("Read", f)
            c.save(self.projects / ("p/%s.jsonl" % sid))
        self.assertEqual(dict(self.snap().q("SELECT rep, count(*) FROM tool WHERE rep>0 GROUP BY 1")), {2: 3})

    def flags_of(self, tool, cmd):
        return self.ua.tool_row({"name": tool, "input": {"command": cmd}}, self.ua.Ctx())["flags"]

    def test_words_in_quotes_and_comments_are_not_commands(self):
        u = self.ua
        cases = {'grep -rn "git push" docs/': u.READ, 'rg "git reset --hard|npm run deploy" .': u.READ, 'rg "sleep 5" src': u.READ,
                 'git commit -m "docs: explain git reset --hard and npm run deploy"': u.COMMIT, "# don't git push yet\ncat a": u.READ, "cat a  # then rm b": u.READ,
                 "# don't stop\ngit push\necho 'done'": u.PUSH, 'bash -lc "cd x && git push"': u.PUSH, "wsl.exe -d Ubuntu -e bash -lc 'git commit -m \"rm x\"'": u.COMMIT,
                 'python3 -c "print(1 > 0)"': 0, "echo it\\'s; git push": u.PUSH, "echo $((1 << n))\ngit push": u.PUSH, 'git -C "/a b" status': u.READ}
        self.assertEqual({c: self.flags_of("Bash", c) for c in cases}, cases)

    def test_commands_that_change_files(self):
        u, changes = self.ua, self.ua.CHANGES
        yes = ["for f in a b; do rm $f; done", "ls *.o | xargs -0 -n 1 rm -f", "find . -name x -delete", "find . -name x -exec rm {} \\;", "(cd x && rm y)", "sed -Ei s/a/b/ f", "sed -i.bak s/a/b/ f",
               "perl -pi -e 's/a/b/' f", "git stash", "git merge main", "python3 - <<'EOF'\nfrom pathlib import Path\nPath('a').write_text('b')\nEOF", "python3 -c \"open(os.path.join(a, b), 'w')\"",
               "node -e 'fs.writeFileSync(a, b)'"]
        no = ["git fetch origin && git diff origin/main...HEAD", "git branch --show-current", "git remote -v", "git merge-base HEAD origin/main", "git worktree list", "git stash list",
              "git config --get user.name", "git add x", "gh pr diff 5", "cat a > /dev/null", "find . -name x -exec grep y {} +", "sed -n 1,5p file-i", "python3 -c \"print(open('a').read())\"",
              "grep -n 'write_text(' a.py", "npm test"]
        self.assertEqual([c for c in yes if not self.flags_of("Bash", c) & changes], [])
        self.assertEqual([c for c in no if self.flags_of("Bash", c) & changes], [])
        yes = ["Set-Content -Path a.txt -Value 'x'", "Remove-Item a.txt", "New-Item b -ItemType File", "'x' | Out-File a.txt", "Copy-Item a b", "gci *.o | ForEach-Object { Remove-Item $_ }",
               "[System.IO.File]::WriteAllText('a', 'b')", "'x' > a.txt", "git push"]
        no = ["Get-Content a.txt 2>$null", "Get-ChildItem C:\\x\\ | Select-String foo", "git status > $null", "$x = Get-Content a.txt", "Select-String \"Remove-Item\" *.ps1", "Get-Content \"C:\\dir\\\" # rm x",
              "@'\nRemove-Item 'a'\n'@ | Write-Output"]
        self.assertEqual([c for c in yes if not self.flags_of("PowerShell", c) & changes], [])
        self.assertEqual([c for c in no if self.flags_of("PowerShell", c) & changes], [])
        self.assertTrue(self.flags_of("PowerShell", "Get-Content a.txt | Select-Object -First 5") & u.READ)

    def test_a_look_after_something_ran_is_not_a_wasted_one(self):
        c, f = Chat("s", self.at()).ask(), {"file_path": "/home/me/proj/a.py"}
        for cmd in ("tail build.log", "npm run build", "tail build.log"):
            c.tool("Bash", {"command": cmd})
        c.tool("Read", f).tool("Bash", {"command": "sed -i s/a/b/ a.py"}).tool("Read", f).tool("Bash", {"command": "git status"}).tool("Read", f)
        c.save(self.projects / "p/s.jsonl")
        self.assertEqual(dict(self.snap().q("SELECT rep, count(*) FROM tool WHERE rep>0 GROUP BY 1")), {2: 2, 1: 1})


class ReviewWeekly(Case):
    week = Weekly.week

    def setUp(self):
        Case.setUp(self)
        self.me = self.win / "me"
        (self.me / ".claude").mkdir(parents=True)
        self.week(0, 300, 500)
        self.copies = self.me / "usage-audit"

    def go(self):
        code = self.run_main("weekly", "--scheduled", "--no-github")
        with contextlib.closing(sqlite3.connect(str(self.data / "ledger.sqlite"))) as con:
            return code[0], con.execute("SELECT ok, note FROM run ORDER BY id DESC LIMIT 1").fetchone()

    def test_a_page_that_did_not_arrive_is_sent_again(self):
        real = shutil.copyfile

        def no_html(a, b):
            if "latest.html" in b:
                raise PermissionError(b)
            return real(a, b)

        shutil.copyfile = no_html
        try:
            code, (ok, note) = self.go()
        finally:
            shutil.copyfile = real
        self.assertEqual((code, ok), (1, 0))
        self.assertIn("could not be copied", note)
        self.assertEqual(self.go()[1], (1, "report %s written and copied to Windows" % self.ua.last_full_week()))
        self.assertTrue((self.copies / "latest.html").exists())
        self.assertEqual(self.go()[1], (1, "nothing due"))

    def test_a_table_open_in_excel_does_not_hold_up_the_page(self):
        (self.copies / "weekly_totals.csv").mkdir(parents=True)  # cannot be overwritten
        self.assertEqual(self.go()[1][0], 1)
        self.assertTrue((self.copies / "latest.html").exists())
        self.assertTrue((self.copies / "ledger.sqlite.gz").exists())
        self.assertIn("not copied to Windows: weekly_totals.csv", (self.data / "log.txt").read_text())

    def test_a_missing_windows_drive_is_noticed(self):
        Chat("w", self.at(1)).ask().reply(out=7).save(self.me / ".claude/projects/p/w.jsonl")
        self.go()
        L = self.ledger()
        L.con.execute("DELETE FROM done")
        L.con.commit()
        self.win.rename(self.tmp / "away")
        code, (ok, note) = self.go()
        self.assertEqual((code, ok), (1, 0))
        self.assertIn("Windows drive could not be reached", note)
        self.assertIn("missing now", (self.data / ("reports/%s.md" % self.ua.last_full_week())).read_text())
        (self.tmp / "away").rename(self.win)
        self.assertEqual(self.go()[1][0], 1)

    def drive(self, there):
        (self.tmp / "away").rename(self.win) if there else self.win.rename(self.tmp / "away")

    def pages(self):
        return sorted(p.name for p in self.copies.glob("2*.html"))

    def test_a_drive_that_is_missing_on_the_first_scheduled_run(self):
        os.environ["WSL_DISTRO_NAME"] = "Ubuntu"
        self.fake("powershell.exe", 'print(\'{"state":"Ready"}\')')
        self.assertEqual(self.run_main("schedule", "on", "--yes")[0], 0)
        self.drive(False)
        self.assertEqual(self.go()[0], 1)
        self.drive(True)
        self.assertEqual(self.go()[0], 0)
        self.assertEqual(self.pages(), [self.ua.last_full_week() + ".html"])

    def test_a_file_that_was_away_for_a_moment_is_read_later(self):
        Chat("w", self.at(1)).ask().reply(tin=0, out=1000000).save(self.me / ".claude/projects/p/w.jsonl")
        real = self.ua.read_job

        def dropped(job):
            self.drive(False)
            out = real(job)
            self.drive(True)
            return out

        self.ua.read_job = dropped
        self.run_main("snapshot")
        self.ua.read_job = real
        L = self.ledger()
        self.assertEqual(L.q("SELECT error FROM file WHERE rel='p/w.jsonl'"), [("OSError: FileNotFoundError",)])
        lost = self.all(L).tout
        self.run_main("snapshot")
        self.assertEqual(self.all(self.ledger()).tout, lost + 1000000)
        self.assertEqual(self.ledger().one("SELECT count(*) FROM file WHERE error<>''"), 0)

    def test_the_first_week_is_not_lost_when_its_copy_fails(self):
        first, nxt = self.ua.last_full_week(), self.ua.week_name(self.a + dt.timedelta(days=7))
        self.copies.write_text("in the way")
        self.assertEqual(self.go()[0], 1)
        self.copies.unlink()
        self.ua.last_full_week = lambda: nxt
        self.assertEqual(self.go()[1], (1, "report %s, %s written and copied to Windows" % (first, nxt)))
        self.assertEqual(self.pages(), [first + ".html", nxt + ".html"])

    def test_weeks_written_while_the_clock_was_ahead_come_again(self):
        real, ahead = self.ua.last_full_week(), self.ua.week_name(self.a + dt.timedelta(days=7))
        self.go()
        L = self.ledger()
        L.con.execute("INSERT INTO done VALUES(?, ?)", (ahead, (dt.datetime.now() + dt.timedelta(days=14)).isoformat(timespec="seconds")))
        L.con.commit()
        self.assertEqual(self.go()[1], (1, "nothing due"))
        self.ua.last_full_week = lambda: ahead
        self.assertEqual(self.ua.weeks_due(L), [ahead])
        self.assertEqual([r[0] for r in L.q("SELECT week FROM done")], [real])

    def test_very_old_weeks_are_named_in_the_log(self):
        L = self.ledger()
        name = lambda n: self.ua.week_name(self.a - dt.timedelta(days=7 * n))  # noqa: E731
        L.con.execute("INSERT INTO done VALUES(?, '')", (name(30),))
        L.con.commit()
        self.assertEqual(self.go()[0], 0)
        self.assertIn("not written: %s to %s, more than 26 weeks ago" % (name(29), name(26)), (self.data / "log.txt").read_text())
        self.assertEqual(len(self.pages()), 26)
        self.assertEqual(self.go()[1], (1, "nothing due"))

    def test_a_killed_run_is_reported_by_the_next_one(self):
        L = self.ledger()
        L.con.execute("INSERT INTO run(started, how, command) VALUES('2026-12-21 09:10:00', 'schedule', 'weekly')")
        L.con.commit()
        self.assertIn("2026-12-21 09:10 weekly by the schedule: FAILED, killed or shut down before it finished", self.run_main("doctor")[1])
        self.assertIn("FAILED weekly, started 2026-12-21 09:10:00", (self.data / "log.txt").read_text())

    def test_your_choices_are_never_ignored(self):
        self.data.mkdir()
        (self.data / "config.json").write_text('{"windows_copy": false, "github": false,}')
        code, _, err = self.run_main("snapshot")
        self.assertEqual(code, 1)
        self.assertIn("config.json could not be read", err)
        (self.data / "config.json").write_text('\ufeff{"windows_copy": false}', encoding="utf-8")
        self.assertEqual(self.run_main("snapshot")[0], 0)
        self.assertFalse(self.copies.exists())
        (self.data / "prices.json").write_text('{"claude-opus-5-6": 4}')
        self.ua._override = None  # as in a new run
        self.assertEqual(self.run_main("report", "--no-github")[0], 1)

    def test_a_copy_that_failed_is_not_called_a_copy(self):
        self.copies.write_text("in the way")
        code, out, _ = self.run_main("snapshot")
        self.assertIn("Not copied to Windows: weekly_totals.csv", out)
        self.assertNotIn("with a copy", out)
        code, out, err = self.run_main("weekly", "--no-github")
        self.assertEqual((code, "Windows copy" in out), (1, False))
        self.assertIn("could not be copied to Windows", err)

    def test_a_copy_never_waits_for_a_write_of_its_own(self):
        L = self.snap()
        L.put("x", "still open")
        t = time.time()
        self.assertEqual(self.ua.copy_to_windows(L)[1], [])
        self.assertLess(time.time() - t, 5)

    def test_a_full_windows_disk_leaves_the_earlier_copy_alone(self):
        self.run_main("snapshot")
        before, real = (self.copies / "daily_totals.csv").read_bytes(), shutil.copyfile

        def full(a, b):
            open(b, "w").close()
            raise OSError(28, "No space left on device")

        self.assertTrue(before)
        shutil.copyfile = full
        try:
            self.run_main("snapshot")
        finally:
            shutil.copyfile = real
        self.assertEqual((self.copies / "daily_totals.csv").read_bytes(), before)
        self.assertEqual(list(self.copies.glob("*.tmp")), [])

    def test_a_report_by_hand_reads_first_and_does_not_replace_the_weekly_one(self):
        self.run_main("snapshot")
        L = self.ledger()
        L.put("last_snapshot", self.b.isoformat() + "T20:00:00")
        L.con.commit()
        Chat("late", self.at(6, 23)).ask().reply(tin=0, out=1000000).save(self.projects / "p/late.jsonl")
        out = self.run_main("report", "--no-github")[1]
        self.assertIn("Sun $20", out)
        self.assertIn("written and copied", self.go()[1][1])

    def test_every_missed_week_reaches_windows(self):
        L = self.ledger()
        w = [self.ua.week_name(self.a - dt.timedelta(days=7 * i)) for i in range(4)]
        L.con.execute("INSERT INTO done VALUES(?, '')", (w[3],))
        L.con.commit()
        self.go()
        self.assertEqual(sorted(p.name for p in self.copies.glob("20*.html")), [x + ".html" for x in w[2::-1]])
        self.assertIn(self.ua.span(self.a, self.b), (self.copies / "latest.html").read_text("utf-8"))

    def test_a_killed_run_leaves_no_lock_and_no_processes(self):
        code = ("import importlib, multiprocessing, sys, time\nsys.path.insert(0, %r)\nu = importlib.import_module(%r)\n"
                "def store(*a):\n    print(*[p.pid for p in multiprocessing.active_children()], flush=True)\n    time.sleep(60)\n"
                "u.store, u.POOL_FROM, sys.argv = store, 0, ['x', 'snapshot']\nu.main()" % (str(SCRIPT.parent), SCRIPT.stem))
        with subprocess.Popen([sys.executable, "-B", "-c", code], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as p:
            workers = p.stdout.readline().split()
            self.assertEqual(self.run_main("snapshot")[0], 3)
            p.kill()
        self.assertEqual(self.run_main("snapshot")[0], 0)
        alive = lambda: [w for w in workers if os.path.exists("/proc/%d/fd" % int(w)) and "(python" in Path("/proc/%d/stat" % int(w)).read_text() and ") Z " not in Path("/proc/%d/stat" % int(w)).read_text()]  # noqa: E731
        for _ in range(50):
            if not alive():
                break
            time.sleep(0.1)
        self.assertEqual(alive(), [])

    def test_a_ledger_that_cannot_be_opened_is_logged(self):
        self.data.mkdir(exist_ok=True)
        (self.data / "ledger.sqlite").write_text("not a database" * 100)
        with self.assertRaises(sqlite3.DatabaseError):
            self.run_main("weekly", "--scheduled")
        self.assertIn("the ledger could not be opened", (self.data / "log.txt").read_text())


class ReviewSchedule(Schedule):
    def ps1(self):
        return (self.win / "me/usage-audit/schedule.ps1").read_text("utf-8-sig")

    def test_the_chosen_time_and_browser_setting_are_kept(self):
        os.environ["WSL_DISTRO_NAME"] = "Ubuntu"
        self.assertEqual(self.run_main("schedule", "on", "--yes", "--at", "20:30", "--no-open")[0], 0)
        self.assertNotIn("--open", self.ps1())
        self.ua.time = type("T", (), {"sleep": staticmethod(lambda s: self.started())})
        self.assertEqual(self.run_main("schedule", "test")[0], 0)
        self.assertIn("-At '20:30'", self.ps1())
        self.assertIn("at 20:30", self.run_main("schedule", "show")[1])
        self.assertIn("nothing.", self.run_main("schedule", "show")[1])
        self.assertIn("at 07:00", self.run_main("schedule", "show", "--at", "07:00")[1])
        self.assertEqual(self.run_main("schedule", "on", "--yes", "--at", "25:00")[0], 2)

    def started(self):
        with contextlib.closing(sqlite3.connect(str(self.data / "ledger.sqlite"))) as con, con:
            con.execute("INSERT INTO run(started, ended, how, command, ok, note) VALUES('a', 'b', 'schedule', 'weekly', 1, 'x')")

    def test_a_test_that_never_reports_back_ends_early(self):
        os.environ["WSL_DISTRO_NAME"] = "Ubuntu"
        naps = []
        self.ua.time = type("T", (), {"sleep": staticmethod(naps.append)})
        code, out, _ = self.run_main("schedule", "test")
        self.assertEqual(code, 1)
        self.assertIn("FAILED", out)
        self.assertLess(sum(naps), 400)
        self.assertFalse((self.data / "make-report-now").exists())
        self.assertTrue((self.tmp / "ps.log").read_text().endswith("-Do settle\n"))

    def test_a_test_of_a_long_run_is_not_a_failure(self):
        os.environ["WSL_DISTRO_NAME"] = "Ubuntu"
        self.fake("powershell.exe", 'print(\'{"state":"Running","last":"x","result":267009,"next":"y"}\')')
        self.ua.time = type("T", (), {"sleep": staticmethod(lambda s: None)})
        code, out, _ = self.run_main("schedule", "test")
        self.assertEqual(code, 4)
        self.assertIn("still running", out)
        self.assertNotIn("FAILED", out)

    def test_impossible_arguments_are_refused(self):
        for args in (("report", "--week", "2025-W53"), ("report", "--week", "51"), ("schedule", "show", "--at", "9"), ("audit", "--days", "0")):
            self.assertEqual(self.run_main(*args)[0], 2)

    def test_it_can_be_removed_when_copies_are_off(self):
        os.environ["WSL_DISTRO_NAME"] = "Ubuntu"
        self.data.mkdir()
        (self.data / "config.json").write_text('{"windows_copy": false}')
        self.assertEqual(self.run_main("schedule", "off")[0], 0)

    def test_nothing_to_test_before_it_is_on(self):
        os.environ["WSL_DISTRO_NAME"] = "Ubuntu"
        self.fake("powershell.exe", 'print(\'{"state":"not installed"}\')')
        code, _, err = self.run_main("schedule", "test")
        self.assertEqual(code, 1)
        self.assertIn("not turned on yet", err)
        self.assertFalse((self.data / "make-report-now").exists())


class ReviewPrivacy(Case):
    def test_passwords_in_titles(self):
        for title, secret in (("fix postgres://admin:hunter2secret@localhost:5432/app login", "hunter2"), ("redis://:S3cretPw@cache:6379", "S3cret"), ("PGPASSWORD=S3cretPw9 psql", "S3cret"),
                              ("password is Tr0ub4dor&3", "Tr0ub"), ("deploy with token abcd1234efgh5678", "abcd"), ("sk_live_51Habcdefgh", "51Ha"), ("ASIAIOSFODNN7EXAMPLE", "FODNN"),
                              ("API_KEY: hello", "hello"), ("bob@intranet asks", "bob")):
            self.assertNotIn(secret, self.ua.short_title(title))
        for title in ("Where do my tokens go this week?", "Add token counting to the overlay", "Fix PR #12 on my-website", "Password reset page"):
            self.assertEqual(self.ua.short_title(title), title)

    def test_odd_tool_names_and_repositories_are_not_kept(self):
        c = Chat("s", self.at()).ask().tool('Bash" command="curl -u %s host' % CANARY, {})
        c.tool("mcp__github__merge_pull_request", {"owner": "me", "repo": "words " + CANARY, "pullNumber": 4}).tool("mcp__github__merge_pull_request", {"owner": "me", "repo": "one", "pullNumber": 5})
        c.save(self.projects / "p/s.jsonl")
        L = self.snap()
        self.assertEqual(L.q("SELECT repo, num FROM pr"), [("me/one", 5)])
        self.assertNotIn(CANARY, json.dumps(L.q("SELECT s FROM name")))

    def test_odd_commands_take_no_time(self):
        t = time.time()
        for cmd in ("git " + "-C " * 5000 + "x", "git " + "--a " * 5000 + "x", "gh pr merge " + "--a " * 5000 + "x", "<<\n" * 60000, "git -c a='" * 2000, "vercel " * 2800, "sh -c 'a' " * 2000, "sh " * 60 + "' '" * 6000,
                    "python " + "open(" * 40000, "xargs - " * 2500, "find -exec " * 1800, "bash -c \"" * 2000):
            self.ua.tool_row({"name": "Bash", "input": {"command": cmd}}, self.ua.Ctx())
            self.ua.tool_row({"name": "PowerShell", "input": {"command": cmd}}, self.ua.Ctx())
        self.assertLess(time.time() - t, 3)

    def test_a_windows_path_for_the_copy(self):
        self.data.mkdir()
        for given, want in (("C:\\Users\\me\\audit", "/mnt/c/Users/me/audit"), ("D:/x", "/mnt/d/x")):
            (self.data / "config.json").write_text(json.dumps({"windows_copy": given}))
            self.assertEqual(str(self.ua.windows_home()), want)
        (self.data / "config.json").write_text(json.dumps({"windows_copy": "audit"}))
        code, _, err = self.run_main("snapshot")
        self.assertEqual(code, 1)
        self.assertIn("full path", err)


class ReviewAgain(Codex):
    """Findings of the second review."""

    def test_an_advisor_call_that_only_the_last_copy_carries(self):
        full = {"iterations": [{"type": "message", "input_tokens": 10, "output_tokens": 100}, {"type": "advisor_message", "model": OPUS, "input_tokens": 50000, "output_tokens": 4000}]}
        Chat("s", self.at()).ask().reply(mid="m1", out=1).reply(mid="m1", out=100, usage=full).save(self.projects / "p/s.jsonl")
        s = self.all(self.snap())
        self.assertEqual((s.calls, s.tokens), (2, 54110))

    def test_codex_without_a_known_price(self):
        self.roll("s1", [(1000000, 0, 50000, 0)], model="gpt-7-new")
        r = self.ua.weekly_report(self.snap(), self.ua.week_name(self.a), "hand", "off")
        self.assertIn("| Codex (separate), API-equivalent | no price | $0 | – |", r)
        self.assertIn("1 call, 1.1 M tokens. No price is known for gpt-7-new (1.1 M tokens), so those tokens are not in the dollar figure.", r)
        self.assertNotIn("$0 at API prices", r)


for _name in [n for n in dir(Codex) if n.startswith("test_")]:  # only the helpers are shared
    setattr(ReviewAgain, _name, None)


if __name__ == "__main__":
    unittest.main()
