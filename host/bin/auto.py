"""Look for work and run at most one Codex cycle. systemd starts this every ten minutes.

auto.sh NAME            one step (what the timer runs)
auto.sh NAME --status   show state, reason, next time and recent usage; changes nothing
auto.sh NAME --resume   clear a stop after a human looked at the reason
auto.sh --pause | --unpause   stop or allow new steps of every project

Enabled per project by ~/.config/autoloop/auto/NAME.json. Looking for work needs Git only:
no container and no Codex. Every decision and counter stays on the host.
"""
import argparse
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import runpy
import signal
import subprocess
import sys
import tempfile
import time

LAUNCHER = Path(__file__).with_name("launch.py")
L = runpy.run_path(str(LAUNCHER))
Failure = L["Failure"]
AUTO = "~/.config/autoloop/auto"
WINDOW = 5 * 3600
MAX_WAIT = 6 * 3600   # the reset time is only a hint; look again after this
UNKNOWN_WAIT = 3600   # no reset time, or the usage could not be read
BUSY, LIMITED = 73, 75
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
    """Paths from the deploy service. Its config is trusted host shell, as for autodeploy.sh."""
    project = L["select_project"](name, "codex")
    work = L["directory"](project["workspace"], "workspace")
    service = L["check_deployment"](name, "codex", work)
    if not service:
        raise Failure("no matching deploy service")
    folder = L["open_directory"](((".config", 0o022), ("autodeploy", 0o022)))
    try:
        L["read_private"](folder, service + ".conf", 0o022)
    finally:
        os.close(folder)
    conf = Path.home() / ".config/autodeploy" / f"{service}.conf"
    script = '. "$1" >&2; printf "%s\\0" "${PROD:-}" "${BARE:-}" "${DENY:-}" "${BRANCH:-main}" "${REMOTE:-origin}"'
    done = subprocess.run(["sh", "-ec", script, "sh", str(conf)], env=clean_env(), stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=30)
    values = done.stdout.decode("utf-8", "replace").split("\0")
    if done.returncode or len(values) != 6 or not values[0] or not values[1]:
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


