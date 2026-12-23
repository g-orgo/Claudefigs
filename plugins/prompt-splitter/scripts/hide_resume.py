"""Hides split child sessions from the Claude Code /resume picker.

The picker drops a session whose transcript tail carries a `continued-in` record
pointing at a target transcript that exists and has content. This module writes
that record for the sessions the splitter launched, reopens nothing and keeps
the transcript itself untouched.
"""

import datetime as dt
import glob
import json
import os
import shutil
import subprocess
import sys
import time

STATE_FILE = os.path.expanduser("~/.claude/state/prompt-splitter.jsonl")
PROJECTS_DIR = os.path.expanduser("~/.claude/projects")
TAIL_BYTES = 256 * 1024
# Seconds to wait between the deferred marks after a Stop hook.
DEFER_DELAYS = (2, 6)
TARGET_MARK = b'"parentUuid":'
# Claude Code matches this exact text, so the marker must be written without spaces.
MARKER_TEXT = '"type":"continued-in"'
MARKER_BYTES = MARKER_TEXT.encode("utf-8")
# Same length as the marker, so --unhide can flip it in place without moving any byte.
UNHIDDEN_BYTES = MARKER_TEXT.replace("continued-in", "continued-no").encode("utf-8")
BACKUP_DIR = os.path.expanduser("~/.claude/state/prompt-splitter-backup")


def _completed(obj: dict) -> bool:
    """True when the record ends the session: a finished assistant turn or a human prompt."""
    kind = obj.get("type")
    message = obj.get("message")
    if not isinstance(message, dict):
        message = {}
    api_error = obj.get("isApiErrorMessage") is True or message.get("isApiErrorMessage") is True
    if kind == "assistant":
        return isinstance(message.get("stop_reason"), str) and not api_error
    if kind == "user":
        if obj.get("isMeta") is True or message.get("isMeta") is True:
            return False
        content = message.get("content")
        if isinstance(content, str):
            return True
        if isinstance(content, list):
            return any(isinstance(block, dict) and block.get("type") == "text" for block in content)
    return False


def needs_marker(tail_text: str, target: str) -> bool:
    """True when the tail does not yet hide the session behind `target`."""
    try:
        for line in reversed(tail_text.splitlines()):
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except Exception:
                continue
            if not isinstance(obj, dict):
                continue
            if obj.get("type") == "continued-in":
                if MARKER_TEXT not in line:
                    continue  # a spaced marker is invisible to Claude Code
                return obj.get("continuedInSessionId") != target
            if _completed(obj):
                return True
        return True
    except Exception:
        return True


def target_for(transcript_path: str, session_id: str, parent: str) -> str:
    """The parent transcript when it exists, else the session itself."""
    try:
        if parent:
            sibling = os.path.join(os.path.dirname(transcript_path), parent + ".jsonl")
            if os.path.exists(sibling):
                return parent
    except Exception:
        pass
    return session_id


# Split children found through the agent registry: session id -> parent id. Only successes are
# kept, so a later deferred mark can still look again while the record is not written yet.
_ELIGIBLE: dict[str, str] = {}


def _same(a: object, b: object) -> bool:
    """Short and full session ids name the same session when their first 8 characters match."""
    return isinstance(a, str) and isinstance(b, str) and bool(a) and a[:8] == b[:8]


def _is_parent_of_any(session_id: str) -> bool:
    return any(_same(obj.get("parent"), session_id) for obj in _records())


def _epoch(value: object) -> float | None:
    if isinstance(value, (int, float)):
        return float(value)
    if not isinstance(value, str) or not value:
        return None
    try:
        return dt.datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _agent_entry(session_id: str) -> dict | None:
    """The registry entry of this session, or None on any failure (no mark then)."""
    try:
        out = subprocess.run(
            ["claude", "agents", "--json", "--all"],
            capture_output=True, text=True, timeout=10, check=False,
        )
        if out.returncode != 0:
            return None
        data = json.loads(out.stdout)
    except Exception:
        return None
    items = data
    if isinstance(data, dict):
        items = next((v for v in data.values() if isinstance(v, list)), [])
    for entry in items if isinstance(items, list) else []:
        if isinstance(entry, dict) and entry.get("sessionId") == session_id:
            return entry
    return None


def _started_before_record(transcript_path: str, started: object) -> bool:
    """True when the transcript's first timestamped record is later than the record's start."""
    try:
        start = _epoch(started)
        if start is None:
            return False
        with open(transcript_path, encoding="utf-8", errors="replace") as fh:
            for _, line in zip(range(200), fh):
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                if isinstance(obj, dict) and isinstance(obj.get("timestamp"), str):
                    first = _epoch(obj["timestamp"])
                    return first is not None and first > start
        return False
    except Exception:
        return False


