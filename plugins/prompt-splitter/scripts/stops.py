"""Why a split child stopped, what is stored about it, and when it should be resumed.

Stop kinds are read from the child's own transcript (the file whose name starts with the
record id), never from agent.sessionId. The state file lives under STATE_DIR and is written
atomically under a lock, so the supervisor and office can share it.
"""
import contextlib
import datetime as dt
import fcntl
import glob
import json
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional
from zoneinfo import ZoneInfo

CLAUDE_HOME = os.path.expanduser("~/.claude")
STATE_DIR = os.path.join(CLAUDE_HOME, "state")
PROJECTS_DIR = os.path.join(CLAUDE_HOME, "projects")
JOBS_DIR = os.path.join(CLAUDE_HOME, "jobs")
STOPS_NAME = "prompt-splitter-stops.json"

TAIL_BYTES = 256 * 1024  # largest tail read when looking for the last conversational record
INITIAL_TAIL = 16 * 1024
CUT_QUIET_S = 60  # a cut needs this long without transcript writes
RESUME_GAP_S = 60  # never resume the same child twice inside this gap
LIMIT_MARGIN_S = 60  # limit resumes this long after the reset
UNKNOWN_LIMIT_PERIOD_S = 900  # unknown reset: try every 15 min
STALE_S = 24 * 3600  # stops older than this past their resume time are not auto-resumed
RUN_WINDOW_S = 7 * 24 * 3600  # only runs started this recently are supervised or revived

RESUMABLE = ("limit", "error", "cut", "thrashing")
ATTEMPTS = {"error": 4, "cut": 3, "thrashing": 2}  # limit has no cap
WAITS = {"error": (60, 180, 600, 1800), "cut": (60, 60, 60), "thrashing": (60, 60)}
ASK_TOOLS = ("AskUserQuestion", "ExitPlanMode")
INTERRUPTED = "[Request interrupted by user"
THRASHING = "Autocompact is thrashing"

LIMIT_RE = re.compile(
    r"(?:(\d+)-hour limit|(session) limit|(weekly) limit)"
    r".*?resets\s+(?:([A-Za-z]{3,9})\s+(\d{1,2}),?\s+(?:at\s+)?)?"
    r"(\d{1,2})(?::(\d{2}))?\s*(am|pm)\s*\(([^)]+)\)",
    re.IGNORECASE,
)

RESUME_PROMPTS = {
    "limit": (
        "Continue from where you stopped and keep working until the request is completely done. "
        "Do not restart the work from the beginning."
    ),
    "error": (
        "The previous run stopped because of an API error. Continue from where you stopped and keep "
        "working until the request is completely done. Do not restart the work from the beginning."
    ),
    "cut": (
        "The previous run was cut in the middle of the work. Continue from where you stopped and keep "
        "working until the request is completely done. Do not restart the work from the beginning."
    ),
    "thrashing": (
        "The previous run stopped because the context was thrashing. Continue from where you stopped and "
        "keep working until the request is completely done. Read files in small ranges and cap command "
        "outputs so the context stays small."
    ),
    "finished": (
        "If the request was already completed in the previous run, only restate its final answer."
    ),
}


@dataclass
class Stop:
    kind: str  # finished, asking, limit, thrashing, error, cut, user_stopped, displaced, running, unknown
    at: float = 0.0  # epoch seconds
    resume_at: Optional[float] = None  # epoch seconds, known limit reset only
    reason: str = ""


# ---------------------------------------------------------------- transcripts

def _encode_cwd(cwd: str) -> str:
    return re.sub(r"[^A-Za-z0-9-]", "-", cwd)


def own_transcript(rec: dict) -> Optional[Path]:
    """The child's own transcript: the file whose name starts with the record id."""
    child = str((rec or {}).get("id") or "")
    if not child or not re.fullmatch(r"[A-Za-z0-9-]+", child):
        return None
    matches = []
    cwd = rec.get("cwd")
    if cwd:
        matches = glob.glob(os.path.join(PROJECTS_DIR, _encode_cwd(str(cwd)), child + "*.jsonl"))
    if not matches:
        matches = glob.glob(os.path.join(PROJECTS_DIR, "*", child + "*.jsonl"))
    if not matches:
        return None
    return Path(max(matches, key=os.path.getmtime))


def _parse(line: str):
    if line.strip() == "":
        return None
    try:
        value = json.loads(line)
    except ValueError:  # partial last line or garbage
        return None
    return value if isinstance(value, dict) else None