class State:
    """One private JSON file, replaced as a whole. The lock is held for the whole step."""

    def __init__(self, name, create=True):
        self.folder = Path.home() / ".local/state/autoloop" / name
        if create:
            self.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.file = self.folder / "state.json"
        self.data = dict(FRESH)
        self.lock = None

    def acquire(self):
        self.lock = os.open(self.folder / "lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self.release()
            return False
        return True

    def release(self):
        os.close(self.lock)

    def load(self):
        try:
            data = json.loads(self.file.read_text("utf-8"))
        except FileNotFoundError:
            return self
        except (OSError, ValueError):
            data = None
        if not isinstance(data, dict) or any(type(data.get(k)) is not type(v) for k, v in FRESH.items()):
            data = {**FRESH, "status": "stopped", "reason": "the state file was unreadable"}
        self.data = {k: data[k] for k in FRESH}
        self.data["runs"] = [t for t in self.data["runs"] if type(t) is int]
        return self

    def save(self, **changes):
        self.data.update(changes)
        fd, name = tempfile.mkstemp(dir=self.folder, prefix=".state-")
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(self.data, file)
            file.flush()
            os.fsync(file.fileno())
        os.replace(name, self.file)

    def recent(self, now):
        return [t for t in self.data["runs"] if now - WINDOW < t <= now]


def start(name, *options):
    """Run the launcher and relay its output (its own fixed text and checked task lines)."""
    command = [sys.executable, "-I", str(LAUNCHER), "--project", name, "--agent", "codex", *options]
    lines = []
    with subprocess.Popen(command, env=clean_env(), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, start_new_session=True) as proc:
        def forward(sig, _frame):
            proc.send_signal(sig)  # the launcher cleans up; the saved state still says "running"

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
    """The last reason of the loop and of the launcher, without its log paths."""
    found = {}
    for line in lines:
        loop = re.fullmatch(r"\[autoloop [0-9: -]+\] stopping: ([ -~]+)", line)
        own = re.fullmatch(r"autoloop: ([ -~]+)", line)
        if loop:
            found["loop"] = loop[1]
        elif own and own[1] != "finished" and not own[1].startswith("private log "):
            found["launcher"] = own[1]
    return "; ".join(found[k] for k in ("loop", "launcher") if k in found)[:300] or "no reason was given"


def usage_of(lines):
    for line in reversed(lines):
        match = re.fullmatch(r"autoloop: usage before the cycle: ([0-9a-z%, ]+)", line)
        if match:
            return match[1]
    return ""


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


def finish(state, code, lines, step):
    """Turn one launcher result into the next state. Only a clean result leads to another run."""
    now = int(time.time())
    if code == 0:
        # An import does not end a wait for usage.
        state.save(status="waiting" if step == "import" and now < state.data["until"] else "idle", reason="", step="", interrupted=0)
        return 0
    runs = state.data["runs"][:-1] if step == "cycle" else state.data["runs"]
    if step == "cycle" and code == LIMITED:
        until = reset_of(lines, now)
        state.save(status="waiting", reason="usage limit", until=until, runs=runs, step="", interrupted=0)
        say(f"waiting for usage until {when(until)}")
        return 0
    if code == BUSY or any(line.startswith("autoloop: backlog sync stopped: deployment busy") for line in lines):
        state.save(status="idle", reason="", runs=runs, step="", interrupted=0)
        say("something else is using this project; trying again later")
        return 0
    if code in (128 + signal.SIGINT, 128 + signal.SIGTERM, 128 + signal.SIGHUP):
        say("interrupted")  # stays "running", so the next step counts it
        return code
    state.save(status="stopped", reason=f"{step}: {why(lines)}", step="", interrupted=0)
    say(f"stopped until --resume: {state.data['reason']}")
    return 1


def step(name):
    if paused():
        say("paused for all projects")
        return 0
    config = settings(name)
    prod, bare, branch, remote = deployment(name)
    state = State(name)
    if not state.acquire():
        say("another step is running")
        return 0
    try:
        return advance(name, config, state.load(), prod, bare, branch, remote)
    finally:
        state.release()


def advance(name, config, state, prod, bare, branch, remote):
    data = state.data
    if data["status"] == "stopped":
        say("stopped; see --status")
        return 0

    recovering = False
    if data["status"] == "running":
        # The last step never finished (reboot, kill). A clean leftover branch is recovered by the
        # next plain launch, so that comes first. Twice in a row needs a human.
        if data["interrupted"] >= 1:
            state.save(status="stopped", reason=f"{data['step']}: interrupted twice in a row", step="", interrupted=0)
            say(f"stopped until --resume: {data['reason']}")
            return 1
        recovering = data["step"] == "cycle"
        state.save(status="idle", interrupted=1)
        say("the last step was interrupted")

    candidate = "refs/heads/" + config["branch"]
    target = "refs/heads/" + branch
    try:
        refs = dict(reversed(line.split("\t")) for line in
                    git("--git-dir=" + bare, "ls-remote", "--refs", remote, target, candidate).splitlines())
        deployed = git("-C", prod, "rev-parse", "HEAD").strip()
        waiting = pending(prod)
    except (subprocess.SubprocessError, ValueError):
        say("cannot read the remote or the deployed commit; trying again later")
        return 0
    if target not in refs:
        say("the remote has no deployment branch; trying again later")
        return 0

    tip = refs.get(candidate, "")
    if tip and tip != data["imported"] and not (recovering and waiting):
        say("new commits on the backlog branch")
        state.save(status="running", step="import")
        code, lines = start(name, "--import-backlog", config["branch"])
        result = finish(state, code, lines, "import")
        if code:
            return result
        state.save(imported=tip)
        waiting = pending(prod)
        refs[target] = deployed = ""  # the import has just synced both

    if not waiting:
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

    say(f"starting one of {waiting} items")
    state.save(status="running", step="cycle", runs=[*runs, now], reason="", until=0)
    sync = ["--sync-backlog"] if refs[target] != deployed and not recovering else []
    code, lines = start(name, "--cycles", "1", "--max-usage", str(config["max_usage"]), *sync)
    usage = usage_of(lines)
    if usage:
        state.data.update(usage=usage, usage_at=now)
    return finish(state, code, lines, "cycle")


def when(stamp):
    return f"{datetime.fromtimestamp(stamp, timezone.utc).astimezone():%Y-%m-%d %H:%M %Z}"


def status(name):
    config = settings(name)
    state = State(name, create=False).load()
    data, now = state.data, int(time.time())
    print(f"Project: {name} (branch {config['branch']})")
    print(f"State: {'paused for all projects, ' if paused() else ''}{data['status']}")
    if data["reason"]:
        print(f"Reason: {data['reason']}")
    if data["status"] == "waiting":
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
    state = State(name)
    if not state.acquire():
        raise Failure("a step is running")
    try:
        state.load()
        if state.data["status"] != "stopped":
            say(f"not stopped (state: {state.data['status']})")
            return 0
        say(f"clearing: {state.data['reason']}")
        state.save(status="idle", reason="", until=0, step="", interrupted=0)
        return 0
    finally:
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
