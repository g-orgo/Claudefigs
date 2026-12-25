#!/usr/bin/env python3
"""Pauses Context7 for every session once its limit is hit, and warns the user.

PostToolUseFailure / PostToolUse: records the limit in the state file.
PreToolUse: denies Context7 calls until the pause expires, then reports it is back.
Never crashes: on any problem the call goes through normally.
"""
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone

STATE_FILE = os.environ.get("CONTEXT7_LIMIT_STATE", os.path.expanduser("~/.claude/state/context7-limit.json"))
LIMIT = re.compile(r"quota|rate.?limit|too many requests|\b429\b", re.I)
MONTHLY = re.compile(r"month", re.I)
# A successful answer can be documentation about quotas, so only short texts count as errors there.
MAX_ERROR_LENGTH = 600
SHORT_PAUSE = timedelta(minutes=10)


def emit(event, message=None, **specific):
    out = {}
    if message:
        out["systemMessage"] = message
    if specific:
        out["hookSpecificOutput"] = {"hookEventName": event, **specific}
    print(json.dumps(out))


def notify(message):
    try:
        subprocess.run(["notify-send", "-a", "Claude Code", "Context7", message], timeout=2, capture_output=True)
    except Exception:
        pass


def read_until():
    try:
        with open(STATE_FILE, encoding="utf-8") as fh:
            return datetime.fromisoformat(json.load(fh)["blocked_until"])
    except Exception:
        return None


def local(moment):
    return moment.astimezone().strftime("%d/%m %H:%M")


def before_call(event, now):
    until = read_until()
    if until is None:
        return
    if now < until:
        emit(event, permissionDecision="deny", permissionDecisionReason=(
            f"Context7 is over its limit until {local(until)} (local time). Do not retry before that. Continue the "
            "work without it, using the installed code or official docs, and tell the user what was not checked."))
        return
    os.remove(STATE_FILE)
    emit(event, "Context7: a pausa por limite acabou, voltando a usar.")


def after_call(event, data, now):
    text = data.get("error") if event == "PostToolUseFailure" else data.get("tool_response")
    if not isinstance(text, str):
        text = json.dumps(text or "")
    if not LIMIT.search(text) or (event == "PostToolUse" and len(text) > MAX_ERROR_LENGTH):
        return
    if MONTHLY.search(text):
        # The free plan grants bonus calls every day (UTC) until the monthly reset.
        until = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        kind = "limite mensal atingido"
    else:
        until = now + SHORT_PAUSE
        kind = "limite de chamadas atingido"
    previous = read_until()
    if previous and previous >= until:
        return
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    with open(STATE_FILE, "w", encoding="utf-8") as fh:
        json.dump({"last_error_at": now.isoformat(), "blocked_until": until.isoformat(), "reason": text[:300]}, fh)
    message = f"Context7: {kind}. Ignorado em todas as sessões até {local(until)}, depois volta sozinho."
    notify(message)
    emit(event, message, additionalContext=(
        f"Context7 hit its limit and is paused until {local(until)} (local time). Continue without it and tell the "
        "user what was not checked."))


def main():
    try:
        data = json.loads(sys.stdin.read() or "{}")
        event = data.get("hook_event_name")
        now = datetime.now(timezone.utc)
        if event == "PreToolUse":
            before_call(event, now)
        elif event in ("PostToolUse", "PostToolUseFailure"):
            after_call(event, data, now)
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
