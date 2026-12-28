"""Exercise the real launcher and its shell checks, without a Docker daemon."""
import fcntl
import json
import runpy
from unittest.mock import Mock, call, patch
import os
from pathlib import Path
import shutil
import signal
import subprocess
import tempfile
import time
import tracemalloc
import unittest

ROOT = Path(__file__).resolve().parents[1]
CID = "a" * 64
IMAGE = "sha256:" + "b" * 64
DOCKER = r'''#!/usr/bin/env python3
import json, os, sys, time
from pathlib import Path
cmd, *args = sys.argv[3:]
assert sys.argv[1:3] == ["--host", "unix:///var/run/docker.sock"]
cid = "a" * 64
image = "sha256:" + "b" * 64
# Mount sources come from the create arguments, never from this environment.
saved = Path(os.environ["LOG"] + ".mounts")
if cmd == "create":
    mounts = [dict(part.split("=", 1) for part in args[i+1].split(",") if "=" in part) for i, a in enumerate(args) if a == "--mount"]
    saved.write_text(json.dumps({m["dst"]: m["src"] for m in mounts}))
sources = json.loads(saved.read_text()) if saved.exists() else {}
work = sources.get("/workspace", "")
home = sources.get("/home/codex", sources.get("/home/agent", ""))
case = os.getenv("CASE")
print("secret-marker", file=sys.stderr)
if cmd == "info":
    if case == "daemon":
        sys.exit(1)
    print('["name=seccomp"]')
    sys.exit(0)
if cmd == "image":
    assert args == ["inspect", image], args
    if case == "noimage":
        sys.exit(1)
    volumes = {"/data": {}} if case == "volume" else None
    print(json.dumps([dict(Id=image, Os="linux", Config=dict(Volumes=volumes))]))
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
    if args[-1] in ("check", "diagnose"):
        cmd = "check"
    elif args[0] == "python3":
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
    Path(os.environ["LOG"] + ".create").write_text(json.dumps(args))
    if case == "slow":
        time.sleep(15)
    if case == "create":
        sys.exit(125)
    Path(work, "pgid").unlink(missing_ok=True)
    print(cid)
elif cmd == "inspect":
    created = json.loads(Path(os.environ["LOG"] + ".create").read_text())
    readonly = [a.endswith(",readonly") for a in created if a.startswith("type=bind,")]
    assert len(readonly) == 2 and readonly == ["--network=none" in created]*2
    mounts = [dict(Type="bind", Source=src, Destination=dst, RW=not readonly[0]) for dst, src in sources.items()]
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
    if case == "no-git" and cmd == "check":
        args[0] = sys.executable
        os.environ["PATH"] = home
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

    def test_sync_grace_period(self):
        stop = runpy.run_path(str(ROOT / "host/bin/launch.py"))["stop_sync"]
        proc = Mock(pid=123)
        proc.poll.return_value = None
        proc.wait.side_effect = [subprocess.TimeoutExpired("sync", 300), -9]
        with patch("signal.signal") as change, patch("os.killpg") as send:
            stop(proc)
        for sig in (signal.SIGINT, signal.SIGHUP, signal.SIGTERM):
            change.assert_any_call(sig, signal.SIG_IGN)
        self.assertEqual(send.call_args_list, [call(123, signal.SIGTERM), call(123, signal.SIGKILL)])
        self.assertEqual(proc.wait.call_args_list, [call(timeout=300), call()])

    def test_sync_review_reasons(self):
        mod = runpy.run_path(str(ROOT / "host/bin/launch.py"))
        reasons = mod["SYNC_REASONS"]
        self.assertEqual(len(reasons), len(set(reasons)))
        for reason in ("the production commit is not an ancestor of the SHA",
                       "new external URLs require review"):
            with tempfile.TemporaryFile() as log:
                message = "backlog sync stopped: " + reason
                log.write(f"autodeploy[demo]: {message}\n".encode())
                self.assertEqual(mod["sync_failure"](log, "demo"), message)

    def test_sync_does_not_print_tool_output(self):
        reason = runpy.run_path(str(ROOT / "host/bin/launch.py"))["sync_failure"]
        with tempfile.TemporaryFile() as log:
            log.write(b"autodeploy[demo]: backlog sync stopped: secret-marker\n")
            self.assertNotIn("secret-marker", reason(log, "demo"))

    def test_usage_states(self):
        classify = runpy.run_path(str(ROOT / "container/codex-usage.py"))["classify"]
        full, idle = {"usedPercent": 100, "resetsAt": 1500}, {"usedPercent": 99, "resetsAt": 1200}
        week = {"usedPercent": 100, "resetsAt": 9000}

        def state(allowed, *windows, **bucket):
            bucket.update(zip(("primary", "secondary"), windows))
            return classify({"ordinaryUsageAllowed": allowed, "rateLimits": bucket}, 1000)

        # Only the server says "allowed". A percentage never does, in either direction.
        self.assertEqual(state(True, full, rateLimitReachedType="rate_limit_reached"), "allowed")
        self.assertEqual(state(None, idle), "unknown")
        self.assertEqual(state(None, full), "unknown")
        self.assertEqual(state(None, full, rateLimitReachedType="rate_limit_reached"), "limited 1500")
        self.assertEqual(state(False, full, idle), "limited 1500")
        self.assertEqual(state(False, full, week), "limited 9000")
        self.assertEqual(state(False, idle), "limited")
        for bad in (999, 1000 + 36 * 86400, "1500", None, True, 1500.5):
            self.assertEqual(state(False, {"usedPercent": 100, "resetsAt": bad}), "limited")
        buckets = {"other": {"primary": week}, "codex": {"primary": full}}
        self.assertEqual(classify({"ordinaryUsageAllowed": False, "rateLimits": {"primary": week},
                                   "rateLimitsByLimitId": buckets}, 1000), "limited 1500")
        for bad in (None, [], "allowed", {}, {"ordinaryUsageAllowed": "true"}, {"rateLimits": []}):
            self.assertEqual(classify(bad, 1000), "unknown")
            self.assertEqual(classify(bad, 1000, 80), "unknown")

        # A ceiling only ever adds refusals, and it needs every percentage.
        def capped(*windows, allowed=True, maximum=80):
            return classify({"ordinaryUsageAllowed": allowed, "rateLimits": dict(zip(("primary", "secondary"), windows))},
                            1000, maximum)
        low, high = {"usedPercent": 79, "resetsAt": 1200}, {"usedPercent": 80, "resetsAt": 1600}
        self.assertEqual(capped(low, low), "allowed")
        self.assertEqual(capped(low, high), "limited 1600")
        self.assertEqual(capped(high, week), "limited 9000")
        self.assertEqual(capped({"usedPercent": 90}), "limited")
        self.assertEqual(capped(), "unknown")
        self.assertEqual(capped(low, {"usedPercent": "5"}), "unknown")
        self.assertEqual(capped(low, allowed=None), "unknown")
        self.assertEqual(capped(high, allowed=False), "limited")
        self.assertEqual(capped(full, allowed=False), "limited 1500")

    def test_usage_line(self):
        show = runpy.run_path(str(ROOT / "host/bin/launch.py"))["show_events"]
        with tempfile.TemporaryFile() as log, patch("builtins.print") as shown:
            log.write(b"codex cycle: usage 300:20 10080:3 60:7\ncodex cycle: usage 300:20 secret-marker\n"
                      b"codex cycle: usage \nx codex cycle: usage 1:2\n")
            show(log)
        self.assertEqual([c.args[0] for c in shown.call_args_list],
                         ["autoloop: usage before the cycle: 5h 20%, week 3%, 60min 7%"])
        cycle = b"[autoloop 2026-01-01 00:00:00] cycle 2: sh x\n"
        with tempfile.TemporaryFile() as log, patch("builtins.print") as shown:
            log.write(b"codex cycle: usage 300:20\ncodex cycle: agent started\ncodex cycle: usage 300:100\n"
                      + cycle + b"codex cycle: usage 300:7\ncodex cycle: agent not started\n"
                      b"x codex cycle: agent started\ncodex cycle: agent started secret-marker\n"
                      b"codex cycle: result test-failed\ncodex cycle: result secret-marker=1\n"
                      b"[autoloop 2026-01-01 00:00:00] interrupted\n[autoloop 2026-01-01 00:00:00] interrupted x\n")
            show(log)
        self.assertEqual([c.args[0] for c in shown.call_args_list], [
            "autoloop: usage before the cycle: 5h 20%", "autoloop: agent started",
            "autoloop: usage after the failed run: 5h 100%", "autoloop: usage before the cycle: 5h 7%",
            "autoloop: agent not started", "autoloop: cycle result: test-failed",
            "autoloop: the loop ended without a result"])

    def test_usage_limit(self):
        message = runpy.run_path(str(ROOT / "host/bin/launch.py"))["usage_limit"]
        line = "[autoloop 2026-01-01 00:00:00] stopping: the agent usage limit is reached "
        for text, reset in ((line + "(resets at 2026-01-02T03:04:05Z)\n", True),
                            (line + "(reset time unknown)\n", False),
                            (line + "(resets at 2026-99-99T99:99:99Z)\n", False),
                            ("secret-marker (resets at 2026-01-02T03:04:05Z)\n", False)):
            with tempfile.TemporaryFile() as log, patch.dict(os.environ, TZ="JST-9"):
                time.tzset()
                log.write(b"secret-marker\n" + text.encode())
                shown = message(log)
            time.tzset()
            self.assertNotIn("secret-marker", shown)
            self.assertEqual("at 2026-01-02 12:04 JST" in shown, reset, shown)

    def test_usage_limit_reads_only_the_tail(self):
        message = runpy.run_path(str(ROOT / "host/bin/launch.py"))["usage_limit"]
        line = (b"[autoloop 2026-01-01 00:00:00] stopping: the agent usage limit is reached "
                b"(resets at 2026-01-02T03:04:05Z)\n")
        with tempfile.TemporaryFile() as log:
            log.truncate(32 << 20)
            log.seek(0, os.SEEK_END)
            log.write(b"\n" + line)
            tracemalloc.start()
            try:
                shown = message(log)
                peak = tracemalloc.get_traced_memory()[1]
            finally:
                tracemalloc.stop()
            self.assertIn(" at 2026-01-0", shown)
            self.assertLess(peak, 1 << 20)
            # Text that only looks like the start of a line because the tail begins there.
            log.seek(0)
            log.truncate()
            log.write(b"x" * 100 + line + b"y" * (8192 - len(line)))
            self.assertNotIn(" at 2026-01-0", message(log))

    def test_root_skips_only_launcher_fixtures(self):
        with patch("os.getuid", return_value=0):
            suite = runpy.run_path(str(Path(__file__).resolve()))
        for name in ("Launch", "Projects"):
            self.assertTrue(suite[name].__unittest_skip__)
            self.assertIn("non-root", suite[name].__unittest_skip_why__)

    def test_docs(self):
        for suffix in (".md", ".ja.md"):
            for path in ("README", "docs/claude"):
                doc = (ROOT / (path + suffix)).read_text()
                self.assertIn("<STATE>/.claude/", doc)
                self.assertIn("<STATE>/.claude.json", doc)
            self.assertIn("3.9", (ROOT / ("README" + suffix)).read_text())


class ProjectFiles(unittest.TestCase):
    """Parsing rules, without a file system or Docker."""
    @classmethod
    def setUpClass(cls):
        cls.mod = runpy.run_path(str(ROOT / "host/bin/launch.py"))

    def refuse(self, text, message=""):
        with self.assertRaisesRegex(self.mod["Failure"], message):
            self.mod["parse_project"](text)

    def test_example(self):
        text = (ROOT / "host/config/project.example.json").read_text()
        self.refuse(text, "image ID")
        text = text.replace("REPLACE_WITH_THE_64_HEX_DIGITS_OF_YOUR_REVIEWED_IMAGE", "b" * 64)
        self.assertEqual(set(self.mod["parse_project"](text)), {"codex", "claude"})

    def test_strict_json(self):
        good = {"workspace": "/w", "state": "/s", "image": IMAGE}
        one = json.dumps(good)
        for text, message in (
                ("", "invalid JSON"), ("{", "invalid JSON"), ('{"codex": NaN}', "invalid JSON"),
                ("[" * 100000, "invalid JSON"), ("[]", "expected an object"), ("{}", "expected an object"),
                (f'{{"codex": {one}, "codex": {one}}}', "duplicate key"),
                (f'{{"codex": {one[:-1]}, "state": "/x"}}}}', "duplicate key"),
                (f'{{"gemini": {one}}}', "unknown setting"),
                (json.dumps({"codex": dict(good, api_key="secret-marker")}), "needs exactly"),
                (json.dumps({"codex": {"workspace": "/w", "state": "/s"}}), "needs exactly"),
                (json.dumps({"codex": "text"}), "needs exactly")):
            with self.subTest(text=text[:60]):
                self.refuse(text, message)
        with self.assertRaises(self.mod["Failure"]) as caught:
            self.mod["parse_project"](json.dumps({"codex": dict(good, secret_marker="secret-marker")}))
        self.assertNotIn("secret", str(caught.exception))

    def test_values_are_plain_paths(self):
        for path in ("relative", "~/app", "$HOME/app", "${HOME}/app", "/a/$(touch x)", "/a/`id`", "/a;b", "/a b",
                     "/a,dst=/etc", "/a:b", "/a/../b", "/a/", "/a//b", "//a", "/a\n", "", 7, None, ["/a"]):
            for key in ("workspace", "state"):
                with self.subTest(path=path, key=key):
                    values = {"workspace": "/w", "state": "/s", "image": IMAGE, key: path}
                    self.refuse(json.dumps({"codex": values}), f"codex.{key}")
        for image in ("app:latest", "sha256:" + "b" * 63, IMAGE + " --privileged", IMAGE.upper()):
            self.refuse(json.dumps({"codex": {"workspace": "/w", "state": "/s", "image": image}}), "image ID")

    def test_static_repo(self):
        repo = self.mod["static_repo"]
        home = str(Path.home())
        for line, value in (("REPO=/srv/app", "/srv/app"), ("REPO=$HOME/app", home + "/app"),
                            ('REPO="${HOME}/app"  # dev', home + "/app"), ("  REPO=/a\n# REPO=/b", "/a")):
            self.assertEqual(repo("PROD=/p\n" + line + "\nALLOW=x\n"), value)
        for text in ("", "REPO=~/app", "REPO='$HOME/app'", "REPO=$(pwd)", "REPO=/a\nREPO=/b", "REPO=/a; id",
                     "if x; then REPO=/a; fi", "N=app\nREPO=$HOME/$N", "REPO=/a\nREPO+=b", 'REPO="/a'):
            with self.subTest(text=text):
                self.assertIsNone(repo(text))

    def test_docs(self):
        for name in ("README", "docs/codex", "docs/claude"):
            for suffix in (".md", ".ja.md"):
                text = (ROOT / (name + suffix)).read_text()
                self.assertTrue("--project" in text and "~/.config/autoloop/projects" in text, name + suffix)
        for suffix in (".md", ".ja.md"):  # switching agents changes a file that needs a human review
            text = (ROOT / ("README" + suffix)).read_text().split("#### ")
            section = next(part for part in text if "take turns" in part or "交代で使う" in part)
            self.assertIn("--reviewed <SHA>", section)
            self.assertIn("needs-human", section)


class Fixture(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        self.base = base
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
                        HOME=str(host), APP_WORKSPACE=str(work), CASE="ok")
        for agent in ("codex", "claude"):
            self.env[f"AUTOLOOP_{agent.upper()}_STATE"] = str(self.home)
            self.env[f"AUTOLOOP_{agent.upper()}_IMAGE"] = IMAGE
        for name, body in {
            "docker": DOCKER,
            "git": '#!/bin/sh\nwhile [ "$1" = -c ]; do shift 2; done; case $1 in rev-parse) pwd;; branch) echo main;; esac',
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


@unittest.skipIf(os.getuid() == 0 or os.getgid() == 0, "launcher requires non-root UID and GID")
class Launch(Fixture):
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
        self.expect(73)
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

    def test_recover_starts_no_agent(self):
        def start(*options):
            done = subprocess.run([ROOT / "run.sh", "--agent", "codex", "--timeout", "8", "--recover", *options],
                                  env=self.env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=12)
            return done.returncode, done.stdout
        code, output = start()
        self.assertEqual(code, 0, output)
        self.assertIn("no agent was started", output)
        self.assertEqual(self.log.read_text().split(), "create inspect start check stop rm".split())
        for bad in ("--check", "--diagnose", "--list-projects", "--cycles=1", "--max-usage=80"):
            self.assertEqual(start(bad)[0], 2, bad)

    def test_max_usage(self):
        def start(*options):
            done = subprocess.run([ROOT / "run.sh", "--timeout", "8", "--cycles", "3", *options], env=self.env,
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=12)
            return done.returncode, done.stdout
        code, output = start("--agent", "codex", "--max-usage", "80")
        self.assertEqual(code, 1, output)
        self.assertIn("update the loop scripts", output)
        self.assertNotIn("loop", self.log.read_text())
        with (self.control / "codex-cycle.sh").open("a") as script:
            script.write("# reads AUTOLOOP_MAX_USAGE\n")
        text = (self.control / "autoloop.sh").read_text()
        (self.control / "autoloop.sh").write_text('echo "$AUTOLOOP_MAX_USAGE" >"$HOME/max"\n' + text)
        self.assertEqual(start("--agent", "codex", "--max-usage", "80")[0], 0)
        self.assertEqual((self.home / "max").read_text(), "80\n")
        self.assertEqual(start("--agent", "codex")[0], 0)
        self.assertEqual((self.home / "max").read_text(), "\n")
        for bad in (("--max-usage", "0"), ("--max-usage", "101"), ("--max-usage", "80", "--agent", "claude"),
                    ("--max-usage", "80", "--check")):
            self.assertEqual(start("--agent", "codex", *bad)[0], 2)

    def test_usage_limit_exit(self):
        self.env["RESULT"] = "75"
        self.assertIn("usage limit reached", self.expect(75))


@unittest.skipIf(os.getuid() == 0 or os.getgid() == 0, "launcher requires non-root UID and GID")
class Recovery(Fixture):
    """Real Git, fake Docker and agent. Exercise the container code via run.sh."""
    feature = "feat/autocycle-20260102-030405-123"

    def setUp(self):
        super().setUp()
        (self.base / "git").unlink()
        self.work = self.control.parent
        self.deploy = self.work / ".deploy"
        self.deploy.mkdir()
        self.lock = self.deploy / ".codex-loop.lock"
        self.lock.touch()
        self.env.update(GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1")
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "test")
        self.git("config", "user.email", "test@example.invalid")
        (self.work / ".gitignore").write_text(".deploy/\nlabel\npgid\n")
        with (self.control / "autoloop.sh").open("w") as out:
            out.write(f"""
if test "$CASE" = wait; then
    git switch -qc {self.feature} || exit 1
    trap 'exit 130' TERM
    touch "$HOME/started"
    while :; do sleep 1; done
fi
test "$(git branch --show-current)" = "${{TARGET:-main}}" || exit 2
echo cycle >> "$HOME/completed"
""")
        self.git("add", ".")
        self.git("commit", "-qm", "base")
        self.original = self.git("rev-parse", "HEAD")
        self.git("switch", "-qc", self.feature)

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.work, env=self.env, text=True).strip()

    def diagnose(self, result, *extra):
        run = subprocess.run([ROOT / "run.sh", "--agent", "codex", "--diagnose", *extra],
                             env=self.env, capture_output=True, text=True, timeout=10)
        output = run.stdout + run.stderr
        self.assertEqual(run.returncode, result, output)
        self.assertNotIn("secret-marker", output)
        return output

    def refused(self, message):
        before = self.git("show-ref"), self.git("branch", "--show-current"), self.git("status", "--porcelain")
        self.assertIn(message, self.expect(1))
        self.assertEqual(before, (self.git("show-ref"), self.git("branch", "--show-current"),
                                  self.git("status", "--porcelain")))
        self.assertFalse((self.home / "completed").exists())
        self.assertFalse((self.deploy / "request").exists())

    def test_interrupt_and_timeout_then_restart(self):
        self.git("switch", "-q", "main")
        self.git("branch", "-d", self.feature)
        for index, interrupt in enumerate((True, False), 1):
            self.env["CASE"] = "wait"
            proc = self.run_cli(timeout=8 if interrupt else 3)
            for _ in range(180):
                if (self.home / "started").exists():
                    break
                time.sleep(.015)
            if interrupt:
                proc.send_signal(signal.SIGINT)
            out, _ = proc.communicate(timeout=10)
            self.assertEqual(proc.returncode, 130 if interrupt else 124, out)
            self.assertEqual(self.git("branch", "--show-current"), self.feature)
            (self.home / "started").unlink()
            self.env["CASE"] = "ok"
            self.assertEqual(self.expect(0).count("recovered clean autocycle"), 1)
            self.assertEqual(self.git("branch", "--format=%(refname:short)"), "main")
            self.assertEqual(self.git("rev-parse", "HEAD"), self.original)
            self.assertEqual((self.home / "completed").read_text(), "cycle\n" * index)

    def test_hooks_and_custom_target(self):
        self.git("branch", "-m", "main", "release")
        self.env["TARGET"] = "release"
        with (self.control / "config").open("a") as stream:
            stream.write("\nAUTOLOOP_BRANCH=release\n")
        self.git("commit", "-qam", "config")
        self.git("branch", "-f", "release", "HEAD")
        for name in ("post-checkout", "reference-transaction", "post-index-change"):
            hook = self.work / ".git/hooks" / name
            hook.write_text("#!/bin/sh\ntouch hook-ran\necho secret-marker\n")
            hook.chmod(0o755)
        self.lock.unlink()
        self.assertIn("recovered", self.expect(0))
        self.assertFalse((self.work / "hook-ran").exists())
        self.assertEqual(self.git("branch", "--show-current"), "release")

    def test_dirty_and_untracked(self):
        marker = self.work / "secret-marker"
        self.git("config", "status.showUntrackedFiles", "no")
        marker.touch()
        self.refused("uncommitted or untracked")
        marker.unlink()
        (self.work / ".gitignore").write_text(".deploy/\nlabel\npgid\nchanged\n")
        self.refused("uncommitted or untracked")
        self.git("add", ".gitignore")
        self.refused("uncommitted or untracked")
        self.git("commit", "-qm", "work")
        self.refused("commits differ")

    def test_other_branches(self):
        for bad in ("feat/secret-marker", self.feature + "x", "feat/autocycle-20260230-030405-1"):
            self.git("branch", "-m", bad)
            self.refused("not on the target")
        self.git("switch", "--detach", "-q")
        self.refused("not on the target")

    def test_operations(self):
        for name in ("index.lock", "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD",
                     "rebase-apply", "rebase-merge", "sequencer", "BISECT_START"):
            marker = self.work / ".git" / name
            marker.touch()
            self.refused("index is locked" if name == "index.lock" else "operation in progress")
            marker.unlink()

    def test_lock(self):
        with self.lock.open("r") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.refused("another loop")
            self.assertIn("another loop", self.diagnose(1))
        self.lock.unlink()
        self.lock.symlink_to("missing")
        self.refused("unsafe deployment")
        self.assertTrue(self.lock.is_symlink())

    def test_diagnostic(self):
        def snapshot():
            return {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.work.rglob("*")
                    if p.is_file() and p.name != "label"}
        self.lock.unlink()
        (self.deploy / "request").write_text("secret-marker")
        for expected in (1, 0):
            before = snapshot()
            output = self.diagnose(expected)
            self.assertIn("Wrapper: PASS", output)
            self.assertIn("clean autocycle branch" if expected else "Branch: PASS", output)
            self.assertEqual(before, snapshot())
            self.assertEqual(self.log.read_text().split(), "create inspect start check stop rm".split())
            self.log.unlink()
            if expected:
                self.git("switch", "-q", "main")

    def test_invalid_wrapper(self):
        (self.control / "codex-cycle.sh").write_text("echo secret-marker; exit 1\n")
        self.git("commit", "-qam", "invalid wrapper")
        self.assertIn("Wrapper: FAIL", self.diagnose(1))
        self.refused("wrapper preflight failed")

    def test_diagnose_existing_lock(self):
        self.assertIn("clean autocycle", self.diagnose(1))
        self.assertEqual(self.git("branch", "--show-current"), self.feature)
        self.assertTrue(self.lock.exists())

    def test_exclusive_options(self):
        for args in (("--sync-backlog",), ("--import-backlog", "backlog/test"),
                     ("--cycles", "1"), ("--check",), ("--list-projects",)):
            self.diagnose(2, *args)
        self.assertFalse(self.log.exists())

    def test_missing_git(self):
        self.env["CASE"] = "no-git"
        self.assertIn("cannot inspect", self.expect(1))
        self.assertIn("Git: FAIL", self.diagnose(1))

    def test_git_failure(self):
        git = shutil.which("git")
        for action, message in (("status", "cannot inspect"), ("switch", "failed to switch"),
                                ("branch -d", "could not safely remove")):
            script = self.base / "git"
            script.write_text(f'#!/bin/sh\ncase " $* " in *" {action} "*) echo secret-marker >&2; exit 1;; esac\n'
                              f'exec "{git}" "$@"\n')
            script.chmod(0o755)
            self.assertIn(message, self.expect(1))
            script.unlink()
            self.assertEqual(self.git("branch", "--show-current"), "main" if action == "branch -d" else self.feature)
            self.assertEqual(self.git("rev-parse", self.feature), self.original)
            self.assertFalse((self.home / "completed").exists())


@unittest.skipIf(os.getuid() == 0 or os.getgid() == 0, "launcher requires non-root UID and GID")
class Projects(Fixture):
    """Named projects. The stale environment of another project stays set in every test."""

    def setUp(self):
        super().setUp()
        self.host = Path(self.env["HOME"])
        self.folder = self.host / ".config/autoloop/projects"
        self.folder.mkdir(parents=True)
        for path in (self.folder, self.folder.parent):
            path.chmod(0o700)
        self.stale = [self.env["APP_WORKSPACE"], str(self.home)]
        self.config = {}
        for project, agents in (("myapp", ("codex", "claude")), ("another-app", ("codex",))):
            self.config[project] = {agent: self.tree(project, agent) for agent in agents}
            self.save(project)

    def tree(self, project, agent):
        work, home = self.base / f"{project}-{agent}", self.base / f"{project}-{agent}-home"
        shutil.copytree(self.control.parent, work)
        shutil.copytree(self.home, home)
        home.chmod(0o700)
        shutil.copy(ROOT / f"container/config.{agent}.example", work / ".autoloop/config")
        return {"workspace": str(work), "state": str(home), "image": IMAGE}

    def save(self, project, text=None):
        path = self.folder / f"{project}.json"
        path.write_text(json.dumps(self.config[project]) if text is None else text)
        path.chmod(0o600)
        return path

    def deploy(self, name, repo):
        path = self.host / ".config/autodeploy"
        path.mkdir(exist_ok=True)
        path.chmod(0o700)
        (path / f"{name}.conf").write_text(f"REPO={repo}\ntouch {self.base}/sourced\n")
        (path / f"{name}.conf").chmod(0o600)

    def cli(self, *args):
        self.env["EXPECTED"] = "claude" if "claude" in args else "codex"
        done = subprocess.run([ROOT / "run.sh", *args], env=self.env, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True, timeout=30)
        self.assertNotIn("secret-marker", done.stdout)
        self.assertFalse((self.base / "sourced").exists())
        return done.returncode, done.stdout

    def test_sync_requires_matched_project_launch(self):
        for extra in ([], ["--project", "myapp", "--check"], ["--list-projects"]):
            code, _ = self.cli("--agent", "codex", "--sync-backlog", *extra)
            self.assertEqual(code, 2)
        code, output = self.cli("--agent", "codex", "--project", "myapp", "--sync-backlog")
        self.assertEqual(code, 1, output)
        self.assertIn("matching deployment", output)
        self.assertFalse(self.log.exists())

    def start(self, project, agent="codex"):
        return self.cli("--project", project, "--agent", agent, "--cycles", "3", "--timeout", "20")

    def refuse(self, message, project="myapp", agent="codex", status=1):
        """Both a launch and --check stop, and no container is created."""
        code, output = self.start(project, agent)
        self.assertEqual(code, status, output)
        self.assertIn(message, output)
        code, output = self.cli("--project", project, "--agent", agent, "--check")
        self.assertEqual(code, 1, output)
        self.assertIn(message, output)
        self.assertIn("Result: NOT READY", output)
        self.assertFalse(self.log.exists(), "a container command ran")

    def snapshot(self):
        return {str(path): (path.lstat().st_mtime_ns, path.lstat().st_ctime_ns)
                for path in self.base.rglob("*") if self.host not in path.parents}

    def test_switch_projects(self):
        for project, agent in (("myapp", "codex"), ("myapp", "claude"), ("another-app", "codex")):
            with self.subTest(project=project, agent=agent):
                code, output = self.start(project, agent)
                self.assertEqual(code, 0, output)
                self.assertIn(f"autoloop: project {project}\n", output)
                mounts = json.loads(Path(str(self.log) + ".mounts").read_text())
                expected = self.config[project][agent]
                self.assertEqual(sorted(mounts.values()), sorted([expected["workspace"], expected["state"]]))
                created = json.loads(Path(str(self.log) + ".create").read_text())
                self.assertIn(f"autoloop.project={project}", created)
                self.assertNotIn(str(self.host), " ".join(created))

    def test_no_fallback_to_environment(self):
        del self.config["myapp"]["claude"]
        self.save("myapp")
        self.refuse("project myapp has no claude settings", agent="claude")
        del self.config["myapp"]["codex"]["state"]
        self.save("myapp")
        self.refuse("codex needs exactly")
        self.refuse("project missing is not configured", project="missing")

    def test_environment_mode_ignores_projects(self):
        self.save("myapp", "{broken")
        code, output = self.cli("--agent", "codex", "--cycles", "3", "--timeout", "20")
        self.assertEqual(code, 0, output)
        self.assertNotIn("project", output)
        mounts = json.loads(Path(str(self.log) + ".mounts").read_text())
        self.assertEqual(sorted(mounts.values()), sorted(self.stale))
        self.assertNotIn("autoloop.project", Path(str(self.log) + ".create").read_text())

    def test_bad_names_and_options(self):
        for name in ("", "..", "../myapp", "a/b", "/etc/passwd", "My", "a.b", "-a", "a b", "a\n", "a" * 65, "ä"):
            with self.subTest(name=name):
                code, _ = self.cli(f"--project={name}", "--agent", "codex")
                self.assertEqual(code, 2)
        for args in (("--project", "myapp"), ("--check",), (), ("--list-projects", "--agent", "codex"),
                     ("--list-projects", "--project", "myapp"), ("--list-projects", "--check")):
            self.assertEqual(self.cli(*args)[0], 2)
        self.assertFalse(self.log.exists())

    def test_links_and_file_types(self):
        path = self.folder / "myapp.json"
        real = self.base / "real.json"
        path.rename(real)
        path.symlink_to(real)
        self.refuse("links are refused")
        path.unlink()
        os.link(real, path)
        self.refuse("not a private regular file")
        path.unlink()
        os.mkfifo(path, 0o600)
        self.refuse("not a private regular file")
        path.unlink()
        path.mkdir(mode=0o700)
        self.refuse("not a private regular file")

    def test_linked_directories(self):
        for path in (self.folder, self.folder.parent, self.folder.parent.parent):
            with self.subTest(path=path.name):
                real = self.base / "moved"
                path.rename(real)
                path.symlink_to(real)
                self.refuse("without links")
                path.unlink()
                real.rename(path)

    def test_permissions(self):
        for path, mode, good in ((self.folder / "myapp.json", 0o640, 0o600), (self.folder / "myapp.json", 0o604, 0o600),
                                 (self.folder, 0o750, 0o700), (self.folder.parent, 0o711, 0o700),
                                 (self.folder.parent.parent, 0o775, 0o755), (self.host, 0o777, 0o755)):
            with self.subTest(path=path.name, mode=oct(mode)):
                path.chmod(mode)
                self.refuse("private regular file" if path.suffix else "unsafe owner or permissions")
                path.chmod(good)
        self.assertEqual(self.start("myapp")[0], 0)

    def test_owner(self):
        mod = runpy.run_path(str(ROOT / "host/bin/launch.py"))
        with patch.dict(os.environ, HOME=str(self.host)):
            os.close(mod["open_projects"]())
            folder = os.open(self.folder, os.O_DIRECTORY)
            self.addCleanup(os.close, folder)
            with patch("os.getuid", return_value=os.getuid() + 1):
                with self.assertRaisesRegex(mod["Failure"], "unsafe owner"):
                    mod["open_projects"]()
                with self.assertRaisesRegex(mod["Failure"], "file we own"):
                    mod["read_project"](folder, "myapp")

    def test_swap_after_open(self):
        """A replaced directory or file does not reach an already checked read."""
        mod = runpy.run_path(str(ROOT / "host/bin/launch.py"))
        with patch.dict(os.environ, HOME=str(self.host)):
            folder = mod["open_projects"]()
        self.addCleanup(os.close, folder)
        self.folder.rename(self.base / "old")
        self.folder.mkdir()
        (self.folder / "myapp.json").write_text('{"codex": "swapped"}')
        self.assertEqual(mod["read_project"](folder, "myapp"), self.config["myapp"])
        read = os.fdopen

        def swap(fd, *args):
            new = self.base / "new"
            new.write_text("swapped")
            new.rename(self.base / "old/myapp.json")
            return read(fd, *args)

        with patch("os.fdopen", side_effect=swap):
            self.assertEqual(mod["read_project"](folder, "myapp"), self.config["myapp"])
        self.assertEqual((self.base / "old/myapp.json").read_text(), "swapped")

    def test_large_and_binary(self):
        self.save("myapp", " " * 65537)
        self.refuse("too large")
        (self.folder / "myapp.json").write_bytes(b"\xff\xfe{")
        self.refuse("cannot read the file")

    def test_settings_never_run_commands(self):
        marker = self.base / "ran"
        for value in (f"$(touch {marker})", f"/x;touch {marker}", f"`touch {marker}`", f"/x,dst=/y"):
            for key in ("workspace", "state", "image"):
                settings = dict(self.config["myapp"]["codex"], **{key: value})
                self.save("myapp", json.dumps({"codex": settings}))
                self.refuse(f"codex.{key}")
        self.assertFalse(marker.exists())

    def test_shared_directories(self):
        mine = self.config["myapp"]["codex"]
        other = self.config["another-app"]["codex"]
        for key, value in (("workspace", other["workspace"]), ("state", other["state"]), ("state", other["workspace"]),
                           ("workspace", other["workspace"] + "/.autoloop")):
            with self.subTest(key=key, value=value):
                self.save("myapp", json.dumps({"codex": dict(mine, **{key: value})}))
                self.refuse(f"codex.{key} overlaps another-app")
        alias = self.base / "alias"
        alias.symlink_to(other["state"])
        self.save("myapp", json.dumps({"codex": dict(mine, state=str(alias))}))
        self.refuse("overlaps another-app")
        inside = Path(mine["workspace"]) / "home"
        inside.mkdir(mode=0o700)
        self.save("myapp", json.dumps({"codex": dict(mine, state=str(inside))}))
        self.refuse("overlapping mounts")

    def test_agents_of_one_project(self):
        both = self.config["myapp"]
        both["claude"]["state"] = both["codex"]["state"]
        self.save("myapp")
        self.refuse("codex.state overlaps myapp: claude.state")
        both["claude"]["state"] = both["claude"]["workspace"] + "-home"
        both["claude"]["workspace"] = both["codex"]["workspace"]
        self.save("myapp")
        self.assertEqual(self.start("myapp")[0], 0)
        # One shared workspace is configured for one agent at a time.
        code, output = self.start("myapp", "claude")
        self.assertEqual(code, 1)
        self.assertIn("configured agent does not match", output)

    def test_other_project_must_be_readable(self):
        self.save("another-app", "{broken")
        self.refuse("project another-app: invalid JSON")
        self.save("another-app")
        (self.folder / "Bad.json").write_text("{}")
        self.refuse("invalid project names")

    def test_configuration_is_never_mounted(self):
        inside = self.folder / "state"
        shutil.copytree(self.home, inside)
        inside.chmod(0o700)
        self.save("myapp", json.dumps({"codex": dict(self.config["myapp"]["codex"], state=str(inside))}))
        self.refuse("host configuration must stay outside")

    def test_deploy_service_must_match(self):
        work = self.config["myapp"]["codex"]["workspace"]
        for name in ("myapp", "myapp-codex"):
            self.deploy(name, work)
            code, output = self.cli("--project", "myapp", "--agent", "codex", "--check")
            self.assertEqual(code, 0, output)
            self.assertIn("Deployment: PASS\n", output)
            code, output = self.start("myapp")
            self.assertEqual(code, 0, output)
            self.assertNotIn("no deploy config", output)
            self.log.unlink()
            (self.host / f".config/autodeploy/{name}.conf").unlink()
        self.deploy("another-app", work)
        self.refuse("belongs to deploy service another-app")
        self.deploy("myapp", work)
        self.refuse("several deploy services")

    def accept(self, deployment, agent="codex"):
        """--check and a launch both go ahead, with the given deployment line."""
        code, output = self.cli("--project", "myapp", "--agent", agent, "--check")
        self.assertEqual(code, 0, output)
        self.assertIn(f"Deployment: {deployment}", output)
        code, output = self.start("myapp", agent)
        self.assertEqual(code, 0, output)
        self.assertEqual("no deploy config could be matched" in output, deployment != "PASS\n")
        self.log.unlink()

    def test_known_deploy_mismatch(self):
        """A readable service that watches another workspace would leave the request unanswered."""
        elsewhere = self.base / "elsewhere"
        self.deploy("myapp", elsewhere)
        self.refuse("another REPO is set in: myapp)")
        self.deploy("another-app", self.config["another-app"]["codex"]["workspace"])
        self.refuse("another REPO is set in: myapp)")
        self.deploy("myapp-codex", elsewhere)
        self.refuse("another REPO is set in: myapp, myapp-codex)")
        # Either allowed name is enough.
        self.deploy("myapp-codex", self.config["myapp"]["codex"]["workspace"])
        self.accept("PASS\n")

    def test_sync_uses_matching_service_before_agent(self):
        self.deploy("myapp-codex", self.config["myapp"]["codex"]["workspace"])
        path = self.host / ".config/autodeploy/myapp-codex.conf"
        path.write_text(path.read_text().splitlines()[0] + f"\ntouch {self.base}/matched\nexit 42\n")
        code, output = self.cli("--agent", "codex", "--project", "myapp", "--sync-backlog")
        self.assertEqual(code, 1, output)
        self.assertIn("backlog sync failed", output)
        self.assertTrue((self.base / "matched").exists())
        self.assertFalse(self.log.exists())

    def test_deploy_service_per_agent(self):
        self.deploy("myapp", self.config["myapp"]["codex"]["workspace"])
        self.accept("PASS\n")
        self.refuse("another REPO is set in: myapp)", agent="claude")
        self.deploy("myapp-claude", self.config["myapp"]["claude"]["workspace"])
        self.accept("PASS\n", agent="claude")
        self.accept("PASS\n")

    def test_unknown_deploy_service(self):
        self.accept("NOT CHECKED")  # no deploy directory
        self.deploy("another-app", self.config["another-app"]["codex"]["workspace"])
        self.accept("NOT CHECKED")  # only services of other projects
        self.deploy("myapp", "$(pwd)")
        self.accept("NOT CHECKED")
        # One unreadable candidate could still be the right one.
        self.deploy("myapp-codex", self.base / "elsewhere")
        self.accept("NOT CHECKED")
        self.deploy("myapp", self.base / "elsewhere")
        (self.host / ".config/autodeploy/myapp.conf").chmod(0o620)
        self.accept("NOT CHECKED")

    def test_in_use(self):
        for key in ("workspace", "state"):
            fd = os.open(self.config["myapp"]["codex"][key], os.O_DIRECTORY)
            fcntl.flock(fd, fcntl.LOCK_EX)
            self.refuse("in use", status=73)
            os.close(fd)

    def test_list(self):
        code, output = self.cli("--list-projects")
        self.assertEqual(code, 0, output)
        self.assertEqual([line.split() for line in output.splitlines()],
                         [["PROJECT", "AGENTS"], ["another-app", "codex"], ["myapp", "codex,claude"]])
        self.save("another-app", "{broken")
        code, output = self.cli("--list-projects")
        self.assertEqual(code, 1)
        self.assertIn("INVALID", output)
        self.assertIn("codex,claude", output)
        self.assertNotIn(str(self.base), output)
        shutil.rmtree(self.folder)
        code, output = self.cli("--list-projects")
        self.assertEqual(code, 1)
        self.assertIn("create ~/.config/autoloop/projects", output)
        self.assertFalse(self.log.exists())

    def test_check_changes_nothing(self):
        work = Path(self.config["myapp"]["codex"]["workspace"])
        (work / ".deploy").mkdir()
        (work / ".deploy/request").write_text("pending")
        before = self.snapshot()
        code, output = self.cli("--project", "myapp", "--agent", "codex", "--check")
        self.assertEqual(code, 0, output)
        self.assertEqual(self.snapshot(), before)
        self.assertFalse(self.log.exists())
        for line in ("Project: myapp", "Agent: codex", "Config: PASS", "Workspace: PASS", "State: PASS", "Docker: PASS",
                     "Image: PASS", "Authentication: NOT CHECKED", "Result: READY FOR LAUNCH"):
            self.assertIn(line, output.splitlines())
        self.assertRegex(output, r"SELinux: (NOT APPLICABLE|FAIL)")
        self.assertRegex(output, r"Isolation: NOT CHECKED")
        self.assertIn("Branch and working tree: NOT CHECKED", output)
        self.assertNotIn(str(self.base), output)

    def test_check_reports_failures(self):
        for case, line in (("noimage", "Image: FAIL"), ("volume", "Image: FAIL (the image declares extra volumes)"),
                           ("daemon", "Docker: FAIL")):
            self.env["CASE"] = case
            code, output = self.cli("--project", "myapp", "--agent", "codex", "--check")
            self.assertEqual(code, 1)
            self.assertIn(line, output)
            self.assertIn("Result: NOT READY", output)
        self.assertIn("Image: NOT CHECKED", output)
        self.assertFalse(self.log.exists())

    def test_check_environment(self):
        code, output = self.cli("--agent", "codex", "--check")
        self.assertEqual(code, 0, output)
        self.assertIn("Project: (environment)", output)
        self.assertFalse(self.log.exists())


if __name__ == "__main__":
    unittest.main()
