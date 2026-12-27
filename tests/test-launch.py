"""Exercise the real launcher and its shell checks, without a Docker daemon."""
import fcntl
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
if cmd != "create":
    assert cid in args
if cmd == "exec":
    pos = args.index(cid)
    for i, a in enumerate(args[:pos]):
        if a == "-e":
            k, v = args[i+1].split("=", 1)
            os.environ[k] = v
    args = args[pos+1:]
    cmd = "loop" if args[-1] == ".autoloop/autoloop.sh" else ("check" if "check" in args else "login")
with open(os.environ["LOG"], "a") as log:
    print(cmd, file=log)
if cmd == "create":
    for flag in ["--pull=never", "--cap-drop=ALL", "--security-opt=no-new-privileges",
                 "--init", "--log-driver=none"]:
        assert flag in args
    assert args.count("--mount") == 2
    assert args[-2] == "sha256:" + "b"*64
    if case == "create":
        sys.exit(125)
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
elif cmd in ("check", "login", "loop"):
    os.chdir(work)
    os.environ["HOME"] = home
    args = [a.replace("/workspace", work).replace("/var/run/docker.sock", work + "/docker.sock") for a in args]
    if cmd == "loop" and case == "wait":
        time.sleep(15)
    os.execvp(args[0], args)
elif case == cmd:
    sys.exit(42)
'''


class Launch(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        self.log = base / "log"
        self.home = base / "home"
        self.home.mkdir(mode=0o700)
        work = base / "work"
        self.control = work / ".autoloop"
        self.control.mkdir(parents=True)
        (work / ".git").mkdir()
        self.env = dict(os.environ, PATH=f"{base}:{os.environ['PATH']}", LOG=str(self.log),
                        PROFILE=str(self.home), APP_WORKSPACE=str(work), CASE="ok")
        for agent in ("codex", "claude"):
            self.env[f"AUTOLOOP_{agent.upper()}_STATE"] = str(self.home)
            self.env[f"AUTOLOOP_{agent.upper()}_IMAGE"] = IMAGE
        for name, body in {
            "docker": DOCKER,
            "git": '#!/bin/sh\ncase $1 in rev-parse) pwd;; branch) echo main;; esac',
            "claude": '#!/bin/sh\ntest "$*" = "auth status" && test ! -e fail',
        }.items():
            (base / name).write_text(body)
            (base / name).chmod(0o755)
        (self.control / "codex-cycle.sh").write_text("""
codex_cli() { test "$*" = "login status" && test ! -e fail && echo 'Logged in using ChatGPT'; }
""")
        (self.control / "autoloop.sh").write_text("""
echo secret-marker
test "$MAX_CYCLES" = 3 || exit 99
. ./.autoloop/config
test "$AUTOLOOP_AGENT" = "$EXPECTED" || exit 98
exit "${RESULT:-0}"
""")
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

    def test_timeout(self):
        self.env["CASE"] = "wait"
        self.expect(124, "codex", 2)
        self.assertTrue(self.log.read_text().endswith("loop\nstop\nrm\n"))

    def test_interrupt(self):
        self.env["CASE"] = "wait"
        proc = self.run_cli()
        for _ in range(200):
            if self.log.exists() and "loop" in self.log.read_text():
                break
            time.sleep(.02)
        proc.send_signal(signal.SIGINT)
        proc.communicate(timeout=5)
        self.assertEqual(proc.returncode, 130)
        self.assertTrue(self.log.read_text().endswith("loop\nstop\nrm\n"))

    def test_exit_code(self):
        self.env["RESULT"] = "17"
        self.expect(17)
        self.assertTrue(self.log.read_text().endswith("loop\nstop\nrm\n"))


if __name__ == "__main__":
    unittest.main()
