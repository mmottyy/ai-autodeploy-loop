"""Exercise the real launcher and its shell checks, without a Docker daemon."""
import fcntl
import runpy
from unittest.mock import patch
import os
from pathlib import Path
import shutil
import signal
import subprocess
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
CID = "a" * 64
IMAGE = "sha256:" + "b" * 64
DOCKER = r'''#!/usr/bin/env python3
import json, os, sys, time
from pathlib import Path
cmd, *args = sys.argv[3:]
assert sys.argv[1:3] == ["--host", "unix:///var/run/docker.sock"]
work = os.environ["APP_WORKSPACE"]
home = os.environ["PROFILE"]
cid = "a" * 64
case = os.getenv("CASE")
print("secret-marker", file=sys.stderr)
if cmd == "info":
    print('["name=seccomp"]')
    sys.exit(0)
if cmd != "create":
    assert cid in args
if cmd == "exec":
    pos = args.index(cid)
    for i, a in enumerate(args[:pos]):
        if a == "-e":
            k, v = args[i+1].split("=", 1)
            os.environ[k] = v
    args = args[pos+1:]
    if args[0] == "python3":
        cmd = "term" if "killpg" in args[-1] else "loop"
        args[-1] = args[-1].replace("/tmp/autoloop.pgid", work + "/pgid")
    else:
        cmd = "check" if "check" in args else "login"
with open(os.environ["LOG"], "a") as log:
    print(cmd, file=log)
if cmd == "create":
    for flag in ["--pull=never", "--cap-drop=ALL", "--security-opt=no-new-privileges",
                 "--init", "--log-driver=none"]:
        assert flag in args
    assert args.count("--mount") == 2
    assert args[-2] == "sha256:" + "b"*64
    label = next(arg for arg in args if arg.startswith("autoloop.run="))
    Path(work, "label").write_text(label)
    if case == "slow":
        time.sleep(15)
    if case == "create":
        sys.exit(125)
    Path(work, "pgid").unlink(missing_ok=True)
    print(cid)
elif cmd == "inspect":
    mounts = [dict(Type="bind", Source=src, Destination=dst, RW=True)
              for src, dst in [(work, "/workspace"), (home, "/home/codex" if os.environ["EXPECTED"] == "codex" else "/home/agent")]]
    if case == "mount":
        mounts[0]["Source"] = "/"
    print(json.dumps([dict(Id=cid, Image="sha256:"+"b"*64, State=dict(Status="created"),
        Config=dict(User=f"{os.getuid()}:{os.getgid()}", WorkingDir="/workspace"),
        HostConfig=dict(Privileged=case=="priv", CapAdd=None, CapDrop=["ALL"],
                        SecurityOpt=["no-new-privileges"]), Mounts=mounts)]))
elif cmd in ("check", "login", "loop", "term"):
    os.chdir(work)
    os.environ["HOME"] = home
    args = [a.replace("/workspace", work).replace("/var/run/docker.sock", work + "/docker.sock") for a in args]
    os.execvp(args[0], args)
elif case == cmd:
    sys.exit(42)
'''


class Labels(unittest.TestCase):
    def test_levels(self):
        mod = runpy.run_path(str(ROOT / "host/bin/launch.py"))
        flags = mod["selinux_flags"]
        enabled = ["name=selinux"]
        label = b"system_u:object_r:container_file_t:s0:c1,c2\0"
        with patch("os.getxattr", return_value=label) as read:
            self.assertEqual(flags(enabled, [8, 9]), ["--security-opt", "label=level:s0:c1,c2"])
            self.assertEqual(read.call_count, 2)
        with patch("os.getxattr", side_effect=[label, label.replace(b"c2", b"c3")]):
            with self.assertRaisesRegex(mod["Failure"], "category mismatch"):
                flags(enabled, [8, 9])
        for bad in (b"", b"system_u:object_r:container_file_t:s0", label.replace(b"file", b"other")):
            with patch("os.getxattr", return_value=bad):
                with self.assertRaisesRegex(mod["Failure"], "private SELinux"):
                    flags(enabled, [8, 9])
        with patch.object(Path, "exists", return_value=False), patch("os.getxattr") as read:
            self.assertEqual(flags([], [8, 9]), [])
            read.assert_not_called()

    def test_root_skips_only_launcher_fixtures(self):
        with patch("os.getuid", return_value=0):
            suite = runpy.run_path(str(Path(__file__).resolve()))
        self.assertTrue(suite["Launch"].__unittest_skip__)
        self.assertIn("non-root", suite["Launch"].__unittest_skip_why__)

    def test_docs(self):
        for suffix in (".md", ".ja.md"):
            for path in ("README", "docs/claude"):
                doc = (ROOT / (path + suffix)).read_text()
                self.assertIn("<STATE>/.claude/", doc)
                self.assertIn("<STATE>/.claude.json", doc)
            self.assertIn("3.9", (ROOT / ("README" + suffix)).read_text())


