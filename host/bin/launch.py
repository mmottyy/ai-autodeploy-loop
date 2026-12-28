"""One disposable local Docker container per guarded autoloop run."""
import argparse
from collections import namedtuple
from datetime import datetime, timezone
import errno
import fcntl
import json
import os
from pathlib import Path
import re
import signal
import stat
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


DOCKER = ("docker", "--host", "unix:///var/run/docker.sock")
IMAGE = r"sha256:[a-f0-9]{64}"
SAFE_PATH = r"/[a-zA-Z0-9_./-]+"
SETTINGS = ("workspace", "state", "image")
CONFIG_LIMIT = 65536
PROJECTS = "~/.config/autoloop/projects"

# project is None when the settings come from the environment.
Target = namedtuple("Target", "project work state image")


class Failure(Exception):
    def __init__(self, message, code=1):
        super().__init__(message)
        self.code = code


def cancel(sig, _frame):
    raise Failure("interrupted", 128 + sig)


def valid_name(name):
    # The same rule as autodeploy.sh <name>. Dots and slashes never reach a path.
    return bool(re.fullmatch(r"[a-z0-9][a-z0-9-]*", name)) and len(name) <= 64


def arguments():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--agent", choices=LOGIN)
    parser.add_argument("--project", metavar="NAME", help=f"use {PROJECTS}/NAME.json")
    parser.add_argument("--check", action="store_true", help="check only; start no container")
    parser.add_argument("--list-projects", action="store_true", help="list projects and exit")
    parser.add_argument("--timeout", type=int, default=3600, help="overall seconds")
    parser.add_argument("--cycles", type=int)
    parser.add_argument("--import-backlog", metavar="backlog/NAME",
                        help="import pending tasks, sync and exit without starting an agent")
    parser.add_argument("--sync-backlog", action="store_true",
                        help="fast-forward merged BACKLOG.md changes and deploy before launch")
    args = parser.parse_args()
    if args.import_backlog is not None:
        if args.sync_backlog or args.cycles is not None or not re.fullmatch(
                r"backlog/[A-Za-z0-9_./-]+", args.import_backlog):
            parser.error("expected --import-backlog backlog/NAME without --cycles or --sync-backlog")
        args.sync_backlog = True
    if args.cycles is None:
        args.cycles = 1
    if args.sync_backlog and (not args.project or args.check or args.list_projects):
        parser.error("--sync-backlog requires a project launch")
    if args.list_projects:
        if args.agent or args.project is not None or args.check:
            parser.error("--list-projects takes no agent, project or check")
    elif not args.agent:
        parser.error("the following arguments are required: --agent")
    if args.project is not None and not valid_name(args.project):
        parser.error("project names use a-z, 0-9 and hyphen, and start with a letter or digit")
    if not 1 <= args.timeout <= 86400 or not 1 <= args.cycles <= 1000:
        parser.error("expected timeout 1..86400 and cycles 1..1000")
    return args


def directory(value, key):
    path = Path(value)
    if not path.is_absolute() or path.is_symlink() or not path.is_dir():
        raise Failure(f"set {key} to an absolute dedicated directory")
    path = path.resolve(strict=True)
    info = path.stat()
    if (info.st_uid != os.getuid() or info.st_mode & 0o022 or
            path in (Path.home().resolve(), Path("/")) or
            not re.fullmatch(SAFE_PATH, str(path))):
        raise Failure(f"unsafe {key} path or permissions")
    return path


def validate_workspace(work):
    for name in (".git", ".autoloop"):
        if (work / name).is_symlink() or not (work / name).is_dir():
            raise Failure("expected standalone guarded checkout")
    for name in ("autoloop.sh", "codex-cycle.sh", "config"):
        path = work / ".autoloop" / name
        if path.is_symlink() or not path.is_file():
            raise Failure("missing or linked control file")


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
    validate_workspace(work)


def open_directory(names):
    """Open a directory below the real home one component at a time, following no links.

    names holds (component, forbidden mode bits). Later reads go through the returned
    descriptor, so swapping a path after these checks changes nothing.
    """
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(Path.home().resolve(strict=True), flags)
    try:
        for name, forbidden in ((None, 0o022), *names):
            if name:
                parent, fd = fd, os.open(name, flags, dir_fd=fd)
                os.close(parent)
            info = os.fstat(fd)
            if info.st_uid != os.getuid() or info.st_mode & forbidden:
                raise Failure(f"unsafe owner or permissions on {name or 'the home directory'}")
        return fd
    except BaseException:
        os.close(fd)
        raise


