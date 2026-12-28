"""Look for work and run at most one Codex cycle. systemd starts this every ten minutes.

auto.sh NAME            one step (what the timer runs)
auto.sh NAME --status   show state, reason, next time and recent usage; changes nothing
auto.sh NAME --resume   clear a stop after a human looked at the reason
auto.sh --pause | --unpause   stop or allow new steps of every project

Enabled per project by ~/.config/autoloop/auto/NAME.json. Looking for work needs Git only:
no container and no Codex. Every decision and counter stays on the host.
"""
import argparse
import contextlib
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import runpy
import signal
import stat
import subprocess
import sys
import time

LAUNCHER = Path(__file__).with_name("launch.py")
DEPLOYER = Path(__file__).with_name("autodeploy.sh")
L = runpy.run_path(str(LAUNCHER))
Failure = L["Failure"]
AUTO = "~/.config/autoloop/auto"
WINDOW = 5 * 3600
MAX_WAIT = 6 * 3600   # the reset time is only a hint; look again after this
UNKNOWN_WAIT = 3600   # no reset time, or the usage could not be read
SKEW = 300           # tolerated clock step
LIMITED = 75
STOPPED_BY = tuple(128 + s for s in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM))
DEFAULTS = {"max_runs": 9, "max_usage": 80}
FRESH = {"status": "idle", "reason": "", "until": 0, "runs": [], "imported": "", "interrupted": 0,
         "step": "", "usage": "", "usage_at": 0}


def say(text):
    print(f"auto: {text}", flush=True)


def settings(name):
    """The file is JSON data. Its absence means: not enabled."""
    try:
        folder = L["open_directory"](((".config", 0o022), ("autoloop", 0o077), ("auto", 0o077)))
    except OSError:
        raise Failure(f"not enabled: create {AUTO}/{name}.json (directory 0700, file 0600)") from None
    try:
        text = L["read_private"](folder, name + ".json", 0o077)
        data = json.loads(text, object_pairs_hook=L["unique"], parse_constant=L["no_constant"])
    except FileNotFoundError:
        raise Failure(f"not enabled: create {AUTO}/{name}.json (0600)") from None
    except (OSError, ValueError, RecursionError):
        raise Failure(f"cannot read {AUTO}/{name}.json") from None
    finally:
        os.close(folder)
    if not isinstance(data, dict) or not {"branch"} <= set(data) <= {"branch", *DEFAULTS}:
        raise Failure("auto settings: expected branch, and optionally max_runs and max_usage")
    data = {**DEFAULTS, **data}
    if not isinstance(data["branch"], str) or not re.fullmatch(r"backlog/[A-Za-z0-9_./-]+", data["branch"]):
        raise Failure("auto settings: branch must be backlog/NAME")
    for key, top in (("max_runs", 100), ("max_usage", 100)):
        if type(data[key]) is not int or not 1 <= data[key] <= top:
            raise Failure(f"auto settings: {key} must be a whole number from 1 to {top}")
    return data


def deployment(name):
    """The settings of the deploy service, read by autodeploy.sh itself so both always agree."""
    project = L["select_project"](name, "codex")
    work = L["directory"](project["workspace"], "workspace")
    service = L["check_deployment"](name, "codex", work)
    if not service:
        raise Failure("no matching deploy service")
    done = subprocess.run(["sh", str(DEPLOYER), service, "--config"], env=clean_env(),
                          stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=30)
    values = done.stdout.decode("utf-8", "replace").split("\0")
    if done.returncode or len(values) != 6 or values[5]:
        raise Failure("cannot read the deploy config")
    prod, bare, deny, branch, remote, _ = values
    if not deny.split():
        raise Failure("DENY is empty in the deploy config. List what needs a human before enabling this")
    return prod, bare, branch, remote


def clean_env():
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("GIT_", "DOCKER_", "AUTOLOOP_")) and k != "APP_WORKSPACE"}
    return {**env, "GIT_TERMINAL_PROMPT": "0"}