def _eligible_parent(session_id: str, transcript_path: str) -> str:
    """Parent of an unrecorded session started inside a split, or "" when it may not be marked."""
    if session_id in _ELIGIBLE:
        return _ELIGIBLE[session_id]
    try:
        if os.environ.get("CLAUDE_SPLIT_CHILD") != "1":
            return ""
        if _recorded_child(session_id) or _is_parent_of_any(session_id):
            return ""
        entry = _agent_entry(session_id)
        if entry is None:
            return ""
        rec = next((r for r in _records() if _same(r.get("id"), entry.get("id"))), None)
        if rec is None or not _same(rec.get("id"), entry.get("id")):
            return ""
        parent = rec.get("parent")
        if not isinstance(parent, str) or not parent:
            return ""
        if not _started_before_record(transcript_path, rec.get("started")):
            return ""
        _ELIGIBLE[session_id] = parent
        return parent
    except Exception:
        return ""


def may_mark(session_id: str, transcript_path: str = "") -> bool:
    """The one eligibility rule, used by every path (hook, deferred marks, sweep, CLI).

    A recorded split child may be hidden. The main session is never recorded, so it is never
    hidden, even when it runs inside a child job (the env var is inherited there).
    An unrecorded session is only marked when it was started inside a split (CLAUDE_SPLIT_CHILD=1),
    the agent registry lists it as a recorded child, it is not the parent of any record, and its
    transcript starts after the record's start. Any failure means no mark.
    """
    try:
        if _recorded_child(session_id):
            return True
        return bool(_eligible_parent(session_id, transcript_path))
    except Exception:
        return False


def hide(transcript_path: str, session_id: str, parent: str) -> bool:
    """Append the continued-in marker once; True when a line was written."""
    try:
        if not may_mark(session_id, transcript_path):
            return False
        parent = parent or _ELIGIBLE.get(session_id, "")
        before = os.stat(transcript_path)
        with open(transcript_path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - TAIL_BYTES))
            data = fh.read()
        if TARGET_MARK not in data:
            return False
        tail = data.decode("utf-8", "replace")
        target = target_for(transcript_path, session_id, parent)
        if not needs_marker(tail, target):
            return False
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        marker = {
            "type": "continued-in",
            "timestamp": now,
            "sessionId": session_id,
            "continuedInSessionId": target,
        }
        line = json.dumps(marker, separators=(",", ":")) + "\n"
        prefix = "" if data.endswith(b"\n") else "\n"
        fd = os.open(transcript_path, os.O_WRONLY | os.O_APPEND)
        try:
            os.write(fd, (prefix + line).encode("utf-8"))
        finally:
            os.close(fd)
        # Keep the modification time, so the marker does not move the session in any list.
        os.utime(transcript_path, ns=(before.st_atime_ns, before.st_mtime_ns))
        return True
    except Exception:
        return False