@unittest.skipIf(os.getuid() == 0 or os.getgid() == 0, "launcher requires non-root UID and GID")
class Launch(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        self.log = base / "log"
        host = base / "host"
        host.mkdir()
        self.home = base / "home"
        self.home.mkdir(mode=0o700)
        work = base / "work"
        self.control = work / ".autoloop"
        self.control.mkdir(parents=True)
        (work / ".git").mkdir()
        self.env = dict(os.environ, PATH=f"{base}:{os.environ['PATH']}", LOG=str(self.log),
                        HOME=str(host), PROFILE=str(self.home), APP_WORKSPACE=str(work), CASE="ok")
        for agent in ("codex", "claude"):
            self.env[f"AUTOLOOP_{agent.upper()}_STATE"] = str(self.home)
            self.env[f"AUTOLOOP_{agent.upper()}_IMAGE"] = IMAGE
        for name, body in {
            "docker": DOCKER,
            "git": '#!/bin/sh\ncase $1 in rev-parse) pwd;; branch) echo main;; esac',
            "claude": '#!/bin/sh\ntest "$*" = "auth status" && test ! -e fail && cat "$HOME/auth"',
        }.items():
            (base / name).write_text(body)
            (base / name).chmod(0o755)
        (self.control / "codex-cycle.sh").write_text("""
codex_cli() { test "$*" = "login status" && test ! -e fail && echo 'Logged in using ChatGPT'; }
""")
        (self.control / "autoloop.sh").write_text("""
echo secret-marker
if test "$CASE" = wait; then
  trap 'rm -f "$HOME/.autoloop.tmp"; exit 130' TERM
  touch "$HOME/.autoloop.tmp"
  while :; do sleep 1; done
fi
echo "[autoloop 2026-01-01 00:00:00] archived startup request as .deploy/request-stale-test"
echo "[autoloop 2026-01-01 00:00:00] stopping: $CASE"
test "$MAX_CYCLES" = 3 || exit 99
. ./.autoloop/config
test "$AUTOLOOP_AGENT" = "$EXPECTED" || exit 98
exit "${RESULT:-0}"
""")
        (self.home / "auth").write_text('{"loggedIn":true,"authMethod":"claude.ai"}')
        self.configure("codex")

    def configure(self, agent):
        shutil.copy(ROOT / f"container/config.{agent}.example", self.control / "config")
        self.env["EXPECTED"] = agent

    def run_cli(self, agent="codex", timeout=8):
        return subprocess.Popen([ROOT / "run.sh", "--agent", agent, "--timeout", str(timeout),
                                 "--cycles", "3"], env=self.env, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True)

    def expect(self, status, *args):
        proc = self.run_cli(*args)
        output, _ = proc.communicate(timeout=12)
        self.assertEqual(proc.returncode, status, output)
        self.assertNotIn("secret-marker", output)
        return output

    def test_loop_restores_signals(self):
        (self.control / "autoloop.sh").write_text('cat /proc/$$/status > "$HOME/status"\n')
        self.expect(0)
        status = (self.home / "status").read_text().splitlines()
        ignored = int(next(row.split()[1] for row in status if row.startswith("SigIgn:")), 16)
        for sig in (signal.SIGPIPE, signal.SIGXFSZ):
            with self.subTest(signal=sig):
                self.assertEqual(ignored & (1 << (sig - 1)), 0)

    def test_agents(self):
        for agent in ("claude", "codex"):
            self.configure(agent)
            self.expect(0, agent)
            self.assertEqual(self.log.read_text().split(),
                             "create inspect start check login loop stop rm".split())
            self.log.unlink()

    def test_auth(self):
        (self.control.parent / "fail").touch()
        for agent in ("claude", "codex"):
            self.configure(agent)
            self.assertIn("login", self.expect(1, agent))
            self.assertNotIn("loop", self.log.read_text())
            self.assertTrue(self.log.read_text().endswith("stop\nrm\n"))

    def test_wrong_agent(self):
        self.expect(1, "claude")
        self.assertNotIn("login", self.log.read_text())

    def test_reject_before_start(self):
        for case in ("priv", "mount"):
            self.env["CASE"] = case
            self.expect(1)
            self.assertNotIn("start", self.log.read_text())

    def test_not_ours(self):
        self.env["CASE"] = "create"
        self.expect(125)
        self.assertEqual(self.log.read_text(), "create\n")

    def test_duplicate(self):
        fd = os.open(self.control.parent, os.O_DIRECTORY)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        self.expect(1)
        self.assertFalse(self.log.exists())

    def test_invalid_state(self):
        self.home.chmod(0o755)
        self.expect(1)
        self.assertFalse(self.log.exists())

    def test_disabled_guard(self):
        with (self.control / "config").open("a") as config:
            config.write("\nAUTOLOOP_GUARD_CODEX=no\n")
        self.expect(1)
        self.assertNotIn("login", self.log.read_text())

    def test_start_failure(self):
        self.env["CASE"] = "start"
        self.expect(42)
        self.assertTrue(self.log.read_text().endswith("start\nstop\nrm\n"))

    def test_credential_path(self):
        (self.home / ".ssh").mkdir()
        self.expect(1)
        self.assertFalse(self.log.exists())

    def test_private_log(self):
        for reason in ("verification in the loop failed", "a watched file changed during verification"):
            self.env.update(CASE=reason, RESULT="1")
            output = self.expect(1)
            self.assertIn(reason, output)
            self.assertIn("archived startup request", output)
            name = output.split("private log ")[1].splitlines()[0]
            log = Path(name)
            self.assertEqual(log.parent, Path(self.env["HOME"]))
            self.assertEqual(log.stat().st_mode & 0o777, 0o600)
            self.assertIn("secret-marker", log.read_text())

    def test_delayed_create(self):
        self.env["CASE"] = "slow"
        output = self.expect(124, "codex", 2)
        self.assertIn((self.control.parent / "label").read_text(), output)
        self.assertEqual(self.log.read_text(), "create\n")

    def test_auth_method(self):
        self.configure("claude")
        for record in ['{"loggedIn":true,"authMethod":"api_key"}',
                       '{"loggedIn":true,"authMethod":"third_party"}',
                       '{"loggedIn":false,"authMethod":"claude.ai"}', "invalid", ""]:
            (self.home / "auth").write_text(record)
            self.expect(1, "claude")
            self.assertNotIn("loop", self.log.read_text())

    def test_timeout(self):
        self.env["CASE"] = "wait"
        self.expect(124, "codex", 2)
        self.assertTrue(self.log.read_text().endswith("loop\nterm\nstop\nrm\n"))
        self.assertFalse((self.home / ".autoloop.tmp").exists())

    def test_interrupt(self):
        self.env["CASE"] = "wait"
        proc = self.run_cli()
        for _ in range(200):
            if (self.home / ".autoloop.tmp").exists():
                break
            time.sleep(.02)
        self.assertTrue((self.home / ".autoloop.tmp").exists())
        proc.send_signal(signal.SIGINT)
        proc.communicate(timeout=5)
        self.assertEqual(proc.returncode, 130)
        self.assertTrue(self.log.read_text().endswith("loop\nterm\nstop\nrm\n"))
        self.assertFalse((self.home / ".autoloop.tmp").exists())

    def test_exit_code(self):
        self.env["RESULT"] = "17"
        self.expect(17)
        self.assertTrue(self.log.read_text().endswith("loop\nstop\nrm\n"))


if __name__ == "__main__":
    unittest.main()
