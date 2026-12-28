"""Decisions of host/bin/auto.py with real Git and a fake launcher. No Docker, no network, no agent."""
import contextlib
import fcntl
import io
import json
import os
from pathlib import Path
import runpy
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
BACKLOG = "# Backlog\n## Next\n- [x] done\n- [ ] first\n## Later\n- [ ] not now\n"
STOP = "[autoloop 2026-01-01 00:00:00] stopping: "


@unittest.skipIf(os.getuid() == 0 or os.getgid() == 0, "requires non-root UID and GID")
class Auto(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = h = Path(tmp.name)
        clean = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        environ = patch.dict(os.environ, {**clean, "HOME": str(h)}, clear=True)
        environ.start()
        self.addCleanup(environ.stop)
        (h / ".gitconfig").write_text("[user]\nname = t\nemail = t@example.invalid\n[init]\ndefaultBranch = main\n")
        self.git(h, "init", "-q", "--bare", "origin.git")
        self.git(h, "clone", "-q", "origin.git", "pr")
        self.commit(BACKLOG)
        self.git(h, "clone", "-q", "--bare", "origin.git", "bare")
        self.git(h, "clone", "-q", "origin.git", "prod")
        for name in ("work/.git", "work/.autoloop", "state", ".config/autodeploy", ".config/autoloop/projects",
                     ".config/autoloop/auto"):
            (h / name).mkdir(mode=0o700, parents=True)
        for name in (".config", ".config/autoloop"):
            (h / name).chmod(0o700)
        self.write(".config/autoloop/projects/demo.json", json.dumps({"codex": {
            "workspace": f"{h}/work", "state": f"{h}/state", "image": "sha256:" + "b" * 64}}))
        self.conf = f"REPO={h}/work\nPROD={h}/prod\nBARE={h}/bare\nDENY=\"secret/\"\necho secret-marker\n"
        self.write(".config/autodeploy/demo.conf", self.conf)
        self.write(".config/autoloop/auto/demo.json", '{"branch": "backlog/next"}')
        self.mod = runpy.run_path(str(ROOT / "host/bin/auto.py"))
        self.globals = self.mod["step"].__globals__
        self.calls, self.results = [], []
        self.globals["start"] = self.fake
        self.now = int(time.time())

    def write(self, name, text):
        path = self.home / name
        path.write_text(text)
        path.chmod(0o600)

    def git(self, where, *args):
        return subprocess.check_output(["git", *args], cwd=self.home / where, text=True,
                                       stderr=subprocess.DEVNULL).strip()

    def commit(self, text, ref="main"):
        (self.home / "pr/BACKLOG.md").write_text(text)
        self.git("pr", "add", ".")
        self.git("pr", "commit", "-qm", "backlog")
        self.git("pr", "push", "-qf", "origin", f"HEAD:refs/heads/{ref}")

    def fake(self, name, *options):
        self.assertEqual(name, "demo")
        self.assertEqual(self.state()["status"], "running")
        self.calls.append(options)
        result = self.results.pop(0) if self.results else 0
        if callable(result):
            result = result()
        code, *lines = result if isinstance(result, tuple) else (result,)
        return code, lines

    def state(self):
        return json.loads((self.home / ".local/state/autoloop/demo/state.json").read_text())

    def edit(self, **changes):
        path = self.home / ".local/state/autoloop/demo/state.json"
        path.write_text(json.dumps({**self.state(), **changes}))

    def run_auto(self, *args, code=0):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            result = self.mod["main"](["demo", *args])
        self.assertEqual(result, code, out.getvalue())
        self.assertNotIn("secret-marker", out.getvalue())
        return out.getvalue()

    def refused(self, message):
        with self.assertRaisesRegex(self.mod["Failure"], message):
            self.run_auto()
        self.assertEqual(self.calls, [])

    CYCLE = ("--cycles", "1", "--max-usage", "80")
    IMPORT = ("--import-backlog", "backlog/next")

    def test_one_cycle_per_step(self):
        self.results = [(0, "autoloop: usage before the cycle: 5h 20%, week 3%"), 0]
        self.assertIn("starting one of 1 items", self.run_auto())
        self.assertEqual(self.calls, [self.CYCLE])
        state = self.state()
        self.assertEqual((state["status"], len(state["runs"]), state["usage"]), ("idle", 1, "5h 20%, week 3%"))
        self.assertEqual(self.home.joinpath(".local/state/autoloop/demo/state.json").stat().st_mode & 0o077, 0)
        self.run_auto()
        self.assertEqual(len(self.calls), 2)
        self.assertIn("5h 20%, week 3%", self.run_auto("--status"))

    def test_no_work_starts_nothing(self):
        self.commit(BACKLOG.replace("[ ] first", "[x] first"))
        self.git("prod", "pull", "-q")
        self.assertIn("no work", self.run_auto())
        self.assertEqual(self.calls, [])

    def test_items_follow_the_cycle_rule(self):
        for text, count in (("## Next ##\n  * [ ] a\n+ [ ] b\n- [ ]\n- [x] c\n", 2), ("### Next\n- [ ] a\n", 1),
                            ("##Next\n- [ ] a\n", 0), ("## Next steps\n- [ ] a\n", 0),
                            ("## Next\n#\n- [ ] a\n", 1), ("## Next\n# \n- [ ] a\n", 0)):
            with self.subTest(text=text):
                self.commit(text)
                self.git("prod", "pull", "-q")
                self.assertEqual(self.mod["pending"](str(self.home / "prod")), count)
                awk = (ROOT / "container/codex-cycle.sh").read_text().split("selection=$(awk '")[1].split("' \"$scratch")[0]
                first = subprocess.run(["awk", awk, "BACKLOG.md"], cwd=self.home / "prod", stdout=subprocess.PIPE,
                                       check=True).stdout
                self.assertEqual(bool(first), bool(count))

    def test_import_once_per_tip(self):
        self.commit(BACKLOG.replace("[ ] first", "[x] first"))
        self.git("prod", "pull", "-q")
        self.commit(BACKLOG + "x\n", "backlog/next")

        def imported():
            self.commit(BACKLOG)
            self.git("prod", "pull", "-q")
            return 0
        self.results = [imported]
        self.assertIn("starting one of 1 items", self.run_auto())
        self.assertEqual(self.calls, [self.IMPORT, self.CYCLE])
        self.run_auto()
        self.assertEqual(self.calls[2:], [self.CYCLE])
        self.commit(BACKLOG + "y\n", "backlog/next")
        self.run_auto()
        self.assertEqual(self.calls[3:], [self.IMPORT, self.CYCLE])

    def test_failed_import_is_not_forgotten(self):
        self.commit(BACKLOG + "x\n", "backlog/next")
        self.results = [(1, "autoloop: backlog sync stopped: expected only BACKLOG.md (exit 1)")]
        self.assertIn("expected only BACKLOG.md", self.run_auto(code=1))
        self.assertEqual((self.calls, self.state()["imported"]), ([self.IMPORT], ""))
        self.assertIn("stopped", self.run_auto())
        self.assertEqual(len(self.calls), 1)
        self.assertIn("import: ", self.run_auto("--resume"))
        self.run_auto()
        self.assertEqual(self.calls[1:], [self.IMPORT, self.CYCLE])

    def test_sync_when_the_remote_is_ahead(self):
        self.commit(BACKLOG + "- [ ] more\n")
        self.run_auto()
        self.assertEqual(self.calls, [(*self.CYCLE, "--sync-backlog")])

    def test_usage_limit_waits_and_continues(self):
        reset = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.now + 1800))
        self.results = [(75, STOP + f"the agent usage limit is reached (resets at {reset})", "autoloop: usage limit (exit 75)")]
        self.assertIn("waiting for usage until", self.run_auto())
        state = self.state()
        self.assertEqual((state["status"], state["runs"]), ("waiting", []))
        self.assertLessEqual(abs(state["until"] - self.now - 1860), 3)
        self.assertIn("waiting for usage", self.run_auto())
        self.assertEqual(len(self.calls), 1)
        self.assertIn("Next check of the usage", self.run_auto("--status"))
        # New tasks still get imported while waiting. The wait stays.
        self.commit(BACKLOG + "x\n", "backlog/next")
        self.assertIn("waiting for usage", self.run_auto())
        self.assertEqual((self.calls[1:], self.state()["status"]), ([self.IMPORT], "waiting"))
        self.edit(until=self.now - 1)
        self.run_auto()
        self.assertEqual(self.calls[2:], [self.CYCLE])

    def test_reset_times_are_bounded(self):
        reset = self.mod["reset_of"]
        for text, wait in (("2099-01-01T00:00:00Z", 6 * 3600), ("2001-01-01T00:00:00Z", 60),
                           ("2099-99-01T00:00:00Z", 3600), ("unknown", 3600)):
            self.assertEqual(reset([STOP + f"x (resets at {text})"], self.now), self.now + wait)

    def test_runs_in_five_hours(self):
        self.run_auto()
        self.edit(runs=[self.now - 5 * 3600 - 10] + [self.now - 100] * 8)
        self.run_auto()
        self.assertEqual(len(self.calls), 2)
        self.assertIn("9 runs in the last 5 hours", self.run_auto())
        self.assertEqual(len(self.calls), 2)
        self.write(".config/autoloop/auto/demo.json", '{"branch": "backlog/next", "max_runs": 10, "max_usage": 50}')
        self.run_auto()
        self.assertEqual(self.calls[2:], [("--cycles", "1", "--max-usage", "50")])

    def test_failure_stops_until_resume(self):
        self.results = [(1, STOP + "tests kept failing", "secret-marker\x1b", "autoloop: docker exec failed (exit 1)")]
        self.assertIn("tests kept failing", self.run_auto(code=1))
        for _ in range(2):
            self.run_auto()
        self.assertEqual(len(self.calls), 1)
        self.assertIn("Reason: cycle: tests kept failing; docker exec failed (exit 1)", self.run_auto("--status"))
        self.run_auto("--resume")
        self.run_auto()
        self.assertEqual(len(self.calls), 2)

    def test_busy_is_no_failure(self):
        for result in ((73, "autoloop: workspace or agent profile in use (exit 73)"),
                       (1, "autoloop: backlog sync stopped: deployment busy (exit 1)")):
            self.results = [result]
            self.assertIn("trying again later", self.run_auto())
            self.assertEqual((self.state()["status"], self.state()["runs"]), ("idle", []))

    def test_killed_once_recovers_twice_stops(self):
        self.commit(BACKLOG + "x\n", "backlog/next")
        self.run_auto()
        self.commit(BACKLOG + "y\n", "backlog/next")
        self.edit(status="running", step="cycle")
        self.calls.clear()
        self.run_auto()  # a plain start recovers the leftover branch, so the import has to wait
        self.assertEqual(self.calls, [self.CYCLE])
        self.assertEqual(self.state()["interrupted"], 0)
        self.run_auto()
        self.assertEqual(self.calls[1:], [self.IMPORT, self.CYCLE])
        self.edit(status="running", step="cycle")
        self.results = [130]
        self.run_auto(code=130)
        self.assertEqual(self.state()["status"], "running")
        self.assertIn("interrupted twice", self.run_auto(code=1))
        self.assertEqual((len(self.calls), self.state()["status"]), (4, "stopped"))

    def test_unreadable_state_stops(self):
        self.run_auto()
        for text in ("{", "[]", '{"status": 1}'):
            (self.home / ".local/state/autoloop/demo/state.json").write_text(text)
            self.assertIn("stopped", self.run_auto())
        self.assertEqual(len(self.calls), 1)
        self.run_auto("--resume")
        self.run_auto()
        self.assertEqual(len(self.calls), 2)

    def test_pause_and_lock(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.mod["main"](["--pause"])
        self.assertIn("paused", self.run_auto())
        self.assertIn("paused for all projects", self.run_auto("--status"))
        with contextlib.redirect_stdout(out):
            self.mod["main"](["--unpause"])
        folder = self.home / ".local/state/autoloop/demo"
        folder.mkdir(parents=True, exist_ok=True)
        with (folder / "lock").open("w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            self.assertIn("another step", self.run_auto())
        self.assertEqual(self.calls, [])

    def test_remote_failure_is_temporary(self):
        self.git("bare", "remote", "set-url", "origin", "/nonexistent")
        self.assertIn("trying again later", self.run_auto())
        self.assertEqual(self.calls, [])

    def test_needs_deny(self):
        for deny in ("", 'DENY="  "\n'):
            self.write(".config/autodeploy/demo.conf", self.conf.replace('DENY="secret/"\n', deny))
            self.refused("DENY is empty")

    def test_settings(self):
        path = self.home / ".config/autoloop/auto/demo.json"
        example = json.loads((ROOT / "host/config/auto.example.json").read_text())
        self.write(".config/autoloop/auto/demo.json", json.dumps(example))
        self.assertEqual(self.mod["settings"]("demo"), {"branch": "backlog/next", "max_runs": 9, "max_usage": 80})
        for text in ("{", "[]", "{}", '{"branch": "main"}', '{"branch": "backlog/x y"}', '{"branch": 1}',
                     '{"branch": "backlog/x", "max_runs": 0}', '{"branch": "backlog/x", "max_usage": true}',
                     '{"branch": "backlog/x", "max_usage": 101}', '{"branch": "backlog/x", "other": 1}',
                     '{"branch": "backlog/x", "branch": "backlog/y"}'):
            with self.subTest(text=text):
                self.write(".config/autoloop/auto/demo.json", text)
                self.refused("")
        path.chmod(0o644)
        self.refused("")
        path.unlink()
        self.refused("not enabled")

    def test_status_changes_nothing(self):
        self.assertIn("State: idle", self.run_auto("--status"))
        self.assertFalse((self.home / ".local").exists())

    def test_signal_reaches_the_launcher(self):
        fake = self.home / "launcher.py"
        fake.write_text("import signal, sys, time\n"
                        "def stop(sig, frame):\n    print('autoloop: interrupted (exit 143)', flush=True)\n    sys.exit(143)\n"
                        "signal.signal(signal.SIGTERM, stop)\nprint('ready', flush=True)\ntime.sleep(20)\n")
        code = f"import runpy, sys\nm = runpy.run_path({str(ROOT / 'host/bin/auto.py')!r})\n" \
               f"m['start'].__globals__['LAUNCHER'] = {str(fake)!r}\nsys.exit(m['main'](['demo']))\n"
        with subprocess.Popen([sys.executable, "-I", "-c", code], stdout=subprocess.PIPE, text=True) as proc:
            for line in proc.stdout:
                if line == "ready\n":
                    break
            proc.send_signal(signal.SIGTERM)
            rest = proc.stdout.read()
        self.assertEqual(proc.returncode, 143, rest)
        self.assertIn("interrupted", rest)
        self.assertEqual((self.state()["status"], self.state()["step"]), ("running", "cycle"))


if __name__ == "__main__":
    unittest.main()