def parent_of(session_id: str) -> str:
    """The parent recorded for this split session, or ""."""
    try:
        override = os.environ.get("CLAUDE_SPLIT_PARENT")
        if override:
            return override
        want = session_id[:8]
        parent = ""
        with open(STATE_FILE, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                if isinstance(obj, dict) and obj.get("id") == want:
                    found = obj.get("parent")
                    parent = found if isinstance(found, str) else ""
        return parent
    except Exception:
        return ""


def _records() -> list[dict]:
    try:
        out = []
        with open(STATE_FILE, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                if isinstance(obj, dict) and obj.get("id"):
                    out.append(obj)
        return out
    except Exception:
        return []


SEEN_FILE = os.path.expanduser("~/.claude/state/prompt-splitter-hidden.json")


def _load_seen() -> dict:
    try:
        with open(SEEN_FILE, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_seen(seen: dict) -> None:
    try:
        tmp = SEEN_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(seen, fh)
        os.replace(tmp, SEEN_FILE)
    except Exception:
        pass


def _backfill(quiet: bool = False) -> None:
    """Hides every recorded split session. A file whose size and mtime match the last
    checked state is skipped with a stat only, so this is cheap enough for SessionStart."""
    seen = _load_seen()
    hidden = 0
    checked = 0
    for entry in _records():
        key = str(entry.get("id"))
        parent = entry.get("parent") if isinstance(entry.get("parent"), str) else ""
        pattern = os.path.join(PROJECTS_DIR, "*", key + "*.jsonl")
        for path in sorted(glob.glob(pattern)):
            stem = os.path.basename(path)[: -len(".jsonl")]
            if not stem.startswith(key):
                continue
            checked += 1
            try:
                st = os.stat(path)
            except OSError:
                continue
            state = [st.st_size, st.st_mtime_ns]
            if seen.get(path) == state:
                continue
            if hide(path, stem, parent):
                hidden += 1
                try:
                    st = os.stat(path)
                    state = [st.st_size, st.st_mtime_ns]
                except OSError:
                    continue
            seen[path] = state
    _save_seen(seen)
    if not quiet:
        print(f"hidden {hidden} of {checked}")


def _hook() -> None:
    try:
        if os.environ.get("CLAUDE_SPLIT_CHILD") != "1":
            return
        raw = sys.stdin.read()
        data = json.loads(raw or "{}")
        if not isinstance(data, dict):
            return
        transcript = data.get("transcript_path")
        session_id = data.get("session_id")
        if not transcript or not session_id:
            return
        transcript, session_id = str(transcript), str(session_id)
        parent = parent_of(session_id) or _eligible_parent(session_id, transcript)
        if "--defer" not in sys.argv[1:]:
            hide(transcript, session_id, parent)
            return
        # Stop fires before the final reply reaches the transcript, so a detached child
        # marks it again once the engine has written it. The hook itself returns at once.
        if os.fork() != 0:
            return
        os.setsid()
        if os.fork() != 0:
            os._exit(0)
        null = os.open(os.devnull, os.O_RDWR)
        for fd in (0, 1, 2):
            os.dup2(null, fd)  # free the hook's pipes, so Claude Code does not wait for this child
        for delay in DEFER_DELAYS:
            time.sleep(delay)
            hide(transcript, session_id, parent)
        os._exit(0)
    except Exception:
        return


def _recorded_child(session_id: str) -> bool:
    return any(obj.get("id") == session_id[:8] for obj in _records())


def _marker_offsets(path: str, session_id: str, size: int) -> list[int]:
    """Byte offsets of the continued-in markers written for session_id, scanning up to `size`."""
    offsets = []
    with open(path, "rb") as fh:
        pos = 0
        for raw in fh:
            start = pos
            pos += len(raw)
            if pos > size:
                break
            if MARKER_BYTES not in raw:
                continue  # spaced markers are invisible to Claude Code and are left alone
            try:
                obj = json.loads(raw.decode("utf-8", "replace"))
            except Exception:
                continue
            if isinstance(obj, dict) and obj.get("type") == "continued-in" and obj.get("sessionId") == session_id:
                # The raw key cannot sit inside a string value: quotes there are escaped.
                offsets.append(start + raw.index(MARKER_BYTES))
    return offsets


def _before_write() -> None:
    """Hook point between the scan and the write, so tests can simulate a live append."""


def unhide(session_id: str, dry_run: bool = False, force: bool = False) -> str:
    """Flips this session's continued-in markers to continued-no in place and forgets its sweep state."""
    if _recorded_child(session_id) and not force:
        return f"{session_id}: refused, recorded split child (use --force)"
    paths = glob.glob(os.path.join(PROJECTS_DIR, "*", session_id + ".jsonl"))
    if not paths:
        return f"{session_id}: no transcript found"
    lines = []
    for path in paths:
        st = os.stat(path)
        offsets = _marker_offsets(path, session_id, st.st_size)
        if dry_run or not offsets:
            lines.append(f"{path}: {len(offsets)} marker(s){' (dry run)' if dry_run else ''}")
            continue
        _before_write()
        os.makedirs(BACKUP_DIR, exist_ok=True)
        stamp = dt.datetime.now().strftime("%Y%m%dT%H%M%S%f")
        shutil.copy2(path, os.path.join(BACKUP_DIR, f"{session_id}-{stamp}.jsonl"))
        with open(path, "r+b") as fh:
            for offset in offsets:
                fh.seek(offset)
                fh.write(UNHIDDEN_BYTES)
        # Writes only touch bytes below the scanned size, so lines appended meanwhile survive.
        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
        lines.append(f"{path}: {len(offsets)} marker(s) flipped")
    if not dry_run:
        seen = _load_seen()
        stale = [key for key in seen if os.path.basename(key)[: -len(".jsonl")] == session_id]
        if stale:
            for key in stale:
                del seen[key]
            _save_seen(seen)
    return f"{session_id}: " + "; ".join(lines)


def main() -> int:
    try:
        args = sys.argv[1:]
        if "--unhide" in args:
            ids = [a for a in args[args.index("--unhide") + 1:] if not a.startswith("--")]
            for sid in ids:
                print(unhide(sid, dry_run="--dry-run" in args, force="--force" in args))
        elif "--hook" in args:
            _hook()
        elif "--all" in sys.argv[1:]:
            _backfill(quiet="--quiet" in sys.argv[1:])
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
