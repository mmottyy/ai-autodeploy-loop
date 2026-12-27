"""One disposable local Docker container per guarded autoloop run."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import time
import uuid

# Shell configuration is executable project code. Never source it on the host.
CHECK = r"""
test "$(id -u)" != 0 && test -w /workspace && test -w "$HOME" || exit 1
test ! -S /var/run/docker.sock
test -w .git
test ! -L .deploy
test "$(git rev-parse --show-toplevel)" = /workspace
remotes=$(git remote)
changes=$(git status --porcelain)
test -z "$remotes"
test -z "$changes"
. ./.autoloop/config
test "${AUTOLOOP_AGENT:-codex}" = "$1"
test "$AUTOLOOP_GUARD_CODEX" = yes
test "$AUTOLOOP_CODEX_ISOLATION" = docker
test -n "$AUTOLOOP_CYCLE_CMD"
test -n "$AUTOLOOP_VERIFY_CMD"
test "$(git branch --show-current)" = "${AUTOLOOP_BRANCH:-main}"
export AUTOLOOP_AGENT="$1"
sh .autoloop/codex-cycle.sh --preflight
"""
LOGIN = {
    "codex": r"""
CODEX_SOURCE_ONLY=yes
. ./.autoloop/codex-cycle.sh
login=$(codex_cli login status 2>&1)
printf '%s\n' "$login" | grep -Fxq 'Logged in using ChatGPT'
""",
    "claude": r"""
status=$(env -i PATH="$PATH" HOME="$HOME" claude auth status)
printf '%s' "$status" | jq -es 'length == 1 and .[0].loggedIn == true and .[0].authMethod == "claude.ai"' >/dev/null || exit 1
""",
}


class Failure(Exception):
    def __init__(self, message, code=1):
        super().__init__(message)
        self.code = code


def cancel(sig, _frame):
    raise Failure("interrupted", 128 + sig)


def arguments():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--agent", choices=LOGIN, required=True)
    parser.add_argument("--timeout", type=int, default=3600, help="overall seconds")
    parser.add_argument("--cycles", type=int, default=1)
    args = parser.parse_args()
    if not 1 <= args.timeout <= 86400 or not 1 <= args.cycles <= 1000:
        parser.error("expected timeout 1..86400 and cycles 1..1000")
    return args


def directory(key):
    path = Path(os.environ.get(key, ""))
    if not path.is_absolute() or path.is_symlink() or not path.is_dir():
        raise Failure(f"set {key} to an absolute dedicated directory")
    path = path.resolve(strict=True)
    info = path.stat()
    if (info.st_uid != os.getuid() or info.st_mode & 0o022 or
            path in (Path.home().resolve(), Path("/")) or
            not re.fullmatch(r"/[a-zA-Z0-9_./-]+", str(path))):
        raise Failure(f"unsafe {key} path or permissions")
    return path


def validate(work, state):
    if not os.getuid() or not os.getgid() or state.stat().st_mode & 0o077:
        raise Failure("require non-root uid/gid and private state (0700)")
    for path in (work, state):
        if any(root.is_relative_to(path) for root in (Path(__file__).resolve(), Path.home().resolve())):
            raise Failure("host checkout and home must be outside both mounts")
    if work.is_relative_to(state) or state.is_relative_to(work):
        raise Failure("overlapping mounts")
    for root in (state, work):
        for name in (".ssh", ".aws", ".docker", ".git-credentials", ".config/gh"):
            if (root / name).exists() or (root / name).is_symlink():
                raise Failure("unexpected host credential path in mount")
    for name in (".git", ".autoloop"):
        if (work / name).is_symlink() or not (work / name).is_dir():
            raise Failure("expected standalone guarded checkout")
    for name in ("autoloop.sh", "codex-cycle.sh", "config"):
        path = work / ".autoloop" / name
        if path.is_symlink() or not path.is_file():
            raise Failure("missing or linked control file")


# These snippets run only inside the disposable container. Keep the group ID
# out of both persistent mounts and never signal a host process by that ID.
RUN_LOOP = """
import os, signal
if os.getpgrp() != os.getpid():
    os.setsid()
with open('/tmp/autoloop.pgid', 'x') as pid:
    pid.write(str(os.getpid()))