def _read_tail(path, size: int) -> str:
    """Last `size` bytes of the file; the first, possibly cut, line is dropped."""
    with open(path, "rb") as handle:
        handle.seek(0, os.SEEK_END)
        total = handle.tell()
        start = max(0, total - size)
        handle.seek(start)
        data = handle.read().decode("utf-8", errors="replace")
    if start > 0:
        newline = data.find("\n")
        data = data[newline + 1:] if newline >= 0 else ""
    return data


def _entries(text: str) -> list:
    return [e for e in (_parse(line) for line in text.split("\n")) if e is not None]


def _conversational(entry: dict) -> bool:
    return entry.get("type") in ("user", "assistant") and not entry.get("isSidechain") and not entry.get("isMeta")


def _blocks(entry: dict) -> list:
    content = (entry.get("message") or {}).get("content") or []
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    return [block for block in content if isinstance(block, dict)]


def _text(entry: dict) -> str:
    return " ".join(str(block.get("text") or "") for block in _blocks(entry) if block.get("type") == "text")


def _last_conversational(path):
    """Last conversational record, growing the tail until one is found or the file is read whole."""
    total = os.path.getsize(path)
    size = INITIAL_TAIL
    while True:
        found = [e for e in _entries(_read_tail(path, size)) if _conversational(e)]
        if found:
            return found[-1]
        if size >= total:
            return None
        size *= 4


def _record_epoch(entry: dict, fallback: float) -> float:
    try:
        when = dt.datetime.fromisoformat(str(entry.get("timestamp") or "").replace("Z", "+00:00"))
    except ValueError:
        return fallback
    if when.tzinfo is None:
        when = when.replace(tzinfo=dt.timezone.utc)
    return when.timestamp()


def _limit_kind(match) -> str:
    if match.group(1):
        return f"{int(match.group(1))}-hour"
    return "session" if match.group(2) else "weekly"


def _reset_ms(match, limit_dt: dt.datetime) -> float:
    """Next wall-clock occurrence of the reset time, in its own timezone, strictly after the limit record."""
    try:
        zone = ZoneInfo(match.group(9).strip())
    except Exception:  # unknown timezone name: the reset is unknown.
        return 0.0
    hour = int(match.group(6)) % 12 + (12 if match.group(8).lower() == "pm" else 0)
    minute = int(match.group(7) or 0)
    local = limit_dt.astimezone(zone)
    if match.group(4):
        try:
            month = dt.datetime.strptime(match.group(4)[:3].title(), "%b").month
        except ValueError:
            return 0.0
        day = int(match.group(5))
        for year in (local.year, local.year + 1):
            try:
                candidate = dt.datetime(year, month, day, hour, minute, tzinfo=zone)
            except ValueError:
                return 0.0
            if candidate > limit_dt:
                return candidate.timestamp() * 1000
        return 0.0
    for offset in (0, 1):
        day_value = local.date() + dt.timedelta(days=offset)
        candidate = dt.datetime(day_value.year, day_value.month, day_value.day, hour, minute, tzinfo=zone)
        if candidate > limit_dt:
            return candidate.timestamp() * 1000
    return 0.0


def usage_limit(path: str) -> tuple[str, float, float] | None:
    """(kind, limit_at_ms, reset_ms) when the last meaningful entry of the transcript is a rate-limit record."""
    try:
        entries = _entries(_read_tail(path, TAIL_BYTES))
    except OSError:
        return None
    for entry in reversed(entries):
        kind_of = entry.get("type")
        if kind_of == "user" and not entry.get("isMeta"):
            return None  # the user wrote after the limit: the session moved on.
        if kind_of != "assistant":
            continue
        if not (entry.get("isApiErrorMessage") and entry.get("error") == "rate_limit"):
            return None  # real assistant output after any limit: nothing is stopped.
        text = _text(entry)
        match = LIMIT_RE.search(text)
        try:
            limit_dt = dt.datetime.fromisoformat(str(entry.get("timestamp") or "").replace("Z", "+00:00"))
        except ValueError:
            return None
        if limit_dt.tzinfo is None:
            limit_dt = limit_dt.replace(tzinfo=dt.timezone.utc)
        limit_at = limit_dt.timestamp() * 1000
        if match is None:
            return ("session", limit_at, 0.0)
        return (_limit_kind(match), limit_at, _reset_ms(match, limit_dt))
    return None


# ---------------------------------------------------------------- job state