def read_private(folder, name, forbidden):
    """Read a small regular file we own. Checks and read use one descriptor."""
    # O_NONBLOCK: a FIFO must not hang the launcher before fstat rejects it.
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
    info = os.fstat(fd)
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid()
            or info.st_mode & forbidden):
        os.close(fd)
        raise Failure("not a private regular file we own")
    with os.fdopen(fd, "rb") as file:
        data = file.read(CONFIG_LIMIT + 1)
    if len(data) > CONFIG_LIMIT:
        raise Failure("file is too large")
    return data.decode("utf-8")


def unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise Failure("duplicate key")
    return result


def no_constant(_name):
    raise Failure("invalid JSON")


def parse_project(text):
    """JSON is data only: nothing is expanded, and only known keys are accepted."""
    try:
        data = json.loads(text, object_pairs_hook=unique, parse_constant=no_constant)
    except (ValueError, RecursionError):
        raise Failure("invalid JSON") from None
    if not isinstance(data, dict) or not data:
        raise Failure("expected an object with codex and/or claude")
    if not set(data) <= set(LOGIN):
        raise Failure("unknown setting (only codex and claude are allowed)")
    for agent, settings in data.items():
        # Do not echo keys or values: someone may have put a secret here by mistake.
        if not isinstance(settings, dict) or set(settings) != set(SETTINGS):
            raise Failure(f"{agent} needs exactly workspace, state and image")
        for key, value in settings.items():
            if not isinstance(value, str):
                raise Failure(f"{agent}.{key} must be a string")
            if key == "image":
                if not re.fullmatch(IMAGE, value):
                    raise Failure(f"{agent}.image must be a full sha256 image ID")
            elif (not re.fullmatch(SAFE_PATH, value) or value.startswith("//")
                  or os.path.normpath(value) != value):
                raise Failure(f"{agent}.{key} must be a plain absolute path")
    return data


def open_projects():
    try:
        return open_directory(((".config", 0o022), ("autoloop", 0o077), ("projects", 0o077)))
    except OSError as error:
        if error.errno == errno.ENOENT:
            raise Failure(f"create {PROJECTS} (0700) with one NAME.json per project") from None
        raise Failure(f"cannot open {PROJECTS}; it must be a directory without links") from None


def read_project(folder, name):
    try:
        return parse_project(read_private(folder, name + ".json", 0o077))
    except FileNotFoundError:
        raise Failure(f"project {name} is not configured") from None
    except Failure as error:
        raise Failure(f"project {name}: {error}") from None
    except (OSError, UnicodeError):
        raise Failure(f"project {name}: cannot read the file (links are refused)") from None


def project_names(folder):
    names = sorted(name[:-5] for name in os.listdir(folder) if name.endswith(".json"))
    if not all(valid_name(name) for name in names):
        raise Failure(f"rename or remove files with invalid project names in {PROJECTS}")
    return names


def overlap(one, two):
    one, two = Path(os.path.realpath(one)), Path(os.path.realpath(two))
    if one.is_relative_to(two) or two.is_relative_to(one):
        return True
    try:
        return os.path.samefile(one, two)
    except OSError:
        return False


def check_separation(project, agent, projects):
    """Refuse a directory that any other registered project or agent also uses."""
    mine = projects[project][agent]
    for name, agents in projects.items():
        for other, settings in agents.items():
            if (name, other) == (project, agent):
                continue
            for a in ("workspace", "state"):
                for b in ("workspace", "state"):
                    # Agents of one project may take turns on one workspace (the lock serializes them).
                    if (name == project and a == b == "workspace" and
                            os.path.realpath(mine[a]) == os.path.realpath(settings[b])):
                        continue
                    if overlap(mine[a], settings[b]):
                        raise Failure(f"{agent}.{a} overlaps {name}: {other}.{b}")


def select_project(project, agent):
    """Settings of one project. Every other project is read too, to detect mix-ups."""
    folder = open_projects()
    try:
        selected = read_project(folder, project)
        if agent not in selected:
            raise Failure(f"project {project} has no {agent} settings")
        projects = {name: read_project(folder, name) for name in project_names(folder)}
        projects[project] = selected
    finally:
        os.close(folder)
    check_separation(project, agent, projects)
    home = Path.home().resolve(strict=True)
    settings = selected[agent]
    for private in (".config/autoloop", ".config/autodeploy", ".local/state/autodeploy"):
        if overlap(settings["workspace"], home / private) or overlap(settings["state"], home / private):
            raise Failure("host configuration must stay outside both mounts")
    return settings


