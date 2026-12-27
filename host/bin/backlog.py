"""Construct one backlog commit in the trusted bare repository. Never check out a candidate."""
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unicodedata


class Rejected(Exception):
    pass


def require(ok, reason="invalid backlog changes"):
    if not ok:
        raise Rejected(reason)


def section(lines):
    starts = []
    end = len(lines)
    for i, line in enumerate(lines):
        heading = re.match(r"^#+[ \t]+(.*)", line)
        if heading:
            if starts and end == len(lines):
                end = i
            if re.sub(r"[ \t]+#+[ \t]*$", "", heading[1]).rstrip(" \t") == "Next":
                starts.append(i + 1)
    require(len(starts) == 1, "expected one Next section")
    return starts[0], end


def lines_of(data):
    # Split on LF only. Preserve every byte of existing lines, including CR and EOF.
    *complete, tail = data.decode("utf-8").split("\n")
    return [line + "\n" for line in complete] + ([tail] if tail else [])


def additions(before, after):
    start, end = section(before)
    section(after)
    # Check the original subsequence first: an edited task can otherwise
    # look like an insertion until the next blank line or heading.
    remaining = iter(after)
    require(all(line in remaining for line in before), "existing backlog lines changed or removed")
    index = 0
    extra = []
    keys = set()
    for line in after:
        if index < len(before) and line == before[index]:
            index += 1
            continue
        require(start <= index <= end, "changes outside Next are not allowed")
        require(line.startswith("- [ ] "), "only unchecked task additions are allowed")
        text = line.removesuffix("\n")
        require(len(text) <= 500 and len(extra) < 20, "backlog import limit exceeded")
        require(all(unicodedata.category(c) not in ("Cc", "Cf", "Zl", "Zp") for c in text),
                "unsupported characters in backlog task")
        key = text[6:].strip()
        require(key and not text[6].isspace(), "invalid task text or spacing")
        require(key not in keys, "duplicate task in candidate")
        keys.add(key)
        extra.append(text)
    return extra


def append_tasks(lines, tasks):
    start, pos = section(lines)
    while pos > start and not lines[pos - 1].strip():
        pos -= 1
    require(lines[pos - 1].endswith("\n"), "missing newline before backlog insertion")
    return lines[:pos] + [line + "\n" for line in tasks] + lines[pos:]


def prepare(bare, main, tip, report):
    with tempfile.TemporaryDirectory() as tmp:
        env = dict(os.environ, GIT_INDEX_FILE=str(Path(tmp) / "index"), GIT_NO_REPLACE_OBJECTS="1")
        for role in ("AUTHOR", "COMMITTER"):
            env[f"GIT_{role}_NAME"] = "Backlog Import"
            env[f"GIT_{role}_EMAIL"] = "backlog@example.invalid"

        def git(*args, data=b""):
            return subprocess.run(["git", "--git-dir=" + bare, *args], input=data,
                                  stdout=subprocess.PIPE, env=env, check=True).stdout

        def blob(commit):
            entry = git("ls-tree", commit, "--", "BACKLOG.md")
            require(entry.startswith(b"100644 blob "), "expected a regular backlog file")
            return lines_of(git("cat-file", "blob", commit + ":BACKLOG.md"))

        def delta(left, right):
            files = git("diff", "--no-renames", "--name-only", "-z", left, right, "--")
            require(files in (b"", b"BACKLOG.md\0"), "expected only BACKLOG.md")
            return additions(blob(left), blob(right))

        require(git("rev-parse", "--is-shallow-repository").strip() == b"false")
        bases = git("merge-base", "--all", main, tip).splitlines()
        require(len(bases) == 1)
        tasks = delta(bases[0].decode(), tip)
        current = blob(main)
        section(current)
        # Only trees reachable from main count, including deleted and completed tasks.
        known = set()
        history = git("rev-list", "--full-history", main, "--", "BACKLOG.md").splitlines()
        seen = set()
        for commit in [main.encode(), *history]:
            entry = git("ls-tree", commit.decode(), "--", "BACKLOG.md")
            if not entry or entry in seen:
                continue
            seen.add(entry)
            # Old executable files are data for deduplication only. The
            # merge base, candidate and current tree still require 100644.
            require(entry.startswith((b"100644 blob ", b"100755 blob ")),
                    "cannot verify backlog history")
            for line in lines_of(git("cat-file", "blob", entry.split()[2].decode())):
                task = re.match(r"^[ \t]*[-+*][ \t]+\[[ xX]\][ \t]+(.+)", line)
                if task:
                    known.add(task[1].strip())
        fresh = [line for line in tasks if line[6:].strip() not in known]
        result = main
        if fresh:
            content = "".join(append_tasks(current, fresh)).encode()
            git("read-tree", main)
            oid = git("hash-object", "-w", "--stdin", data=content).strip().decode()
            git("update-index", "--add", "--cacheinfo", "100644", oid, "BACKLOG.md")
            tree = git("write-tree").strip().decode()
            result = git("commit-tree", tree, "-p", main, "-m", "Import new backlog tasks").strip().decode()
            require(delta(main, result) == fresh)
        counts = f"candidate={len(tasks)} excluded={len(tasks)-len(fresh)} new={len(fresh)}"
        Path(report).write_text("\n".join([counts, *fresh]) + "\n", encoding="utf-8")
        return result


if __name__ == "__main__":
    try:
        print(prepare(*sys.argv[1:]))
    except Rejected as error:
        sys.exit(f"backlog sync stopped: {error}")
    except (UnicodeError, subprocess.CalledProcessError, OSError):
        sys.exit("backlog sync stopped: cannot verify backlog history")
