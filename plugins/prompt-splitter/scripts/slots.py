"""Launch slots for prompt-splitter: how many split sessions may run at once.

Stdlib only. Every launch decision (check free slots, start, note, record) runs under
launch_lock(), so concurrent dispatches and waiters never overshoot the limit.
"""

import contextlib
import fcntl
import json
import math
import os
import subprocess
import sys
import time
from typing import Iterator

STATE_DIR = os.path.expanduser("~/.claude/state")
STATE_FILE = os.path.join(STATE_DIR, "prompt-splitter.jsonl")
# Items the user marked as done by hand (/prompt-splitter:done): {id: {"at": iso}}.
DONE_FILE = os.path.join(STATE_DIR, "prompt-splitter-done.json")
LAUNCHES_FILE = os.path.join(STATE_DIR, "prompt-splitter-launches.json")
LOCK_FILE = os.path.join(STATE_DIR, "prompt-splitter-launch.lock")
CONFIG_PATH = os.path.expanduser("~/.claude/prompt-splitter.json")
MEMINFO_PATH = "/proc/meminfo"
PRESSURE_PATH = "/proc/pressure/memory"

DEFAULT_SESSION_MB = 1500
MIN_RESERVE_MB = 2048
RESERVE_FRACTION = 0.15
PRESSURE_LIMIT = 10.0
STALL_MIN_MB = 1024  # available RAM needed to start the only session of an idle group
BUSY_WINDOW_S = 45  # a noted launch counts as running for this long
RAM_WINDOW_S = 90  # a noted launch reserves its RAM for this long
PRUNE_AFTER_S = 600


def is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def read_meminfo() -> dict:
    """Return {"total": MB, "available": MB}; keys are missing when /proc/meminfo cannot be read."""
    out = {}
    try:
        with open(MEMINFO_PATH, encoding="utf-8") as fh:
            lines = fh.readlines()
    except OSError:
        return out
    for line in lines:
        parts = line.split()
        if len(parts) < 2 or parts[0] not in ("MemTotal:", "MemAvailable:"):
            continue
        try:
            mb = int(parts[1]) / 1024
        except ValueError:
            continue
        out["total" if parts[0] == "MemTotal:" else "available"] = mb
    return out


def default_reserve(total_mb: float | None) -> float:
    if total_mb is None:
        return MIN_RESERVE_MB
    return max(MIN_RESERVE_MB, RESERVE_FRACTION * total_mb)


def load_config() -> dict:
    """Read ~/.claude/prompt-splitter.json; a missing or invalid value falls back to its default."""
    cfg = {
        "max_sessions": "auto",
        "session_mb": DEFAULT_SESSION_MB,
        "reserve_mb": default_reserve(read_meminfo().get("total")),
    }
    try:
        with open(CONFIG_PATH, encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, ValueError):
        return cfg
    if not isinstance(raw, dict):
        return cfg
    value = raw.get("max_sessions")
    if (is_int(value) and value >= 1) or value == "auto":
        cfg["max_sessions"] = value
    session = raw.get("session_mb")
    if is_int(session) and session >= 1:
        cfg["session_mb"] = session
    reserve = raw.get("reserve_mb")
    if is_int(reserve) and reserve >= 0:
        cfg["reserve_mb"] = reserve
    return cfg