def static_repo(text):
    """REPO of an autodeploy config, or None unless it is one plain assignment.

    That file is shell. It is never sourced here: only a literal path, optionally
    starting with $HOME, is understood.
    """
    lines = [line.strip() for line in text.splitlines() if not line.strip().startswith("#")]
    lines = [line for line in lines if re.search(r"\bREPO\b", line)]
    path = r"(?:\$HOME|\$\{HOME\})?" + SAFE_PATH
    match = len(lines) == 1 and re.fullmatch(rf"REPO=(?:({path})|\"({path})\")(?:\s+#.*)?", lines[0])
    if not match:
        return None
    value = match[1] or match[2]
    return re.sub(r"^(?:\$HOME|\$\{HOME\})", lambda _: str(Path.home()), value)


def check_deployment(project, agent, work):
    """Compare with the host deploy configs, so that no second copy of REPO is needed.

    Service name: the service of this project watches the workspace. False: could not tell
    (no config, or one that is not a plain assignment). A known mismatch is a Failure:
    nobody would handle the requests, and the loop would only notice after the work.
    """
    expected = (project, f"{project}-{agent}")
    repos = {}  # service -> REPO, or None if it could not be read as plain text
    try:
        folder = open_directory(((".config", 0o022), ("autodeploy", 0o022)))
    except (OSError, Failure):
        return False
    try:
        for file in sorted(os.listdir(folder)):
            if not file.endswith(".conf") or not valid_name(file[:-5]):
                continue
            try:
                repos[file[:-5]] = static_repo(read_private(folder, file, 0o022))
            except (OSError, UnicodeError, Failure):
                repos[file[:-5]] = None
    finally:
        os.close(folder)
    watching = [name for name, repo in repos.items() if repo and os.path.realpath(repo) == str(work)]
    if len(watching) > 1:
        raise Failure("several deploy services use this workspace: " + ", ".join(watching))
    if watching:
        if watching[0] not in expected:
            raise Failure(f"this workspace belongs to deploy service {watching[0]}, not to {project}")
        return watching[0]
    known = [name for name in expected if name in repos]
    if known and all(repos[name] for name in known):
        raise Failure("no deploy service would handle requests from this workspace "
                      f"(another REPO is set in: {', '.join(known)})")
    return False


def list_projects():
    folder = open_projects()
    try:
        rows = []
        broken = False
        for name in project_names(folder):
            try:
                agents = ",".join(agent for agent in LOGIN if agent in read_project(folder, name))
            except Failure as error:
                print(f"autoloop: {error}", file=sys.stderr)
                agents, broken = "INVALID", True
            rows.append((name, agents))
    finally:
        os.close(folder)
    width = max([len(name) for name, _ in rows] + [len("PROJECT")]) + 4
    for name, agents in (("PROJECT", "AGENTS"), *rows):
        print(f"{name:<{width}}{agents}")
    return 1 if broken else 0


def settings_for(args):
    """Raw settings and the names used in messages. The two sources are never mixed."""
    if args.project is not None:
        settings = select_project(args.project, args.agent)
        return settings, {key: f"{args.agent}.{key}" for key in SETTINGS}
    prefix = "AUTOLOOP_" + args.agent.upper()
    names = {"workspace": "APP_WORKSPACE", "state": prefix + "_STATE", "image": prefix + "_IMAGE"}
    return {key: os.environ.get(name, "") for key, name in names.items()}, names


def find_target(args):
    settings, names = settings_for(args)
    work = directory(settings["workspace"], names["workspace"])
    state = directory(settings["state"], names["state"])
    if not re.fullmatch(IMAGE, settings["image"]):
        raise Failure(f"set {names['image']} to a reviewed local image ID")
    validate(work, state)
    return Target(args.project, work, state, settings["image"])


def lock(path, locks, mode):
    fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW)
    locks.append(fd)
    try:
        fcntl.flock(fd, mode | fcntl.LOCK_NB)
    except BlockingIOError:
        raise Failure("workspace or agent profile in use") from None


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