signal.signal(signal.SIGPIPE, signal.SIG_DFL)
signal.signal(signal.SIGXFSZ, signal.SIG_DFL)
os.execlp('sh', 'sh', '.autoloop/autoloop.sh')
"""
TERM_LOOP = """
import os, signal
with open('/tmp/autoloop.pgid') as pid:
    group = int(pid.read(16))
if group > 1 and os.getpgid(group) == group:
    os.killpg(group, signal.SIGTERM)
"""


def selinux_flags(options, locks):
    if not isinstance(options, list):
        raise Failure("cannot determine Docker security options")
    if not any(option.split(",")[0] == "name=selinux" for option in options):
        if Path("/sys/fs/selinux/enforce").exists():
            raise Failure("SELinux host requires Docker SELinux integration")
        return []
    levels = []
    for fd in locks:
        try:
            label = os.getxattr(fd, "security.selinux").rstrip(b"\0").decode("ascii")
        except (OSError, UnicodeError) as error:
            raise Failure("cannot read SELinux labels on workspace and HOME") from error
        match = re.fullmatch(r"[^:]+:[^:]+:container_file_t:(s0:c[0-9]+,c[0-9]+)", label)
        if not match:
            raise Failure("expected private SELinux container_file_t labels on both mounts")
        levels.append(match[1])
    if levels[0] != levels[1]:
        raise Failure("SELinux category mismatch between workspace and agent HOME")
    return ["--security-opt", "label=level:" + levels[0]]


def private_log(work, state):
    # Use the host home directly. validate() excludes it from both mounts.
    home = Path.home().resolve(strict=True)
    if any(home.is_relative_to(root) for root in (work, state)):
        raise Failure("log directory overlaps a mount")
    fd, name = tempfile.mkstemp(dir=home, prefix=".autoloop-", suffix=".log")
    os.fchmod(fd, 0o600)
    print(f"autoloop: private log {name}", flush=True)
    return os.fdopen(fd, "w+b")


def show_events(log):
    # Command text and arbitrary verifier output stay private. Bound memory
    # even if a command writes an arbitrarily long line without a newline.
    log.seek(0)
    while True:
        line = log.readline(2048)
        if not line:
            return
        if not line.endswith(b"\n"):
            while line and not line.endswith(b"\n"):
                line = log.readline(2048)
            continue
        if re.fullmatch(rb"\[autoloop [0-9: -]+\] (?:stopping: |archived startup request as |deploy ok: )[ -~]+\n", line):
            print(line.decode("ascii"), end="", flush=True)


def launch(args):
    prefix = "AUTOLOOP_" + args.agent.upper()
    work = directory("APP_WORKSPACE")
    state = directory(prefix + "_STATE")
    image = os.environ.get(prefix + "_IMAGE", "")
    if not re.fullmatch(r"sha256:[a-f0-9]{64}", image):
        raise Failure(f"set {prefix}_IMAGE to a reviewed local image ID")
    validate(work, state)
    deadline = time.monotonic() + args.timeout

    def docker(*cmd, capture=False, cleanup=False, log=None):
        limit = cleanup if cleanup else deadline - time.monotonic()
        if limit <= 0:
            raise Failure("timeout", 124)
        # Do not forward raw output, including CLI errors and inspect metadata.
        with subprocess.Popen(["docker", "--host", "unix:///var/run/docker.sock", *cmd],
                              stdin=subprocess.DEVNULL, stderr=subprocess.STDOUT if log else subprocess.DEVNULL,
                              stdout=subprocess.PIPE if capture else (log or subprocess.DEVNULL),
                              start_new_session=True) as proc:
            try:
                out, _ = proc.communicate(timeout=limit)
            except BaseException:
                if log and proc.poll() is None:
                    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
                        signal.signal(sig, signal.SIG_IGN)
                    try:
                        docker("exec", cid, "python3", "-I", "-c", TERM_LOOP, cleanup=3)
                        proc.wait(timeout=8)
                    except (Failure, subprocess.TimeoutExpired, OSError):
                        print("autoloop: graceful shutdown incomplete", file=sys.stderr)
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
                raise
        if proc.returncode:
            code = proc.returncode
            raise Failure(f"docker {cmd[0]} failed", code if code > 0 else 128 - code)
        return out

    # Serialize both shared checkouts and shared agent profiles across launchers.
    locks = []
    cid = None
    try:
        for path in (work, state):
            fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW)
            locks.append(fd)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Failure("workspace or agent profile in use") from None
        who = f"{os.getuid()}:{os.getgid()}"
        home = "/home/codex" if args.agent == "codex" else "/home/agent"
        mounts = {"/workspace": str(work), home: str(state)}
        security = json.loads(docker("info", "--format", "{{json .SecurityOptions}}", capture=True))
        flags = selinux_flags(security, locks)
        run_id = uuid.uuid4().hex
        flags += ["--label", f"autoloop.run={run_id}", "--label", f"autoloop.agent={args.agent}"]
        for target, source in mounts.items():
            flags += ["--mount", f"type=bind,src={source},dst={target},bind-recursive=disabled"]
        print(f"autoloop: creating isolated container (autoloop.run={run_id})", flush=True)
        raw = docker("create", "--pull=never", "--init", "--user", who,
                     "--workdir", "/workspace", "--cap-drop=ALL",
                     "--security-opt=no-new-privileges", "--pids-limit=256",
                     "--memory=2g", "--cpus=1", "--log-driver=none",
                     "--env", f"HOME={home}", "--env", f"CODEX_HOME={home}/.codex",
                     *flags, "--entrypoint", "/bin/sleep", image, "infinity", capture=True)
        if not re.fullmatch(rb"[a-f0-9]{64}", raw.strip()):
            raise Failure("invalid container ID")
        cid = raw.strip().decode()
        obj, = json.loads(docker("inspect", "--type=container", cid, capture=True))
        cfg, host = obj["Config"], obj["HostConfig"]
        if (obj["Id"] != cid or obj["Image"] != image or obj["State"]["Status"] != "created"
                or cfg["User"] != who or cfg["WorkingDir"] != "/workspace"
                or host["Privileged"] or host["CapAdd"] or host["CapDrop"] != ["ALL"]
                or not any(x in ("no-new-privileges", "no-new-privileges:true")
                           for x in host["SecurityOpt"])
                or len(obj["Mounts"]) != 2 or any(
                    m["Type"] != "bind" or not m["RW"] or mounts.get(m["Destination"]) != m["Source"]
                    for m in obj["Mounts"])):
            raise Failure("container inspection rejected")
        docker("start", cid)
        execute = ("exec", "-w", "/workspace", "-e", f"MAX_CYCLES={args.cycles}",
                   "-e", "AUTOLOOP_CONFIG=.autoloop/config",
                   "-e", "AUTOLOOP_AGENT=codex", cid)
        print("autoloop: checking workspace and isolation", flush=True)
        try:
            docker(*execute, "sh", "-ecu", CHECK, "check", args.agent)
        except Failure as error:
            if error.code == 1:
                raise Failure("check workspace, agent config and wrapper preflight") from None
            raise
        try:
            docker(*execute, "sh", "-ec", LOGIN[args.agent])
        except Failure as error:
            if error.code in (1, 2):
                login = "codex login" if args.agent == "codex" else "claude auth login"
                raise Failure(f"auth check failed; run {login} in a separate isolated "
                              "container with the same dedicated HOME", error.code) from None
            raise
        print(f"autoloop: starting {args.agent}", flush=True)
        with private_log(work, state) as log:
            try:
                docker(*execute, "python3", "-I", "-c", RUN_LOOP, log=log)
            finally:
                show_events(log)
    finally:
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(sig, signal.SIG_IGN)
        try:
            if cid:
                try:
                    docker("stop", "--timeout", "8", cid, cleanup=20)
                except (Failure, subprocess.TimeoutExpired):
                    print("autoloop: stop failed; forcing removal", file=sys.stderr)
                docker("rm", "-fv", cid, cleanup=20)
        finally:
            for fd in locks:
                os.close(fd)


if __name__ == "__main__":
    args = arguments()
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, cancel)
    try:
        launch(args)
    except Failure as error:
        print(f"autoloop: {error} (exit {error.code})", file=sys.stderr)
        sys.exit(error.code)
    except subprocess.TimeoutExpired:
        print("autoloop: Docker operation timed out", file=sys.stderr)
        sys.exit(124)
    except (OSError, ValueError, KeyError, TypeError):
        sys.exit("autoloop: check Docker, paths and inspect data")
    print("autoloop: finished")
