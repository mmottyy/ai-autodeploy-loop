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
        self.conf = f"REPO={h}/work\nPROD={h}/prod\nBARE={h}/bare\nDENY=\"secret/\"\necho secret-marker\n" \
            "ALLOW=app.txt\nGITLEAKS_IMAGE=u\nMIN_FREE_KB=1\n"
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
        if options == self.IMPORT and code == 0 and not lines:
            lines = ["tip=" + self.git("origin.git", "rev-parse", "backlog/next")]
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
    RECOVER = [("--recover",), ("--sync-backlog", "--recover")]
    INTERRUPTED = (143, "autoloop: starting codex", "autoloop: the loop ended without a result",
                   "autoloop: interrupted (exit 143)")
    FREE = "autoloop: agent not started"

    def until_over(self):
        self.edit(until=self.now - 1)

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
        self.assertEqual(self.calls[1:], [*self.RECOVER, self.IMPORT, self.CYCLE])

    def test_sync_when_the_remote_is_ahead(self):
        self.commit(BACKLOG + "- [ ] more\n")
        self.run_auto()
        self.assertEqual(self.calls, [(*self.CYCLE, "--sync-backlog")])

    def test_usage_limit_waits_and_continues(self):
        reset = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.now + 1800))
        self.results = [(75, self.FREE, STOP + f"the agent usage limit is reached (resets at {reset})", "autoloop: usage limit (exit 75)")]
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
        self.until_over()
        self.run_auto()
        self.assertEqual(self.calls[2:], [self.CYCLE])

    def test_only_a_refused_start_is_free(self):
        """A limit in the middle of a run has spent usage. So may anything that is not clearly a refusal."""
        limit = STOP + "the agent usage limit is reached (reset time unknown)"
        self.write(".config/autoloop/auto/demo.json", '{"branch": "backlog/next", "max_runs": 1}')
        for lines, counted in (((self.FREE, limit), 0), ((limit,), 1), (("autoloop: agent started", limit), 1),
                               ((self.FREE, "autoloop: agent started", limit), 1)):
            with self.subTest(lines=lines):
                self.calls.clear()
                self.results = [(75, *lines)]
                self.run_auto()
                self.assertEqual(len(self.state()["runs"]), counted)
                self.until_over()
                out = self.run_auto()
                self.assertEqual(len(self.calls), 1 if counted else 2, out)
                self.edit(runs=[], until=0, status="idle", reason="")

    def test_usage_after_a_failed_run_is_not_the_start_value(self):
        self.results = [(75, "autoloop: usage before the cycle: 5h 20%, week 3%", "autoloop: agent started",
                         "autoloop: usage after the failed run: 5h 100%, week 9%")]
        self.run_auto()
        self.assertEqual(self.state()["usage"], "5h 20%, week 3%")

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
        self.assertEqual(self.calls[1:], [*self.RECOVER, self.CYCLE])

    def test_busy_is_no_failure(self):
        for result in ((73, "autoloop: workspace or agent profile in use (exit 73)"),
                       (1, "autoloop: backlog sync stopped: deployment busy (exit 1)")):
            self.results = [result]
            self.assertIn("trying again later", self.run_auto())
            self.assertEqual((self.state()["status"], self.state()["runs"]), ("idle", []))
        # The same code from somewhere else is a failure.
        self.results = [(73, "autoloop: docker exec failed (exit 73)")]
        self.run_auto(code=1)

    def test_kill_has_no_known_result(self):
        """The launcher may live on and fail later, so nothing starts before a human looked."""
        self.commit(BACKLOG + "x\n", "backlog/next")
        self.run_auto()
        self.calls.clear()
        for step in ("cycle", "import", "recovery"):
            self.edit(status="running", step=step, reason="")
            self.assertIn(f"{step}: ended without a result", self.run_auto(code=1))
            self.assertIn("stopped", self.run_auto())
            self.assertEqual(self.calls, [])
        # Resuming is refused while that launcher still holds the project.
        for key in ("work", "state"):
            fd = os.open(self.home / key, os.O_DIRECTORY)
            fcntl.flock(fd, fcntl.LOCK_EX)
            with self.assertRaisesRegex(self.mod["Failure"], "in use"):
                self.run_auto("--resume")
            os.close(fd)
            self.assertEqual(self.state()["status"], "stopped")
        self.run_auto("--resume")
        self.run_auto()
        self.assertEqual(self.calls, [*self.RECOVER, self.CYCLE])

    def test_clean_interruption_is_reconciled_first(self):
        self.commit(BACKLOG + "x\n", "backlog/next")
        self.results = [self.INTERRUPTED]
        self.run_auto(code=143)
        self.assertEqual((self.state()["status"], self.state()["interrupted"]), ("recovering", 1))
        self.calls.clear()
        # The pending check survives a busy project, an unreachable remote and a second look.
        self.results = [(73, "autoloop: workspace or agent profile in use (exit 73)")]
        self.run_auto()
        self.results = [0, (1, "autoloop: backlog sync stopped: deployment busy (exit 1)")]
        self.run_auto()
        self.assertEqual(self.calls, [self.RECOVER[0], *self.RECOVER])
        self.assertEqual((self.state()["status"], self.state()["interrupted"]), ("recovering", 1))
        self.git("bare", "remote", "set-url", "origin", "/nonexistent")
        self.calls.clear()
        self.run_auto()
        self.assertEqual((self.calls, self.state()["interrupted"]), (self.RECOVER, 1))
        self.git("bare", "remote", "set-url", "origin", str(self.home / "origin.git"))
        self.run_auto()
        self.assertEqual(self.calls[2:], [self.IMPORT, self.CYCLE])
        self.assertEqual((self.state()["status"], self.state()["interrupted"]), ("idle", 0))

    def test_late_failure_stops_the_recovery(self):
        self.results = [self.INTERRUPTED, 0, (1, "autoloop: backlog sync stopped: unreleased workspace commits (exit 1)")]
        self.run_auto(code=143)
        self.assertIn("unreleased workspace commits", self.run_auto(code=1))
        self.run_auto()
        self.assertEqual(self.calls, [self.CYCLE, *self.RECOVER])

    def test_interrupted_twice_stops(self):
        for between in ([], [(73, "autoloop: workspace or agent profile in use (exit 73)")]):
            self.calls.clear()
            self.results = [self.INTERRUPTED, *between, 0, 0, self.INTERRUPTED]
            self.run_auto(code=143)
            for _ in between:
                self.run_auto()
            self.assertIn("interrupted twice", self.run_auto(code=1))
            count = len(self.calls)
            self.run_auto()
            self.assertEqual(len(self.calls), count)
            self.run_auto("--resume")
            self.run_auto()

    def test_waiting_or_importing_does_not_forget_an_interruption(self):
        refused = (75, self.FREE, STOP + "the agent usage limit is reached (reset time unknown)")
        for between in ("wait", "import"):
            with self.subTest(between=between):
                self.results = [self.INTERRUPTED, 0, 0]
                self.run_auto(code=143)
                if between == "wait":
                    self.results += [refused]
                    self.run_auto()
                    self.assertEqual((self.state()["status"], self.state()["interrupted"]), ("waiting", 1))
                    self.until_over()
                    self.results = [self.INTERRUPTED]
                else:
                    self.commit(BACKLOG + "x\n", "backlog/next")
                    self.results += [0, self.INTERRUPTED]
                self.assertIn("interrupted twice", self.run_auto(code=1))
                self.edit(status="idle", reason="", runs=[], until=0)
        # A run that really reached its end clears it.
        self.results = [self.INTERRUPTED, 0, 0, 0, self.INTERRUPTED]
        self.run_auto(code=143)
        self.run_auto()
        self.run_auto(code=143)
        self.assertEqual(self.state()["interrupted"], 1)

    def test_unclean_interruption_stops(self):
        end = self.INTERRUPTED[-1]
        for lines in (("autoloop: graceful shutdown incomplete", *self.INTERRUPTED[1:]),
                      ("autoloop: stop failed; forcing removal", *self.INTERRUPTED[1:]),
                      ("autoloop: starting codex", end), ("autoloop: docker exec failed (exit 143)",)):
            with self.subTest(lines=lines):
                self.results = [(143, *lines)]
                self.run_auto(code=1)
                self.assertEqual(self.state()["status"], "stopped")
                self.run_auto("--resume")

    def test_a_known_failure_outranks_the_interruption(self):
        for line in (STOP + "a human decision is needed", STOP + "tests kept failing",
                     STOP + "deploy result is needs-human (check the host journal)", STOP + "deploy result is fail (check the host journal)",
                     STOP + "interrupted, and a watched file (config) changed. A human should check",
                     STOP + "the agent usage limit is reached (reset time unknown)",
                     "autoloop: backlog sync stopped: deploy failed; check the private sync log (exit 1)",
                     *("autoloop: cycle result: " + name for name in
                       ("needs-human", "test-failed", "needs-dependency", "error", "usage-limited", "new-word"))):
            with self.subTest(line=line):
                self.calls.clear()
                self.results = [(143, *self.INTERRUPTED[1:3], line, self.INTERRUPTED[3])]
                out = self.run_auto(code=1)
                self.assertIn(line.rpartition(": ")[2].partition(" (")[0], out)
                self.run_auto()
                self.run_auto()
                self.assertEqual((self.state()["status"], self.calls), ("stopped", [self.CYCLE]))
                self.edit(status="idle", reason="", runs=[])
        # A finished item is no failure. The check after the interruption finds out whether it was deployed.
        self.results = [(143, "autoloop: starting codex", "autoloop: cycle result: ready", *self.INTERRUPTED[2:])]
        self.run_auto(code=143)
        self.assertEqual(self.state()["status"], "recovering")

    def test_the_checked_tip_is_recorded(self):
        self.commit(BACKLOG + "x\n", "backlog/next")

        def moved():  # someone pushes between the look at the remote and the import
            self.commit(BACKLOG + "y\n", "backlog/next")
            return 0
        self.results = [moved]
        self.run_auto()
        self.assertEqual(self.state()["imported"], self.git("origin.git", "rev-parse", "backlog/next"))
        self.run_auto()
        self.assertEqual(self.calls, [self.IMPORT, self.CYCLE, self.CYCLE])
        self.commit(BACKLOG + "z\n", "backlog/next")
        self.results = [(0, "candidate=1 excluded=0 new=1")]
        self.assertIn("did not report", self.run_auto(code=1))

    def test_unexpected_state_stops(self):
        self.run_auto()
        file = self.home / ".local/state/autoloop/demo/state.json"
        good = file.read_text()
        data = json.loads(good)
        cases = ["{", "[]", '{"status": 1}', good[:-1] + ', "status": "idle"}'] + [json.dumps({**data, **c}) for c in (
            {"status": "ready"}, {"status": ""}, {"status": "running"}, {"step": "cycle"}, {"status": "waiting"},
            {"status": "stopped"}, {"reason": "x"}, {"until": -1}, {"until": self.now + 7 * 3600}, {"interrupted": 2},
            {"interrupted": True}, {"runs": ["x"]}, {"runs": [self.now + 9999]}, {"runs": [1] * 101},
            {"imported": "main"}, {"usage": "secret-marker"}, {"extra": 1})]
        for text in cases:
            with self.subTest(text=text):
                file.write_text(text)
                self.assertIn("State: stopped", self.run_auto("--status"))
                self.assertIn("stopped", self.run_auto())
        self.assertEqual(len(self.calls), 1)
        self.run_auto("--resume")
        self.run_auto()
        self.assertEqual(self.calls[1:], [*self.RECOVER, self.CYCLE])

    def test_only_a_missing_path_is_a_first_run(self):
        self.run_auto()
        folder = self.home / ".local/state/autoloop/demo"
        file, good = folder / "state.json", (folder / "state.json").read_text()
        self.calls.clear()

        def stopped():
            self.assertIn("stopped", self.run_auto())
            self.assertIn("State: stopped", self.run_auto("--status"))
        file.unlink()
        stopped()
        file.symlink_to(self.home / "nowhere")
        stopped()
        file.unlink()
        (self.home / "elsewhere.json").write_text(good)
        file.symlink_to(self.home / "elsewhere.json")
        stopped()
        file.unlink()
        file.write_text(good)
        file.chmod(0o644)
        stopped()
        file.chmod(0o600)
        os.link(file, self.home / "second")
        stopped()
        (self.home / "second").unlink()
        self.assertIn("starting", self.run_auto())
        self.calls.clear()
        # The lock and every directory on the way are held to the same rule.
        (folder / "lock").unlink()
        (folder / "lock").symlink_to(self.home / "nowhere")
        self.refused("lock file")
        (folder / "lock").unlink()
        folder.rename(self.home / "moved")
        for target in ("nowhere", "moved"):
            folder.symlink_to(self.home / target)
            self.refused("safely")
            folder.unlink()
        self.assertFalse((self.home / "nowhere").exists())

    def test_deploy_settings_are_the_ones_of_the_service(self):
        """DENY from the environment, or a config the service itself refuses, must not enable anything."""
        path = ".config/autodeploy/demo.conf"
        full = self.conf
        with patch.dict(os.environ, {"DENY": "secret/", "BRANCH": "other", "REMOTE": "other", "PROD": "/other"}):
            self.assertEqual(self.mod["deployment"]("demo"),
                             (f"{self.home}/prod", f"{self.home}/bare", "main", "origin"))
            self.write(path, full.replace('DENY="secret/"\n', ""))
            self.refused("DENY is empty")
        for bad in ("BRANCH=../x\n", "MIN_FREE_KB=x\n", "ALLOW=\n", "PROD=prod\n", "exit 0\n", "false\n"):
            with self.subTest(bad=bad):
                self.write(path, full + bad)
                self.refused("cannot read the deploy config")

    def test_pause_and_lock(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.mod["main"](["--pause"])
        self.assertIn("paused", self.run_auto())
        self.assertIn("paused for all projects", self.run_auto("--status"))
        with contextlib.redirect_stdout(out):
            self.mod["main"](["--unpause"])
        self.run_auto("--resume")
        folder = self.home / ".local/state/autoloop/demo"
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
        self.assertEqual((self.state()["status"], self.state()["step"]), ("recovering", ""))


if __name__ == "__main__":
    unittest.main()