def usage_limit(log):
    """The loop's own message for exit 75, with the reset in the host's time zone."""
    start = max(0, log.seek(0, os.SEEK_END) - 8192)
    log.seek(start)
    tail = log.read(8192)
    if start:  # the first line may be cut
        tail = tail.partition(b"\n")[2]
    times = re.findall(rb"^\[autoloop [0-9: -]+\] stopping: the agent usage limit is reached "
                       rb"\(resets at ([0-9TZ:-]{20})\)$", tail, re.MULTILINE)
    message = "usage limit reached; nothing is broken, start again after the reset"
    try:
        reset = datetime.strptime(times[-1].decode(), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        return f"{message} at {reset.astimezone():%Y-%m-%d %H:%M %Z}"
    except (IndexError, ValueError, OverflowError):
        return message


def check(args):
    """Static checks only: no container, no project code, no write to either mount."""
    print(f"Project: {args.project or '(environment)'}\nAgent: {args.agent}\n")
    failed = []
    values = {}

    def step(title, test, *needs):
        if any(need not in values for need in needs):
            print(f"{title}: NOT CHECKED (an earlier check failed)")
            return
        try:
            result = test()
        except Failure as error:
            failed.append(title)
            print(f"{title}: FAIL ({error})")
        except subprocess.TimeoutExpired:
            failed.append(title)
            print(f"{title}: FAIL (Docker did not answer in time)")
        except (OSError, ValueError, KeyError, TypeError):
            failed.append(title)
            print(f"{title}: FAIL (unexpected data or file access)")
        else:
            values[title] = result
            print(f"{title}: {result if isinstance(result, str) else 'PASS'}")

    def query(*cmd):
        done = subprocess.run([*DOCKER, *cmd], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, timeout=min(args.timeout, 30),
                              start_new_session=True)
        if done.returncode:
            raise Failure(f"docker {cmd[0]} failed")
        return json.loads(done.stdout)

    def config():
        settings, names = settings_for(args)
        if not re.fullmatch(IMAGE, settings["image"]):
            raise Failure(f"set {names['image']} to a reviewed local image ID")
        return settings, names

    def path(key):
        settings, names = values["Config"]
        return directory(settings[key], names[key])

    def workspace():
        work = path("workspace")
        validate_workspace(work)
        lock(work, locks, fcntl.LOCK_SH)
        return work

    def state():
        home = path("state")
        validate(values["Workspace"], home)
        lock(home, locks, fcntl.LOCK_SH)
        return home

    def deployment():
        if args.project is None or not check_deployment(args.project, args.agent, values["Workspace"]):
            return "NOT CHECKED (no deploy config could be matched to this workspace)"
        return True

    def image():
        wanted = values["Config"][0]["image"]
        found, = query("image", "inspect", wanted)
        if found["Id"] != wanted or found["Os"] != "linux":
            raise Failure("not the configured Linux image")
        if (found.get("Config") or {}).get("Volumes"):
            raise Failure("the image declares extra volumes")
        return True

    def selinux():
        return True if selinux_flags(values["Docker"], locks) else "NOT APPLICABLE"

    # Shared locks: they only detect a running loop, and are released on return.
    locks = []
    try:
        step("Config", config)
        step("Workspace", workspace, "Config")
        step("State", state, "Workspace")
        step("Deployment", deployment, "Workspace")
        step("Docker", lambda: query("info", "--format", "{{json .SecurityOptions}}"))
        step("Image", image, "Config", "Docker")
        step("SELinux", selinux, "Workspace", "State", "Docker")
    finally:
        for fd in locks:
            os.close(fd)
    print("Isolation: NOT CHECKED (verified in the container at launch)")
    print("Loop config: NOT CHECKED (verified in the container at launch)")
    print("Authentication: NOT CHECKED")
    print("\nResult: " + ("NOT READY" if failed else "READY FOR LAUNCH"))
    return 1 if failed else 0


# Only render our own literals. The private log may contain arbitrary tool output.
SYNC_REASONS = (
    "ambiguous import remote",
    "invalid backlog changes",
    "changes outside Next are not allowed",
    "only unchecked task additions are allowed",
    "unsupported characters in backlog task",
    "invalid task text or spacing",
    "duplicate task in candidate",
    "existing backlog lines changed or removed",
    "could not lock workspace; check the private log",
    "missing newline before backlog insertion",
    "expected one Next section",
    "cannot verify backlog history",
    "backlog import limit exceeded",
    "workspace lock lost",
    "upstream changed during import",
    "cannot fetch backlog candidate",
    "backlog push failed",
    "invalid deployment directory",
    "invalid workspace lock",
    "workspace locked",
    "root refused",
    "wrong workspace branch",
    "cannot inspect workspace",
    "workspace has remotes",
    "uncommitted workspace changes",
    "unreleased workspace commits and upstream advanced; reconcile before retrying",
    "workspace history diverged",
    "cannot unpack backlog",
    "cannot fast-forward workspace",
    "workspace HEAD mismatch",
    "deployment busy",
    "workspace mismatch",
    "dirty production checkout",
    "unexpected request link",
    "pending request",
    "invalid sync marker",
    "expected only BACKLOG.md",
    "expected a regular backlog file",
    "production HEAD mismatch",
    "deployment recovered; rerun sync for newer upstream",
    "deploy failed; check the private sync log",
    "the production commit is not an ancestor of the SHA",
    "new external URLs require review",
    "could not fetch the branch from the remote",
    "gitleaks found a secret (or could not run). Nothing was pushed",
    "files outside the allowlist changed. Review, then deploy with --reviewed",
    "merge commits since the last deploy. Review, then deploy with --reviewed",
)


def sync_failure(log, service):
    log.seek(max(0, log.tell() - 8192))
    lines = set(log.read(8192).splitlines())
    for reason in SYNC_REASONS:
        message = "backlog sync stopped: " + reason
        if message.encode() in lines or f"autodeploy[{service}]: {message}".encode() in lines:
            return message
    return "backlog sync failed; inspect the private log before retrying"


def stop_sync(proc):
    # Match the service TimeoutStopSec. Keep launcher locks during rollback.
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, signal.SIG_IGN)
    if proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
        try:
            print("autoloop: waiting up to 5 minutes for sync rollback", file=sys.stderr, flush=True)
        except OSError:
            pass  # A disconnected terminal must not interrupt rollback.
        proc.wait(timeout=300)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()
    except ProcessLookupError:
        proc.wait()