def _job_settled(child_id: str) -> bool:
    """Leftover background shell rule: a finished child may still report busy while it owns local_bash only."""
    try:
        with open(os.path.join(JOBS_DIR, child_id, "state.json"), encoding="utf-8") as handle:
            job = json.load(handle)
    except (OSError, ValueError):
        return False
    if not isinstance(job, dict):
        return False
    if (job.get("state"), job.get("tempo")) not in (("done", "idle"), ("blocked", "blocked")):
        return False
    flight = job.get("inFlight") or {}
    if not isinstance(flight, dict) or flight.get("queued", 1) != 0:
        return False
    kinds = flight.get("kinds") or []
    if not isinstance(kinds, list):
        return False
    if not kinds:
        return flight.get("tasks") == 0
    for kind in kinds:
        name = kind.get("kind") if isinstance(kind, dict) else kind
        if name != "local_bash":
            return False
    return True


def _settled_turn(entry: dict) -> bool:
    """Assistant record that ended its turn: stop_reason end_turn, no API error, no pending tool_use."""
    if entry.get("type") != "assistant" or entry.get("isApiErrorMessage"):
        return False
    if entry.get("message", {}).get("stop_reason") != "end_turn":
        return False
    return not any(block.get("type") == "tool_use" for block in _blocks(entry))


def _is_api_error(entry: dict) -> bool:
    return entry.get("type") == "assistant" and bool(entry.get("isApiErrorMessage"))


# ---------------------------------------------------------------- classifier

def _stopped_by_us(entry: Optional[dict], at: float) -> bool:
    """True when the stop was ours: a resumable stop whose resume came after the last conversational record."""
    if not entry or entry.get("kind") not in RESUMABLE:
        return False
    last_resume = entry.get("last_resume")
    return last_resume is not None and float(last_resume) >= at


def classify(rec: dict, agent: Optional[dict], now: float, entry: Optional[dict] = None) -> Stop:
    """Why the child stopped, read from its own transcript. `agent` is the matching `claude agents` entry or None.
    `entry` is the stored stop entry: a `stopped` agent right after our own resume (nothing conversational
    written since) was stopped by us, not by the user, so it is classified by the transcript."""
    if agent and agent.get("marked") is True:
        return Stop("finished", now, None, "marked done by the user")
    path = own_transcript(rec)
    if path is None:
        return Stop("unknown", now, None, "no transcript")
    try:
        last = _last_conversational(path)
        mtime = os.path.getmtime(path)
    except OSError:
        return Stop("unknown", now, None, "unreadable transcript")
    if last is None:
        return Stop("unknown", now, None, "no conversational record")
    child_id = str(rec.get("id"))
    agent = agent or {}
    state = agent.get("state")
    busy = agent.get("status") == "busy" or state == "working"
    other_session = str(agent.get("sessionId") or "")
    own_session = path.stem
    at = _record_epoch(last, mtime)
    quiet = now - mtime
    live = bool(agent.get("pid"))
    ended = _settled_turn(last)

    if other_session and other_session != own_session:
        if ended:
            return Stop("finished", at, None, "own turn ended")
        return Stop("displaced", at, None, "job hosts another session")
    if busy:
        if ended and _job_settled(child_id):
            return Stop("finished", at, None, "turn ended, leftover background shell")
        return Stop("running", at, None, "agent busy")
    if state == "stopped" and not (ended or _stopped_by_us(entry, at)):
        return Stop("user_stopped", at, None, "agent stopped by the user")
    if state == "stopped" and ended:
        return Stop("finished", at, None, "own turn ended before the stop")

    if _is_api_error(last):
        text = _text(last)
        if THRASHING in text:
            return Stop("thrashing", at, None, "autocompact thrashing")
        if last.get("error") == "rate_limit":
            usage = usage_limit(str(path))
            reset_ms = usage[2] if usage else 0.0
            resume_at = reset_ms / 1000 if reset_ms > 0 else None
            return Stop("limit", at, resume_at, "usage limit")
        return Stop("error", at, None, "api error")

    if last.get("type") == "assistant":
        tools = [block for block in _blocks(last) if block.get("type") == "tool_use"]
        if any(block.get("name") in ASK_TOOLS for block in tools):
            return Stop("asking", at, None, "pending question")
        if tools:
            if state == "blocked" and live:
                return Stop("asking", at, None, "pending tool, process blocked")
            if quiet < CUT_QUIET_S:
                return Stop("running", at, None, "recent transcript write")
            return Stop("cut", at, None, "pending tool without a blocked process")
        if ended:
            return Stop("finished", at, None, "turn ended")
        if quiet < CUT_QUIET_S:
            return Stop("running", at, None, "recent transcript write")
        return Stop("cut", at, None, "assistant stopped without end_turn")

    if _text(last).startswith(INTERRUPTED):
        return Stop("user_stopped", at, None, "request interrupted by user")
    if quiet < CUT_QUIET_S:
        return Stop("running", at, None, "recent transcript write")
    return Stop("cut", at, None, "transcript ends on a user record")


