"""Read the ChatGPT usage state of the logged-in Codex CLI. No prompt, no model call.

codex-usage.py <codex app-server command...> prints one line:
  allowed | limited [reset as Unix seconds] | unknown
Only these words and one number leave this script. Account data and CLI errors do not.
"""

import json
import subprocess
import sys
import time

WEEKS = 5 * 7 * 86400  # no known window is longer; anything else is not a reset time


def classify(result, now):
    if not isinstance(result, dict):
        return "unknown"
    buckets = result.get("rateLimitsByLimitId")
    bucket = buckets.get("codex") if isinstance(buckets, dict) else None
    if not isinstance(bucket, dict):
        bucket = result.get("rateLimits")
    if not isinstance(bucket, dict):
        bucket = {}
    # The server decides whether included usage is available. Percentages and reset times
    # must not be used to conclude that it is. An explicit limit state does mean "no".
    allowed = result.get("ordinaryUsageAllowed")
    if allowed is True:
        return "allowed"
    if allowed is not False and not isinstance(bucket.get("rateLimitReachedType"), str):
        return "unknown"
    resets = []
    for name in ("primary", "secondary"):
        window = bucket.get(name)
        if not isinstance(window, dict):
            continue
        used, reset = window.get("usedPercent"), window.get("resetsAt")
        if type(used) is int and used >= 100 and type(reset) is int and now < reset < now + WEEKS:
            resets.append(reset)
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
        print(classify(read(sys.argv[1:]), time.time()))
    except (IndexError, OSError, ValueError):
        print("unknown")