def max_sessions(cfg: dict) -> int:
    """The configured integer, or the auto cap: half the CPUs and half the RAM in sessions."""
    value = cfg.get("max_sessions", "auto")
    if is_int(value) and value >= 1:
        return value
    by_cpu = max(1, (os.cpu_count() or 1) // 2)
    total = read_meminfo().get("total")
    if total is None:
        return by_cpu
    return max(1, min(by_cpu, int(total * 0.5 / cfg.get("session_mb", DEFAULT_SESSION_MB))))


def pressure_high() -> bool:
    """True when the kernel reports memory pressure (PSI "some avg10" at or above the limit)."""
    try:
        with open(PRESSURE_PATH, encoding="utf-8") as fh:
            for line in fh:
                if not line.startswith("some"):
                    continue
                for token in line.split():
                    if token.startswith("avg10="):
                        return float(token[len("avg10="):]) >= PRESSURE_LIMIT
    except (OSError, ValueError):
        return False
    return False


def is_busy(agent: dict | None) -> bool:
    return agent is not None and (agent.get("status") == "busy" or agent.get("state") == "working")


def load_live_agents() -> dict | None:
    """Return {id: agent} from `claude agents --json --all`, or None when the list cannot be read."""
    try:
        proc = subprocess.run(["claude", "agents", "--json", "--all"], capture_output=True, text=True, timeout=60)
        data = json.loads(proc.stdout or "[]")
    except Exception as exc:
        print(f"Could not read `claude agents --json --all`: {exc}", file=sys.stderr)
        return None
    items = data if isinstance(data, list) else data.get("agents", [])
    return apply_done_marks({item["id"]: item for item in items if isinstance(item, dict) and item.get("id")})


def load_done_marks() -> dict:
    """Return {id: mark} of the items marked as done by hand; {} when there is none."""
    try:
        with open(DONE_FILE, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def apply_done_marks(agents: dict) -> dict:
    """A marked item counts as ended (idle, done) even while its session is busy or gone,
    so its dependents start and its slot is freed. The user's mark wins over the live state."""
    for item_id in load_done_marks():
        live = dict(agents.get(item_id) or {"id": item_id})
        live.update({"status": "idle", "state": "done", "marked": True})
        agents[item_id] = live
    return agents


def load_records(path: str | None = None) -> list[dict]:
    """Return every dispatch record of the state file, skipping unreadable lines."""
    try:
        with open(path or STATE_FILE, encoding="utf-8") as fh:
            lines = fh.readlines()
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict) and value.get("group"):
            out.append(value)
    return out


def _write_json_atomic(path: str, data) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh)
    os.replace(tmp, path)


def _read_launches() -> list[dict]:
    try:
        with open(LAUNCHES_FILE, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    return [e for e in data if isinstance(e, dict) and e.get("id") and isinstance(e.get("t"), (int, float))]


def _recent_launch_ids(window: float, now: float) -> list[str]:
    return [e["id"] for e in _read_launches() if now - e["t"] <= window]


def note_launch(session_id: str) -> None:
    """Remember a launch so its slot and RAM count before the agent shows up as busy."""
    now = time.time()
    entries = [e for e in _read_launches() if now - e["t"] <= PRUNE_AFTER_S]
    entries.append({"id": session_id, "t": now})
    _write_json_atomic(LAUNCHES_FILE, entries)


@contextlib.contextmanager
def launch_lock() -> Iterator[None]:
    """Exclusive lock around "check slots, launch, note, record"."""
    os.makedirs(os.path.dirname(LOCK_FILE), exist_ok=True)
    with open(LOCK_FILE, "a", encoding="utf-8") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def _busy_ids(agents: dict, records: list[dict]) -> set[str]:
    """Ids of the latest record per (group, index) that is not waiting and whose agent is busy."""
    latest = {}
    for rec in records:
        latest[(rec.get("group"), rec.get("index"))] = rec
    ids = set()
    for rec in latest.values():
        rid = rec.get("id")
        if rec.get("state") != "waiting" and rid and is_busy(agents.get(rid)):
            ids.add(rid)
    return ids


def free_slots(
    agents: dict, records: list[dict], now: float | None = None, limit: int | None = None, group: str | None = None
) -> int:
    """How many more split sessions may start now, across all groups.
    `group` is the group asking: when none of its sessions is running it may start one even if the RAM
    estimate has no room, so another group or a heavy program never leaves its queue stuck."""
    now = time.time() if now is None else now
    cfg = load_config()
    cap = limit if limit is not None else max_sessions(cfg)
    if pressure_high():
        return 0
    busy = _busy_ids(agents, records)
    noted = {i for i in _recent_launch_ids(BUSY_WINDOW_S, now) if i not in busy}
    running = len(busy) + len(noted)
    recent = len(_recent_launch_ids(RAM_WINDOW_S, now))
    room = cap - running
    mem = read_meminfo()
    if "available" in mem:
        ram_room = math.floor(
            (mem["available"] - cfg["reserve_mb"] - recent * cfg["session_mb"]) / cfg["session_mb"]
        )
        room = min(room, ram_room)
    free = max(0, room)
    if running == 0 and recent == 0:
        free = max(free, 1)  # never let the queue get stuck with nothing running
    elif group is not None and free < 1 and cap - running >= 1 and mem.get("available", 0) >= STALL_MIN_MB:
        members = {r.get("id") for r in records if r.get("group") == group and r.get("id")}
        if not members & (busy | set(_recent_launch_ids(RAM_WINDOW_S, now))):
            free = 1
    return free
