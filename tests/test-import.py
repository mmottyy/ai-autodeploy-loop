"""Exercise the host import with local Git, a stub Docker CLI and no real agent."""
import fcntl
import json
import os
from pathlib import Path
import runpy
import shutil
import signal
import subprocess
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
MOD = runpy.run_path(str(ROOT / "host/bin/backlog.py"))
BASE = "## Next\n- [ ] original\n\n## Done\n- [x] known\n"
DOCKER = r'''#!/usr/bin/env python3
import os, sys, time
from pathlib import Path
args = sys.argv[3:]
os.chdir(os.environ["WORK"])
cmd = args[0]
if cmd == "info":
    print("[]")
elif cmd == "run":
    assert "--network=none" in args and args.count("--mount") == 1
    Path(args[args.index("--cidfile")+1]).write_text(str(os.getpid()))
    pos = args.index("--entrypoint")
    os.execv("/bin/sh", ["sh", *args[pos+3:]])
elif cmd == "exec":
    if args[1] == "-i" and Path(os.environ["HOME"], "lost").exists():
        Path(os.environ["HOME"], "waiting").touch()
        time.sleep(1)
        sys.exit(int(Path(os.environ["HOME"], "lost").read_text()))
    if args[1] == "-i":
        os.execv("/bin/sh", ["sh", *args[4:]])
    assert os.path.samefile(".deploy/.codex-loop.lock", "/proc/"+args[1]+"/fd/8")
else:
    if cmd == "rm" and Path(os.environ["HOME"], "slow").exists():
        Path(os.environ["HOME"], "waiting").touch()
        time.sleep(2)
    sys.exit(99)  # no daemon: let the stdin owner close the pipe
'''


class Lines(unittest.TestCase):
    def test_validation(self):
        def lines(text):
            return MOD["lines_of"](text.encode())

        delta = MOD["additions"]
        before = lines(BASE)
        for after in (BASE.replace("original", "edit"), BASE.replace("[ ]", "[x]"),
                      BASE.replace("- [ ] original\n", ""), BASE + "- [ ] misplaced\n",
                      BASE.replace("## Done", "## Next"), BASE.replace("## Next", "")):
            with self.assertRaises(MOD["Rejected"]):
                delta(before, lines(after))
        for bad in ("# Heading", "", "- [x] done", "- [ ] ", "- [ ] a\x1b",
                    "- [ ] a\u202e", "- [ ] a\u2069", "- [ ] a\u2028",
                    "- [ ] a\n- [ ] a", "- [ ] " + "a"*495):
            with self.assertRaises(MOD["Rejected"]):
                delta(before, lines(BASE.replace("## Done", bad+"\n## Done")))
        for text, reason in (("x\u202e", "unsupported characters"),
                             ("x\n- [ ] x", "duplicate task")):
            with self.assertRaisesRegex(MOD["Rejected"], reason):
                delta(before, lines(BASE.replace("## Done", "- [ ] " + text + "\n## Done")))
        with self.assertRaisesRegex(MOD["Rejected"], "existing backlog lines"):
            delta(before, lines(BASE.replace("original", "edited")))
        items = [f"- [ ] {i:02}" + "字"*492 for i in range(21)]
        append = MOD["append_tasks"]
        self.assertEqual(delta(before, append(before, items[:20])), items[:20])
        with self.assertRaises(MOD["Rejected"]):
            delta(before, append(before, items))
        with self.assertRaisesRegex(MOD["Rejected"], "missing newline"):
            append(lines("# Next\n- [ ] original"), items[:1])
        self.assertEqual(append(lines("### Next ###\n\n# Done\n"), ["- [ ] x"]),
                         ["### Next ###\n", "- [ ] x\n", "\n", "# Done\n"])