# ---------------------------------------------------------------- state file

def _stops_path() -> str:
    return os.path.join(STATE_DIR, STOPS_NAME)


def _read_children() -> dict:
    try:
        with open(_stops_path(), encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return {}
    children = data.get("children") if isinstance(data, dict) else None
    return children if isinstance(children, dict) else {}


def _write_children(children: dict) -> None:
    os.makedirs(STATE_DIR, exist_ok=True)
    path = _stops_path()
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump({"v": 1, "children": children}, handle, indent=1, sort_keys=True)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)


@contextlib.contextmanager
def _locked():
    os.makedirs(STATE_DIR, exist_ok=True)
    with open(_stops_path() + ".lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _update(mutate: Callable[[dict], object]):
    with _locked():
        children = _read_children()
        result = mutate(children)
        _write_children(children)
    return result


def load_stops() -> dict:
    """Mapping of record id to stop entry; empty when the file is missing or unreadable."""
    return _read_children()


def record_stop(child_id: str, stop: Stop, now: float) -> Optional[dict]:
    """Store the stop of an unfinished child. A finished child is removed, which resets its attempts."""
    def mutate(children: dict):
        if stop.kind == "finished":
            children.pop(child_id, None)
            return None
        old = children.get(child_id) or {}
        if stop.kind == "running":
            return old or None
        last_resume = old.get("last_resume")
        if old and last_resume is not None and now - last_resume < RESUME_GAP_S:
            return old  # the resumed process may not have written yet
        old_kind = old.get("kind")
        attempts = int(old.get("attempts") or 0)
        if (old_kind == "limit") != (stop.kind == "limit"):
            attempts = 0  # limit resumes are uncapped and never share the caps of the others
        cap = ATTEMPTS.get(stop.kind)
        entry = {
            "kind": stop.kind,
            "since": stop.at,
            "resume_at": stop.resume_at,
            "attempts": attempts,
            "last_resume": last_resume,
            "gave_up": cap is not None and attempts >= cap,
            "reason": stop.reason,
        }
        children[child_id] = entry
        return entry

    return _update(mutate)


def record_resume(child_id: str, now: float) -> dict:
    """Count one resume attempt (successful or not) for the child."""
    def mutate(children: dict):
        entry = children.get(child_id) or {
            "kind": "unknown", "since": now, "resume_at": None, "attempts": 0,
            "last_resume": None, "gave_up": False, "reason": "",
        }
        entry["attempts"] = int(entry.get("attempts") or 0) + 1
        entry["last_resume"] = now
        children[child_id] = entry
        return entry

    return _update(mutate)


def clear_stop(child_id: str) -> None:
    def mutate(children: dict):
        children.pop(child_id, None)

    _update(mutate)


def resume_due(entry: Optional[dict], now: float) -> bool:
    """Whether a stored unfinished child should be resumed now."""
    if not entry or entry.get("gave_up"):
        return False
    kind = entry.get("kind")
    if kind not in RESUMABLE:
        return False
    attempts = int(entry.get("attempts") or 0)
    last = entry.get("last_resume")
    if last is not None and now - last < RESUME_GAP_S:
        return False
    cap = ATTEMPTS.get(kind)
    if cap is not None and attempts >= cap:
        return False
    since = entry.get("since") or now
    anchor = last if last is not None else since
    if kind == "limit":
        reset = entry.get("resume_at")
        if reset:
            if now - reset > STALE_S:
                return False
            if last is not None and last > reset:
                # the attempt for this reset was already made: retry on the unknown-reset cadence
                return now >= last + UNKNOWN_LIMIT_PERIOD_S
            return now >= reset + LIMIT_MARGIN_S
        if now - anchor > STALE_S:
            return False
        return now >= anchor + UNKNOWN_LIMIT_PERIOD_S
    if now - anchor > STALE_S:
        return False
    waits = WAITS[kind]
    return now >= anchor + waits[min(attempts, len(waits) - 1)]


def resume_prompt(kind: str) -> str:
    """Prompt sent to a child resumed after a stop of this kind."""
    return RESUME_PROMPTS.get(kind, RESUME_PROMPTS["cut"])


def now_epoch() -> float:
    return time.time()


def run_recent(started: float, now: float) -> bool:
    """Whether a run started at `started` (epoch s) is still inside the 7 day window."""
    return now - started <= RUN_WINDOW_S
