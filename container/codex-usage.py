"""Read the ChatGPT usage state of the logged-in Codex CLI. No prompt, no model call.

codex-usage.py <ceiling or ""> <codex app-server command...> prints one line:
  allowed | limited [reset as Unix seconds] | unknown
and, if known, a second line with the windows as minutes:percent, e.g. "300:20 10080:3".
A ceiling in percent (run.sh --max-usage, AUTOLOOP_MAX_USAGE) also reports "limited" when a window has reached it.
Only these words and numbers leave this script. Account data and CLI errors do not.
"""

import json
import subprocess
import sys
import time

WEEKS = 5 * 7 * 86400  # no known window is longer; anything else is not a reset time


def windows(result):
    """[(minutes or None, used percent or None, reset or None)] of the Codex bucket, and the bucket."""
    if not isinstance(result, dict):
        return [], {}
    buckets = result.get("rateLimitsByLimitId")
    bucket = buckets.get("codex") if isinstance(buckets, dict) else None
    if not isinstance(bucket, dict):
        bucket = result.get("rateLimits")
    if not isinstance(bucket, dict):
        return [], {}
    found = []
    for name in ("primary", "secondary"):
        window = bucket.get(name)
        if isinstance(window, dict):
            values = (window.get("windowDurationMins"), window.get("usedPercent"), window.get("resetsAt"))
            found.append(tuple(v if type(v) is int and v >= 0 else None for v in values))
    return found, bucket


def classify(result, now, maximum=None):
    if not isinstance(result, dict):
        return "unknown"
    found, bucket = windows(result)
    # The server decides whether included usage is available. Percentages and reset times
    # must not be used to conclude that it is. An explicit limit state does mean "no".
    allowed = result.get("ordinaryUsageAllowed")
    if allowed is True:
        if maximum is None:
            return "allowed"
        # The caller wants to leave room. That needs a known percentage for every window.
        if not found or any(used is None for _, used, _ in found):
            return "unknown"
        if all(used < maximum for _, used, _ in found):
            return "allowed"
    else:
        maximum = 100
    if allowed is not True and allowed is not False and not isinstance(bucket.get("rateLimitReachedType"), str):
        return "unknown"
    resets = [reset for _, used, reset in found
              if used is not None and used >= maximum and reset is not None and now < reset < now + WEEKS]
    # Every exhausted window has to reset, so the latest one counts.
    return f"limited {max(resets)}" if resets else "limited"


def read(command):
    # The caller (codex-supervise.py) bounds the time and reaps whatever is left.
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, text=True) as server:
        def send(message):
            server.stdin.write(json.dumps(message) + "\n")
            server.stdin.flush()

        def answer(number):
            for line in server.stdout:
                message = json.loads(line)
                if isinstance(message, dict) and message.get("id") == number and "method" not in message:
                    return message.get("result")
            return None

        try:
            send({"id": 1, "method": "initialize", "params": {"clientInfo": {
                "name": "ai_autodeploy_loop", "title": "ai-autodeploy-loop", "version": "1"}}})
            if answer(1) is None:
                return None
            send({"method": "initialized"})
            send({"id": 2, "method": "account/rateLimits/read"})
            return answer(2)
        finally:
            server.kill()


if __name__ == "__main__":
    try:
        ceiling = int(sys.argv[1]) if sys.argv[1] else None
        answer = read(sys.argv[2:])
        print(classify(answer, time.time(), ceiling))
        known = [f"{m}:{u}" for m, u, _ in windows(answer)[0] if m is not None and u is not None and u <= 999]
        if known:
            print(*known)
    except (IndexError, OSError, ValueError):
        print("unknown")