@unittest.skipIf(not os.getuid() or not os.getgid(), "requires non-root UID and GID")
class Import(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = r = Path(tmp.name)
        self.work = r / "dev"
        self.env = dict(os.environ, HOME=str(r), PATH=f"{r}:{os.environ['PATH']}",
                        GIT_CONFIG_NOSYSTEM="1", WORK=str(self.work))
        for key in list(self.env):
            if key.startswith("GIT_") and key != "GIT_CONFIG_NOSYSTEM":
                del self.env[key]
        self.git(".", "config", "--global", "user.name", "Test")
        self.git(".", "config", "--global", "user.email", "test@example.invalid")
        self.git(".", "init", "-q", "--bare", "-b", "main", "origin.git")
        self.git(".", "clone", "-q", "origin.git", "pr")
        self.commit(BASE)
        self.git("pr", "push", "-q", "origin", "main")
        for name in ("dev", "prod"):
            self.git(".", "clone", "-q", "origin.git", name)
        self.git(".", "clone", "-q", "--bare", "origin.git", "bare")
        self.git("dev", "remote", "remove", "origin")
        for d in ("dev/.deploy", "dev/.autoloop", "profile", ".config/autodeploy",
                  ".config/autoloop", ".config/autoloop/projects"):
            (r / d).mkdir(mode=0o700, parents=True)
        for name in ("config", "codex-cycle.sh", "autoloop.sh"):
            (r / "dev/.autoloop" / name).touch()
        (r / "dev/.git/info/exclude").write_text(".deploy/\n.autoloop/\n")
        project = r / ".config/autoloop/projects/demo.json"
        project.write_text(json.dumps({"codex": {"workspace": str(self.work),
                           "state": str(r / "profile"), "image": "sha256:" + "b"*64}}))
        project.chmod(0o600)
        self.conf = r / ".config/autodeploy/demo.conf"
        self.conf.write_text(f"""REPO={r}/dev
BARE={r}/bare
PROD={r}/prod
ALLOW=BACKLOG.md
URL_CHECK_PATHS=BACKLOG.md
GITLEAKS_IMAGE=stub
GITLEAKS_CMD={r}/scan
MIN_FREE_KB=1
DEPLOY_CMD={r}/release
""")
        self.conf.chmod(0o600)
        self.script("docker", DOCKER)
        self.script("scan", '#!/bin/sh\ntest ! -e "$HOME/reject"\n')
        self.script("release", '''#!/bin/sh
set -eu
git fetch -q origin main
git checkout -q --detach "$1"
test ! -e "$HOME/crash"
echo "$1" >>"$HOME/calls"
''')
        self.command = [str(ROOT / "run.sh"), "--project", "demo", "--agent", "codex",
                        "--timeout", "20", "--import-backlog", "backlog/demo"]

    def script(self, name, body):
        path = self.root / name
        path.write_text(body)
        path.chmod(0o700)

    def git(self, repo, *args):
        return subprocess.check_output(["git", *args], cwd=self.root/repo, env=self.env,
                                       stderr=subprocess.PIPE, text=True).strip()

    def commit(self, data):
        (self.root / "pr/BACKLOG.md").write_text(data)
        self.git("pr", "add", ".")
        self.git("pr", "commit", "-qm", "Backlog-Import: fresh")

    def publish(self, item="fresh"):
        self.commit(BASE.replace("## Done", "- [ ] " + item + "\n## Done"))
        self.git("pr", "push", "-q", "origin", "HEAD:backlog/demo")

    def launch(self, ok=True):
        done = subprocess.run(self.command, env=self.env, text=True, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, timeout=30)
        self.assertEqual(done.returncode == 0, ok, done.stdout)
        self.assertNotIn("starting codex", done.stdout)
        return done.stdout

    def tip(self):
        return self.git("origin.git", "rev-parse", "main")

    def test_retry(self):
        original = self.tip()
        self.publish("typo")
        self.publish("known\n- [ ] fresh")
        (self.root/"reject").touch()
        self.assertNotIn("fresh", self.launch(False))
        (self.root/"reject").unlink()
        self.assertEqual(self.tip(), original)
        self.script("origin.git/hooks/pre-receive", "#!/bin/sh\nexit 1\n")
        self.launch(False)
        self.assertEqual(self.tip(), original)
        (self.root/"origin.git/hooks/pre-receive").unlink()
        (self.root/"crash").touch()
        self.assertIn("candidate=2 excluded=1 new=1\n- [ ] fresh", self.launch(False))
        pushed = self.tip()
        self.assertEqual(self.git("origin.git", "show", "-s", "--format=%P", pushed), original)
        (self.root/"crash").unlink()
        self.assertIn("excluded=2 new=0", self.launch())
        self.assertEqual(self.tip(), pushed)
        self.assertEqual((self.root/"calls").read_text().splitlines(), [pushed])
        self.assertEqual((self.work/"BACKLOG.md").read_text(),
                         BASE.replace("original", "original\n- [ ] fresh"))

    def test_history_and_merge(self):
        self.git("pr", "checkout", "-qb", "candidate")
        self.publish("deleted\n- [ ] fresh")
        self.git("pr", "checkout", "-q", "main")
        self.commit(BASE + "- [x] deleted\n")
        self.commit(BASE + "- [x] concurrent\n")
        self.git("pr", "push", "-q", "origin", "main")
        self.git("pr", "checkout", "-q", "candidate")
        self.git("pr", "merge", "-q", "--no-edit", "main")
        self.git("pr", "push", "-q", "origin", "HEAD:backlog/demo")
        self.assertIn("excluded=1 new=1", self.launch())
        self.assertIn("concurrent", (self.work/"BACKLOG.md").read_text())

    def test_executable_history_only(self):
        path = self.root / "pr/BACKLOG.md"
        path.chmod(0o755)
        self.commit(BASE + "- [x] old task\n")
        self.assertTrue(self.git("pr", "ls-tree", "HEAD", "BACKLOG.md").startswith("100755"))
        path.chmod(0o644)
        self.commit(BASE)
        self.git("pr", "push", "-q", "origin", "main")
        self.publish("old task\n- [ ] fresh")
        self.assertIn("excluded=1 new=1", self.launch())
        path.chmod(0o755)
        self.publish("executable candidate")
        self.assertIn("expected a regular backlog file", self.launch(False))

    def test_push_result_unknown(self):
        self.publish()
        git = shutil.which("git")
        self.script("git", f"""#!/bin/sh
"{git}" "$@" || exit 1
case " $* " in *" push "*) exit 1 ;; esac
""")
        self.assertIn("backlog push failed", self.launch(False))
        pushed = self.tip()
        self.assertNotEqual(self.git("prod", "rev-parse", "HEAD"), pushed)
        (self.root/"git").unlink()
        self.assertIn("excluded=1 new=0", self.launch())
        self.assertEqual(self.tip(), pushed)
        self.assertEqual(self.git("dev", "rev-parse", "HEAD"), pushed)

    def test_changed_remote(self):
        self.publish()
        self.git("bare", "remote", "set-url", "--push", "origin", str(self.root/"other"))
        self.assertIn("ambiguous import remote", self.launch(False))

    def test_invalid(self):
        original = self.tip()
        for ref in ("other", "backlog/../main", "backlog/a:b", "refs/heads/backlog/x"):
            self.command[-1] = ref
            self.launch(False)
        self.command[-1] = "backlog/demo"
        self.publish("https://example.invalid/test")
        self.launch(False)
        (self.root/"pr/other").touch()
        self.publish()
        self.assertIn("expected only BACKLOG.md", self.launch(False))
        self.assertEqual(self.tip(), original)

    def test_interrupt_during_fast_forward(self):
        self.publish()
        # Delay only the workspace checkout, while Git holds index.lock.
        git_dir = self.work / ".git"
        (git_dir / "info/attributes").write_text("BACKLOG.md filter=delay\n")
        self.git("dev", "config", "filter.delay.smudge", "touch .git/smudging; sleep 2; cat")
        self.git("dev", "config", "filter.delay.clean", "cat")
        self.git("dev", "config", "filter.delay.required", "true")
        with subprocess.Popen(self.command, env=self.env, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True) as proc:
            for _ in range(300):
                if proc.poll() is not None or (git_dir/"smudging").exists():
                    break
                time.sleep(.05)
            in_checkout = (git_dir/"smudging").exists() and (git_dir/"index.lock").exists()
            proc.send_signal(signal.SIGINT)
            output, _ = proc.communicate(timeout=15)
        self.assertTrue(in_checkout, output)
        self.assertEqual(proc.returncode, 130, output)
        self.assertFalse((git_dir/"index.lock").exists())
        self.assertEqual(self.git("dev", "status", "--porcelain"), "")
        pushed = self.tip()
        self.assertEqual(self.git("dev", "rev-parse", "HEAD"), pushed)
        self.assertFalse((self.root/"calls").exists())
        self.assertIn("new=0", self.launch())
        self.assertEqual((self.root/"calls").read_text().splitlines(), [pushed])

    def enable_auto(self):
        self.conf.write_text(self.conf.read_text() + "DENY=secret/\n")
        folder = self.root / ".config/autoloop/auto"
        folder.mkdir(mode=0o700)
        (folder / "demo.json").write_text('{"branch": "backlog/demo"}')
        (folder / "demo.json").chmod(0o600)
        self.publish()

    def auto(self, interrupt=False):
        """One step of auto.sh with the real launcher and deploy helper."""
        with subprocess.Popen([str(ROOT / "auto.sh"), "demo"], env=self.env, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True) as proc:
            if interrupt:
                for _ in range(300):
                    if proc.poll() is not None or (self.root/"waiting").exists():
                        break
                    time.sleep(.05)
                proc.send_signal(signal.SIGTERM)
            output, _ = proc.communicate(timeout=30)
        if interrupt:
            self.assertTrue((self.root/"waiting").exists(), output)
            (self.root/"waiting").unlink()
        state = json.loads((self.root/".local/state/autoloop/demo/state.json").read_text())
        return proc.returncode, output, state

    def test_interruption_never_hides_a_failed_import(self):
        self.enable_auto()
        scan, release = (self.root/"scan").read_text(), (self.root/"release").read_text()
        wait = 'touch "$HOME/waiting"\nwhile :; do sleep .05; done\n'
        rollback = "#!/bin/sh\ntrap : TERM\ntouch \"$HOME/waiting\"\nsleep 1 || :\nsleep 1\nexit 1\n"
        cases = (
            # The check has failed and its reason is logged. The signal arrives during the cleanup.
            ("cleanup", {"slow": ""}, "#!/bin/sh\nexit 1\n", release, "gitleaks found a secret"),
            # The same, but the failing command has no reason of its own.
            ("no reason", {"slow": ""}, "#!/bin/sh\nrm -rf \"$HOME/bare\"\n", release, "backlog sync failed"),
            # The command has failed and is still finishing.
            ("scan", {}, rollback, release, "gitleaks found a secret"),
            # The helper dies without a word: the result is unknown.
            ("killed", {}, "#!/bin/sh\ntrap 'kill -9 $(cut -d\" \" -f5 /proc/$$/stat); exit' TERM\n" + wait, release, "backlog sync failed"),
            ("push", {"refuse": ""}, scan, release, "backlog push failed"),
            # The output of the command must not matter: no newline at its end, or our own words in it.
            ("rollback without a newline", {}, scan, rollback.replace("exit 1", "printf 50 >&2\nexit 1"),
             "deploy failed"),
            ("scan without a newline", {}, rollback.replace("exit 1", "printf 50 >&2\nexit 1"), release,
             "gitleaks found a secret"),
            # The whole helper has to notice when the shell around the command dies.
            ("wrapper killed", {}, scan, "#!/bin/sh\ntrap 'kill -9 $PPID; exit' TERM\n" + wait, "deploy failed"),
            # The workspace update defers the signal and then fails.
            ("workspace", {"lost": "125"}, scan, release, "cannot update the workspace"),
            ("workspace 143", {"lost": "143"}, scan, release, "cannot update the workspace"),
            ("rollback", {}, scan, rollback, "deploy failed"),
            # A deployment cut off in the middle: nobody knows whether it had failed before.
            ("deploy", {}, scan, "#!/bin/sh\n" + wait, "deploy failed"),
        )
        git = shutil.which("git")
        self.script("git", f"""#!/bin/sh
case " $* " in *" push "*) if test -e "$HOME/refuse"; then
  trap : TERM; touch "$HOME/waiting"; sleep 1 || :; printf 50 >&2; exit 1
fi ;; esac
exec "{git}" "$@"
""")
        shutil.copytree(self.root/"bare", self.root/"bare.saved")
        for name, files, scanner, deploy, reason in cases:
            with self.subTest(name=name):
                shutil.rmtree(self.root/".local/state/autoloop", ignore_errors=True)
                for file in ("slow", "lost", "refuse"):
                    (self.root/file).unlink(missing_ok=True)
                for file, text in files.items():
                    (self.root/file).write_text(text)
                self.script("scan", scanner)
                self.script("release", deploy)
                code, output, state = self.auto(interrupt=True)
                self.assertEqual((code, state["status"]), (1, "stopped"), output)
                self.assertIn(reason, state["reason"])
                self.assertNotIn("autoloop: interrupted", output)
                # Everything would work now, but nothing may start before a human looked.
                shutil.rmtree(self.root/"bare", ignore_errors=True)
                shutil.copytree(self.root/"bare.saved", self.root/"bare")
                for file in files:
                    (self.root/file).unlink()
                self.script("scan", scan)
                self.script("release", release)
                for _ in range(2):
                    code, output, state = self.auto()
                    self.assertEqual((code, state["status"]), (0, "stopped"), output)
                    self.assertNotIn("autoloop: ", output)
                self.assertFalse((self.root/"calls").exists())

    def test_a_rejected_task_outranks_the_interruption(self):
        """backlog.py has decided, and the signal arrives before the shell can look at the result."""
        self.enable_auto()
        self.publish("known\u202e")
        python = shutil.which("python3")
        self.script("python3", f"""#!/bin/sh
case " $* " in
  *backlog.py*) trap : TERM; code=0; "{python}" "$@" || code=$?
    printf 50 >&2; touch "$HOME/waiting"; sleep 1 || :; exit $code ;;
esac
exec "{python}" "$@"
""")
        code, output, state = self.auto(interrupt=True)
        self.assertEqual((code, state["status"]), (1, "stopped"), output)
        self.assertIn("unsupported characters in backlog task", state["reason"])
        for _ in range(2):
            self.assertEqual(self.auto()[2]["status"], "stopped")

    def test_clean_interruption_of_an_import_is_reconciled(self):
        self.enable_auto()
        good = (self.root/"scan").read_text()
        self.script("scan", '#!/bin/sh\ntouch "$HOME/waiting"\nwhile :; do sleep .05; done\n')
        code, output, state = self.auto(interrupt=True)
        self.assertEqual((code, state["status"], state["interrupted"]), (143, "recovering", 1), output)
        self.assertIn("autoloop: interrupted (exit 143)", output)
        self.script("scan", good)
        # A deployment that still succeeded is no failure either.
        release = (self.root/"release").read_text()
        self.script("release", release + "trap : TERM\ntouch \"$HOME/waiting\"\nsleep 1 || :\n")
        shutil.rmtree(self.root/".local/state/autoloop")
        code, output, state = self.auto(interrupt=True)
        self.assertEqual((code, state["status"]), (143, "recovering"), output)
        self.script("release", release)
        self.assertIn("new=0", self.launch())
        self.assertEqual((self.root/"calls").read_text().splitlines(), [self.tip()]*2)

    def test_locks_and_kill(self):
        original = self.tip()
        self.publish()
        lock = self.work/".deploy/.codex-loop.lock"
        with lock.open("a") as file:
            fcntl.flock(file, fcntl.LOCK_EX)
            self.assertIn("could not lock workspace", self.launch(False))
        self.script("scan", '#!/bin/sh\ntouch "$HOME/waiting"\nwhile test ! -e "$HOME/go"; do sleep .05; done\n')
        with subprocess.Popen(self.command, env=self.env, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL) as proc:
            try:
                for _ in range(150):
                    if (self.root/"waiting").exists():
                        break
                    time.sleep(.05)
                self.assertTrue((self.root/"waiting").exists())
                self.launch(False)
                with lock.open("a") as file, self.assertRaises(BlockingIOError):
                    fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                proc.kill()
                proc.wait()
                (self.root/"go").touch()
        for _ in range(100):
            with lock.open("a") as file, (self.root/".local/state/autodeploy/demo/lock").open("a") as deploy:
                try:
                    fcntl.flock(deploy, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    time.sleep(.05)
        else:
            self.fail("workspace lock survived launcher")
        self.assertEqual(self.tip(), original)
        self.assertIn("new=1", self.launch())


if __name__ == "__main__":
    unittest.main()