def git(*args):
    return subprocess.run(["git", *args], env=clean_env(), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, timeout=60, check=True).stdout.decode("utf-8", "replace")


def pending(prod):
    """Unchecked items under Next in the deployed commit, by the rule of codex-cycle.sh."""
    count, inside = 0, False
    for line in git("-C", prod, "show", "HEAD:BACKLOG.md").split("\n"):
        heading = re.match(r"#+[ \t]+(.*)", line)
        if heading or re.match(r"#+[ \t]", line):
            text = re.sub(r"[ \t]+#+[ \t]*$", "", heading[1] if heading else "")
            inside = text.rstrip(" \t") == "Next"
        elif inside and re.match(r"[ \t]*[-+*][ \t]+\[ \][ \t]+[^ \t]", line):
            count += 1
    return count


def valid_state(data, now):
    """Every field and every combination this program writes, and nothing else."""
    if not isinstance(data, dict) or set(data) != set(FRESH) or any(
            type(data[k]) is not type(v) for k, v in FRESH.items()):
        return False
    return (data["status"] in ("idle", "waiting", "running", "recovering", "stopped")
            and (data["step"] in ("import", "cycle", "recovery") if data["status"] == "running" else not data["step"])
            and (bool(data["reason"]) if data["status"] in ("waiting", "stopped") else not data["reason"])
            and (data["until"] > 0 if data["status"] == "waiting" else data["until"] >= 0)
            and data["until"] <= now + MAX_WAIT + SKEW
            and 0 <= data["interrupted"] <= 1
            and len(data["runs"]) <= 100
            and all(type(t) is int and 0 < t <= now + SKEW for t in data["runs"])
            and re.fullmatch(r"(?:[0-9a-f]{40})?", data["imported"]) is not None
            and re.fullmatch(r"[0-9a-z%, ]{0,100}", data["usage"]) is not None
            and 0 <= data["usage_at"] <= now + SKEW)


class State:
    """One private JSON file, replaced as a whole. The lock is held for the whole step.

    Anything unexpected about the files means "stopped", never "first run".
    """

    def __init__(self, name):
        self.names = ((".local", 0o022), ("state", 0o022), ("autoloop", 0o077), (name, 0o077))
        self.data = dict(FRESH)
        self.folder = self.lock = None

    def open(self):
        try:
            self.folder = L["open_directory"](self.names)
        except FileNotFoundError:
            return False
        except OSError:  # also a link, dangling or not
            raise Failure("cannot open ~/.local/state/autoloop safely") from None
        return True

    def acquire(self):
        """False when another step runs. Loads the state, or creates it on the very first run."""
        if not self.open():
            path = Path.home()
            for part, _ in self.names:
                path /= part
                with contextlib.suppress(FileExistsError):
                    path.mkdir(mode=0o700)
            if not self.open():
                raise Failure("cannot create ~/.local/state/autoloop")
        flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
        try:
            self.lock, first = os.open("lock", flags | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=self.folder), True
        except FileExistsError:
            try:
                self.lock, first = os.open("lock", flags, dir_fd=self.folder), False
            except OSError:
                raise Failure("the lock file is not a regular file") from None
        info = os.fstat(self.lock)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1 or info.st_mode & 0o077:
            raise Failure("the lock file is not private")
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        self.load(first)
        if first and self.data == FRESH:
            self.save()
        return True

    def release(self):
        for fd in (self.lock, self.folder):
            if fd is not None:
                os.close(fd)
        self.lock = self.folder = None

    def load(self, first):
        """first: the state file may be missing. Everything else has to be valid."""
        try:
            data = json.loads(L["read_private"](self.folder, "state.json", 0o077),
                              object_pairs_hook=L["unique"], parse_constant=L["no_constant"])
            problem = None if valid_state(data, int(time.time())) else "the state file has unexpected values"
        except FileNotFoundError:
            data, problem = dict(FRESH), None if first else "the state file is missing"
        except (OSError, ValueError, RecursionError, Failure):
            problem = "the state file is unreadable or not a private regular file"
        self.data = {**FRESH, "status": "stopped", "reason": problem} if problem else data

    def save(self, **changes):
        self.data.update(changes)
        name = f".state-{os.getpid()}"
        with contextlib.suppress(FileNotFoundError):
            os.unlink(name, dir_fd=self.folder)
        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=self.folder)
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(self.data, file)
            file.flush()
            os.fsync(file.fileno())
        os.replace(name, "state.json", src_dir_fd=self.folder, dst_dir_fd=self.folder)
        os.fsync(self.folder)

    def rest(self, **changes):
        """Nothing is running. An open wait for usage stays."""
        waiting = time.time() < self.data["until"]
        self.save(status="waiting" if waiting else "idle", reason="usage limit" if waiting else "", step="", **changes)

    def stop(self, reason):
        self.save(status="stopped", reason=reason, step="", interrupted=0)
        say(f"stopped until --resume: {reason}")
        return 1

    def recent(self, now):
        return [t for t in self.data["runs"] if now - WINDOW < t]