def launch(args):
    target = find_target(args)
    work, state, image = target.work, target.state, target.image
    if target.project is not None:
        print(f"autoloop: project {target.project}", flush=True)
        service = check_deployment(target.project, args.agent, work)
        if not service:
            if args.sync_backlog:
                raise Failure("backlog sync requires a matching deployment")
            print("autoloop: note: no deploy config could be matched to this workspace", flush=True)
    deadline = time.monotonic() + args.timeout

    def docker(*cmd, capture=False, cleanup=False, log=None):
        limit = cleanup if cleanup else deadline - time.monotonic()
        if limit <= 0:
            raise Failure("timeout", 124)
        # Do not forward raw output, including CLI errors and inspect metadata.
        with subprocess.Popen([*DOCKER, *cmd],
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
            lock(path, locks, fcntl.LOCK_EX)
        who = f"{os.getuid()}:{os.getgid()}"
        home = "/home/codex" if args.agent == "codex" else "/home/agent"
        mounts = {"/workspace": str(work), home: str(state)}
        security = json.loads(docker("info", "--format", "{{json .SecurityOptions}}", capture=True))
        flags = selinux_flags(security, locks)
        if args.sync_backlog:
            importing = args.import_backlog is not None
            print("autoloop: importing backlog" if importing else
                  "autoloop: syncing backlog before launch", flush=True)
            helper = Path(__file__).with_name("autodeploy.sh")
            level = flags[-1] if flags else "none"
            # The trusted deploy helper owns its service lock and host configuration.
            # Never forward raw remote, deploy or workspace output to the terminal.
            env = {k: v for k, v in os.environ.items()
                   if not k.startswith(("GIT_", "DOCKER_", "AUTOLOOP_")) and k != "APP_WORKSPACE"}
            with private_log(work, state) as log:
                action = "--import-backlog" if importing else "--sync-backlog"
                command = ["sh", helper, service, action, work, image, level]
                if importing:
                    command.append(args.import_backlog)
                with subprocess.Popen(command, env=env,
                                      stdin=subprocess.PIPE if importing else subprocess.DEVNULL,
                                      stdout=None if importing else log, stderr=log,
                                      start_new_session=True) as proc:
                    try:
                        code = proc.wait(timeout=max(0, deadline - time.monotonic()))
                    except BaseException:
                        stop_sync(proc)
                        raise
                if code:
                    raise Failure(sync_failure(log, service))
            print("autoloop: backlog synced", flush=True)
            if importing:
                return
        run_id = uuid.uuid4().hex
        flags += ["--label", f"autoloop.run={run_id}", "--label", f"autoloop.agent={args.agent}"]
        if target.project is not None:
            flags += ["--label", f"autoloop.project={target.project}"]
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
            except Failure as error:
                if error.code == 75:
                    raise Failure(usage_limit(log), 75) from None
                raise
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
        if args.list_projects:
            sys.exit(list_projects())
        if args.check:
            sys.exit(check(args))
        launch(args)
    except Failure as error:
        print(f"autoloop: {error} (exit {error.code})", file=sys.stderr)
        sys.exit(error.code)
    except subprocess.TimeoutExpired:
        print("autoloop: operation timed out", file=sys.stderr)
        sys.exit(124)
    except (OSError, ValueError, KeyError, TypeError):
        sys.exit("autoloop: check Docker, paths and inspect data")
    print("autoloop: finished")