def start(name, *options):
    """Run the launcher and relay its output (its own fixed text and checked task lines)."""
    command = [sys.executable, "-I", str(LAUNCHER), "--project", name, "--agent", "codex", *options]
    lines = []
    with subprocess.Popen(command, env=clean_env(), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, start_new_session=True) as proc:
        def forward(sig, _frame):
            proc.send_signal(sig)  # the launcher cleans up and reports it

        old = {sig: signal.signal(sig, forward) for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
        try:
            for raw in proc.stdout:
                line = raw.decode("utf-8", "replace").rstrip("\n")
                lines.append(line)
                print(line, flush=True)
            code = proc.wait()
        finally:
            for sig, handler in old.items():
                signal.signal(sig, handler)
    return code, lines


def why(lines):
    """The last reason of the loop (or the result of its cycle) and of the launcher, without its log paths."""
    found = {}
    for line in lines:
        loop = re.fullmatch(r"\[autoloop [0-9: -]+\] stopping: ([ -~]+)", line)
        own = re.fullmatch(r"autoloop: ([ -~]+)", line)
        if loop:
            found["loop"] = loop[1]
        elif own and own[1].startswith("cycle result: "):
            found.setdefault("loop", own[1])
        elif own and (" (exit " in own[1] or own[1].startswith((
                "graceful shutdown", "stop failed", "operation timed out", "check Docker"))):
            if "launcher" not in found or not own[1].startswith("interrupted "):
                found["launcher"] = own[1]
    return "; ".join(found[k] for k in ("loop", "launcher") if k in found)[:300] or "no reason was given"


def reset_of(lines, now):
    for line in reversed(lines):
        match = re.search(r"\(resets at (\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)Z\)$", line)
        if match:
            try:
                reset = datetime.fromisoformat(match[1]).replace(tzinfo=timezone.utc).timestamp()
            except (ValueError, OverflowError):
                break
            # A minute of slack, never in the past and never far away.
            return int(min(max(reset + 60, now + 60), now + MAX_WAIT))
    return int(now + UNKNOWN_WAIT)


def only_interrupted(code, lines):
    """The run was cut off, cleaned up, and had nothing else to say. A known result always comes first."""
    if f"autoloop: interrupted (exit {code})" not in lines:
        return False
    for line in lines:
        if (re.match(r"\[autoloop [0-9: -]+\] stopping: |autoloop: backlog sync (?:stopped|failed)", line)
                or "graceful shutdown incomplete" in line or "stop failed" in line
                or line.startswith("autoloop: cycle result: ") and not line.endswith((": ready", ": no-work"))):
            return False
    # Once the loop ran, it has to confirm this itself.
    return "autoloop: starting codex" not in lines or "autoloop: the loop ended without a result" in lines


def run(state, step, name, *options, **changes):
    """One launcher run and the state it leads to. Returns (exit code or None when it went well, output).

    "running" is written first. Whoever finds it later knows that no result was seen.
    """
    before = {k: state.data[k] for k in ("status", "reason", "runs")}
    state.save(status="running", step=step, reason="", **changes)
    code, lines = start(name, *options)
    if step == "cycle":
        usage = next((m[1] for m in (re.fullmatch(r"autoloop: usage before the cycle: ([0-9a-z%, ]+)", line)
                                     for line in lines) if m), "")
        if usage:
            state.data.update(usage=usage[:100], usage_at=int(time.time()))
    if code == 0:
        return None, lines
    if step == "cycle" and code == LIMITED:
        now = int(time.time())
        # Only a refusal before the first prompt is free. Anything else may have spent usage.
        free = "autoloop: agent not started" in lines and "autoloop: agent started" not in lines
        until = reset_of(lines, now)
        state.save(status="waiting", reason="usage limit", until=until, step="",
                   **({"runs": before["runs"]} if free else {"interrupted": 0}))
        say(f"waiting for usage until {when(until)}")
        return 0, lines
    if "autoloop: workspace or agent profile in use (exit 73)" in lines or any(
            line.startswith("autoloop: backlog sync stopped: deployment busy") for line in lines):
        # The launcher ended before any work. Everything stays as it was, also a pending recovery.
        state.save(**before, step="")
        say("something else is using this project; trying again later")
        return 0, lines
    if code in STOPPED_BY and only_interrupted(code, lines):
        if state.data["interrupted"]:
            return state.stop(f"{step}: interrupted twice in a row"), lines
        # The launcher cleaned up and said so (shutdown, systemctl stop). The next step reconciles first.
        state.save(status="recovering", step="", interrupted=1)
        say("interrupted; the next step checks the workspace first")
        return code, lines
    return state.stop(f"{step}: {why(lines)}"), lines


def step(name):
    if paused():
        say("paused for all projects")
        return 0
    config = settings(name)
    prod, bare, branch, remote = deployment(name)
    state = State(name)
    try:
        if not state.acquire():
            say("another step is running")
            return 0
        return advance(name, config, state, prod, bare, branch, remote)
    finally:
        state.release()


def advance(name, config, state, prod, bare, branch, remote):
    data = state.data
    if data["status"] == "stopped":
        say(f"stopped: {data['reason']}")
        return 0
    if data["status"] == "running":
        # Killed or power loss: the result of that run is unknown, and it may even still be going on.
        return state.stop(f"{data['step']}: ended without a result")

    if data["status"] == "recovering":
        # No agent here. First leave a clean leftover branch, then require that workspace, remote and
        # production agree. The sync refuses unreleased commits of a cycle whose deployment failed later.
        say("checking the workspace after an interruption")
        for options in (("--recover",), ("--sync-backlog", "--recover")):
            code, _ = run(state, "recovery", name, *options)
            if code is not None:
                return code
            state.save(status="recovering", step="")
        state.rest()

    candidate = "refs/heads/" + config["branch"]
    target = "refs/heads/" + branch
    try:
        refs = dict(reversed(line.split("\t")) for line in
                    git("--git-dir=" + bare, "ls-remote", "--refs", remote, target, candidate).splitlines())
        deployed = git("-C", prod, "rev-parse", "HEAD").strip()
        items = pending(prod)
    except (subprocess.SubprocessError, ValueError):
        say("cannot read the remote or the deployed commit; trying again later")
        return 0
    if target not in refs:
        say("the remote has no deployment branch; trying again later")
        return 0

    behind = refs[target] != deployed
    if refs.get(candidate, data["imported"]) != data["imported"]:
        # Needs no agent, so a wait for usage does not hold it back. It does deploy BACKLOG.md.
        say("new commits on the backlog branch")
        code, lines = run(state, "import", name, "--import-backlog", config["branch"])
        if code is not None:
            return code
        tips = [line[4:] for line in lines if re.fullmatch(r"tip=[0-9a-f]{40}", line)]
        if len(tips) != 1:
            return state.stop("import: the launcher did not report what it checked")
        state.rest(imported=tips[0])
        items = pending(prod)
        behind = False  # the import has just synced both

    if not items:
        say("no work")
        return 0
    now = int(time.time())
    if now < data["until"]:
        say(f"waiting for usage until {when(data['until'])}")
        return 0
    runs = state.recent(now)
    if len(runs) >= config["max_runs"]:
        say(f"{len(runs)} runs in the last 5 hours; next after {when(runs[-config['max_runs']] + WINDOW)}")
        return 0

    say(f"starting one of {items} items")
    state.rest(runs=runs)
    code, _ = run(state, "cycle", name, "--cycles", "1", "--max-usage", str(config["max_usage"]),
                  *(["--sync-backlog"] if behind else []), runs=[*runs, now])
    if code is not None:
        return code
    state.rest(interrupted=0)
    return 0


def when(stamp):
    return f"{datetime.fromtimestamp(stamp, timezone.utc).astimezone():%Y-%m-%d %H:%M %Z}"


def status(name):
    config = settings(name)
    state, now = State(name), int(time.time())
    try:
        if state.open():
            state.load(first=False)
    finally:
        state.release()
    data = state.data
    print(f"Project: {name} (branch {config['branch']})")
    print(f"State: {'paused for all projects, ' if paused() else ''}{data['status']}")
    if data["reason"]:
        print(f"Reason: {data['reason']}")
    if now < data["until"]:
        print(f"Next check of the usage: {when(data['until'])}")
    print(f"Runs in the last 5 hours: {len(state.recent(now))} of {config['max_runs']}")
    print(f"Usage before the last run: {data['usage']} ({when(data['usage_at'])})" if data["usage"]
          else "Usage before the last run: not known yet")
    print(f"Starts below: {config['max_usage']}% usage")
    if data["status"] == "stopped":
        print("Fix the cause, then run auto.sh NAME --resume")
    return 0


def resume(name):
    settings(name)
    project = L["select_project"](name, "codex")
    state = State(name)
    held = []
    try:
        if not state.acquire():
            raise Failure("a step is running")
        data = state.data
        if data["status"] == "running":
            data.update(status="stopped", reason=f"{data['step']}: ended without a result")
        if data["status"] != "stopped":
            say(f"not stopped (state: {data['status']})")
            return 0
        # After a kill the launcher itself may live on. Its result has to be known first.
        for key in ("workspace", "state"):
            L["lock"](L["directory"](project[key], key), held, fcntl.LOCK_EX)
        say(f"clearing: {data['reason']}")
        say("the next step checks the workspace before anything else")
        state.save(status="recovering", reason="", until=0, step="", interrupted=0)
        return 0
    finally:
        for fd in held:
            os.close(fd)
        state.release()


def pause_file():
    return Path.home() / ".config/autoloop/paused"


def paused():
    return os.path.lexists(pause_file())


def main(argv):
    parser = argparse.ArgumentParser(prog="auto.sh", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("name", nargs="?", metavar="NAME")
    group = parser.add_mutually_exclusive_group()
    for option in ("status", "resume", "pause", "unpause"):
        group.add_argument("--" + option, action="store_true")
    args = parser.parse_args(argv)
    if args.pause or args.unpause:
        if args.name:
            parser.error("--pause and --unpause apply to every project")
        if args.pause:
            pause_file().parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            pause_file().touch(mode=0o600)
        else:
            pause_file().unlink(missing_ok=True)
        say("paused; a running step still finishes" if args.pause else "not paused")
        return 0
    if not args.name or not L["valid_name"](args.name):
        parser.error("give a project name")
    if not os.getuid():
        raise Failure("require a non-root user")
    return (status if args.status else resume if args.resume else step)(args.name)


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except Failure as error:
        sys.exit(f"auto: {error}")
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        sys.exit("auto: unexpected data or file access")
