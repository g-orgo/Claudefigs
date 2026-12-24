"""Dispatch each group of a split plan to its own background Claude session.

Usage: dispatch.py plan.json [--view konsole|none] [--permission-mode MODE] [--append GROUP | --new-group]
       dispatch.py --wait <state.json>   (internal: launches the groups that were waiting)
Plan: {"cwd": "...", "groups": [{"name": "short-kebab", "title": "...", "prompt": "...", "after": ["other"]}]}
"after" lists the groups this one waits for; groups without it start at once.

Chains: groups linked by "after" (shared context or one builds on another) form a chain.
Each chain runs in sequence and is numbered K.S; chains run in parallel with each other.
Independent groups are single-item chains, numbered K and run async.

Appending: when the dispatching session already belongs to a split run (it is the parent of a
group, or one of its children), the plan is appended to that group instead of starting a new one:
same group id and parent, indices and chain numbers continue after the existing items, and the
records carry the next "batch" number so the pane delivers the new items to the same parent.
"after" may also name the existing items of the group. --append GROUP picks the group explicitly;
--new-group forces a fresh group.
"""

import argparse
import datetime as dt
import glob
import json
import os
import re
import subprocess
import sys
import time
import uuid

from slots import (
    free_slots,
    is_busy,
    launch_lock,
    load_config,
    load_live_agents,
    load_records,
    max_sessions,
    note_launch,
)
from stops import (
    RESUMABLE,
    RUN_WINDOW_S,
    STALE_S,
    classify,
    load_stops,
    own_transcript,
    record_resume,
    record_stop,
    resume_due,
    resume_prompt,
    run_recent,
)

STATE_DIR = os.path.expanduser("~/.claude/state")
STATE_FILE = os.path.join(STATE_DIR, "prompt-splitter.jsonl")
PERMISSION_MODES = ["acceptEdits", "auto", "bypassPermissions", "manual", "dontAsk", "plan"]
# "backgrounded · <id> · <name>" (middle dot U+00B7)
BG_RE = re.compile(r"backgrounded\s*·\s*(\S+)\s*·\s*(\S+)")
POLL_INTERVAL_S = 15
IDLE_POLL_S = 60  # nothing running, launchable or due soon
PROC_DIR = "/proc"
# Same grace as the mod's isRunning: a missing agent counts as ended after this many seconds.
MISSING_GRACE_S = 90
# A just-launched item may not report "working" yet, so it never counts as ended this early.
MIN_RUN_S = 45
# The automatic revive (hooks, viewer) leaves queues untouched for longer than this alone.
AUTO_REVIVE_MAX_AGE_S = 7 * 24 * 60 * 60
# Completion icons shown before each item in the table (same marks as status.py).
DONE_MARK = "✓"
PENDING_MARK = "○"
LEGEND = "✓ completo   ○ em andamento ou aguardando"
SCOPE_LINE = "Mexa so no que este pedido exige; sem commit nem push."
# Legacy paragraph added to old prompts: one paragraph, tolerant to wording changes after "one of".
LEGACY_RE = re.compile(
    r"^You were started by prompt-splitter as one of(?:(?!\n[ \t]*\n).)*?do not commit or push\.[ \t]*(?:\n[ \t]*\n|\n|\Z)",
    re.M | re.S,
)
COPY_RE = re.compile(r"(?i)\b(copy|copia|started a copy)\b")
STOP_TIMEOUT_S = 60
STOP_WAIT_S = 20  # polls of `claude agents` after `claude stop`, one second apart
RESUME_TIMEOUT_S = 300


def child_prompt(text: str) -> str:
    """Prompt sent to a split child: legacy boilerplate removed, the short scope line appended once."""
    text = LEGACY_RE.sub("", text).rstrip()
    if text.endswith(SCOPE_LINE):
        return text
    return f"{text}\n\n{SCOPE_LINE}"


def child_env(parent: str | None) -> dict:
    """Environment of a split child: marked as a child of the parent session, without the parent's session id."""
    env = dict(os.environ, CLAUDE_SPLIT_CHILD="1")
    if parent:
        env["CLAUDE_SPLIT_PARENT"] = parent
    env.pop("CLAUDE_CODE_SESSION_ID", None)
    return env


def fail(message: str) -> None:
    print(message, file=sys.stderr)
    sys.exit(2)


def after_of(group: dict) -> list[str]:
    return [str(dep) for dep in (group.get("after") or [])]


def session_name(group: dict) -> str:
    return "split-" + group["name"]


def group_title(group: dict) -> str:
    """Return the group's title, else the first prompt line clipped to 60 chars."""
    title = str(group.get("title") or "").strip()
    if title:
        return title
    first_line = str(group.get("prompt") or "").strip().splitlines()[0:1]
    head = first_line[0].strip() if first_line else ""
    return head if len(head) <= 60 else head[:57].rstrip() + "..."


def order_groups(groups: list[dict]) -> list[dict]:
    """Return the groups in execution order, stable on plan order. Exits 2 on unknown names or cycles."""
    names = {str(g.get("name") or "") for g in groups}
    for group in groups:
        for dep in after_of(group):
            if dep not in names:
                fail(f"Group '{group.get('name')}' waits for unknown group '{dep}'.")
    placed: list[dict] = []
    done: set[str] = set()
    remaining = list(groups)
    while remaining:
        ready = next((g for g in remaining if all(d in done for d in after_of(g))), None)
        if ready is None:
            stuck = ", ".join(str(g.get("name")) for g in remaining)
            fail(f"Cycle in 'after' between groups: {stuck}.")
        placed.append(ready)
        done.add(str(ready["name"]))
        remaining = [g for g in remaining if g is not ready]
    return placed


def plan_items(
    groups: list[dict], existing: dict[str, int] | None = None, index_base: int = 0, chain_base: int = 0
) -> list[dict]:
    """Return the execution order as items with index, after, chain and label fields.

    Chains are the connected components of the "after" graph, numbered by the smallest plan
    position of their members. Inside a chain each step also waits for the step before it.
    When appending, `existing` maps the names of the group's current items to their indices: an
    "after" on one of them only adds that index to the dependencies, and new indices and chain
    numbers start after index_base and chain_base.
    """
    existing = existing or {}
    new_names = {str(g.get("name") or "") for g in groups}
    old_deps = {
        str(g.get("name")): [d for d in after_of(g) if d not in new_names and d in existing] for g in groups
    }
    # Dependencies on existing items are resolved here, so the ordering only sees the new groups.
    groups = [{**g, "after": [d for d in after_of(g) if d not in old_deps[str(g.get("name"))]]} for g in groups]
    ordered = order_groups(groups)  # exits 2 on unknown names or cycles
    plan_pos = {str(g["name"]): i for i, g in enumerate(groups)}
    parent = {name: name for name in plan_pos}

    def root(name: str) -> str:
        while parent[name] != name:
            name = parent[name]
        return name

    for group in groups:
        for dep in after_of(group):
            parent[root(str(group["name"]))] = root(dep)
    members: dict[str, list[dict]] = {}
    for group in ordered:  # topological order, so each chain keeps a valid order
        members.setdefault(root(str(group["name"])), []).append(group)
    chains = sorted(members.values(), key=lambda chain: min(plan_pos[str(g["name"])] for g in chain))

    items: list[dict] = []
    index_of: dict[str, int] = {}
    for chain_no, chain in enumerate(chains, start=chain_base + 1):
        for step, group in enumerate(chain, start=1):
            index = index_base + len(items) + 1  # chains are contiguous in the execution order
            index_of[str(group["name"])] = index
            deps = {index_of[dep] for dep in after_of(group)}
            deps |= {existing[dep] for dep in old_deps[str(group["name"])]}
            if step > 1:
                deps.add(index - 1)  # the previous step of the chain
            label = str(chain_no) if len(chain) == 1 else f"{chain_no}.{step}"
            items.append({
                "index": index,
                "after": sorted(deps),
                "group": group,
                "chain": chain_no,
                "step": step,
                "chain_len": len(chain),
                "label": label,
                "mode": "async" if len(chain) == 1 else "sync",
            })
    return items


def start_group(
    group: dict, cwd: str, permission_mode: str | None, parent: str | None = None
) -> tuple[str | None, str]:
    name = session_name(group)
    cmd = ["claude", "--bg", "-n", name]
    if permission_mode:
        cmd += ["--permission-mode", permission_mode]
    cmd.append(child_prompt(group["prompt"]))
    env = child_env(parent)
    proc = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, timeout=300)
    out = (proc.stdout or "") + (proc.stderr or "")
    if "Workspace not trusted" in out:
        print(
            f"Workspace {cwd} is not trusted by Claude Code. Run `claude` once in that "
            "directory and accept the trust prompt, then dispatch again.",
            file=sys.stderr,
        )
        sys.exit(2)
    match = BG_RE.search(out)
    if not match:
        print(f"Could not read a session id for '{name}': {out.strip()[:200]}", file=sys.stderr)
        return None, name
    return match.group(1), name


def find_parent_transcript(parent: str | None) -> str:
    """Return the absolute path of the parent session transcript, or "" when unknown."""
    if not parent:
        return ""
    pattern = os.path.expanduser(os.path.join("~/.claude/projects/*", parent + ".jsonl"))
    matches = sorted(glob.glob(pattern))
    return os.path.abspath(matches[0]) if matches else ""


def last_per_index(records: list[dict]) -> dict[int, dict]:
    """The last record of each item index (a launched item follows its waiting record)."""
    out: dict[int, dict] = {}
    for rec in records:
        if isinstance(rec.get("index"), int):
            out[rec["index"]] = rec
    return out


def session_group(records: list[dict], session: str | None) -> str | None:
    """The split group this session belongs to: as a child first (its record id is the short
    session id), else the latest group it dispatched as parent. None when it has none."""
    if not session:
        return None
    short = session[:8]
    as_child = [r for r in records if r.get("id") == short and r.get("parent")]
    if as_child:
        return str(as_child[-1]["group"])
    as_parent = [r for r in records if r.get("parent") == session]
    return str(as_parent[-1]["group"]) if as_parent else None


def append_target(records: list[dict], group_id: str) -> dict | None:
    """What a new batch of an existing group continues from, or None when the group has no records."""
    members = [r for r in records if r.get("group") == group_id]
    if not members:
        return None
    slots = last_per_index(members)
    names: dict[str, int] = {}
    for index in sorted(slots):
        name = str(slots[index].get("name") or "")
        names[name[len("split-"):] if name.startswith("split-") else name] = index
    first = members[0]
    return {
        "group": group_id,
        "parent": first.get("parent") or None,
        "parent_transcript": next((r["parent_transcript"] for r in members if r.get("parent_transcript")), ""),
        "parent_cwd": next((r["parent_cwd"] for r in members if r.get("parent_cwd")), ""),
        "names": names,
        "index_base": max(slots, default=len(members)),
        "chain_base": max((int(r.get("chain") or 0) for r in members), default=0) or max(slots, default=0),
        "batch": max(int(r.get("batch") or 1) for r in members) + 1,
    }


def iso_epoch(value) -> float:
    try:
        return dt.datetime.fromisoformat(str(value)).timestamp()
    except ValueError:
        return time.time()


def refresh_existing(state: dict) -> None:
    """Fill state["launched"] with the existing items of the group that a new batch waits on,
    once their launch is recorded (an existing item may itself still be waiting)."""
    wanted = [i for i in state.get("existing") or [] if str(i) not in state["launched"]]
    if not wanted:
        return
    slots = last_per_index([r for r in load_records(STATE_FILE) if r.get("group") == state["common"]["group"]])
    for index in wanted:
        rec = slots.get(index)
        if rec is None or rec.get("state") == "waiting":
            continue
        state["launched"][str(index)] = {"id": rec.get("id"), "started": iso_epoch(rec.get("started"))}


def reconcile(state: dict, records: list[dict]) -> None:
    """Make a saved queue match the dispatch records, which are the source of truth: drop the
    pending items that already started and fill in the started ones. State files older than v2
    never removed a started item, so there an item also needs its waiting record to stay."""
    latest = last_per_index([r for r in records if r.get("group") == state["common"]["group"]])
    current = state.get("v") == 2
    keep = []
    for item in state["pending"]:
        rec = latest.get(item["index"])
        if (rec is None and current) or (rec is not None and rec.get("state") == "waiting"):
            keep.append(item)
    state["pending"] = keep
    launched = state.setdefault("launched", {})
    for index, rec in latest.items():
        if rec.get("state") != "waiting":
            launched[str(index)] = {"id": rec.get("id"), "started": iso_epoch(rec.get("started"))}


def already_started(state: dict, item: dict, records: list[dict]) -> bool:
    """True when the records show this item launched (by another waiter, or before a crash)."""
    latest = last_per_index([r for r in records if r.get("group") == state["common"]["group"]])
    rec = latest.get(item["index"])
    if rec is None or rec.get("state") == "waiting":
        return False
    state["launched"][str(item["index"])] = {"id": rec.get("id"), "started": iso_epoch(rec.get("started"))}
    return True


def record(entry: dict) -> None:
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    with open(STATE_FILE, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry) + "\n")


def open_konsole(session_id: str) -> None:
    subprocess.Popen(
        ["konsole", "--new-tab", "-e", "claude", "attach", session_id],
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def base_fields(item: dict, started: str, common: dict) -> dict:
    group = item["group"]
    return {
        "name": session_name(group),
        "title": group_title(group),
        "cwd": common["cwd"],
        "prompt_head": group["prompt"][:120],
        "started": started,
        "parent": common["parent"],
        "group": common["group"],
        "index": item["index"],
        "total": common["total"],
        "parent_transcript": common["parent_transcript"],
        "parent_cwd": common["parent_cwd"],
        "after": item["after"],
        "chain": item["chain"],
        "step": item["step"],
        "chain_len": item["chain_len"],
        "label": item["label"],
        "mode": item["mode"],
        "batch": common.get("batch", 1),
    }


def item_ended(agent: dict | None, started: float, now: float) -> bool:
    """An item ended when its live agent is not busy, or when it has been missing past the grace."""
    if now - started < MIN_RUN_S:
        return False
    if agent is not None:
        return not is_busy(agent)
    return now - started > MISSING_GRACE_S


def dep_ended(state: dict, dep: int, agents: dict, now: float, latest: dict | None = None) -> bool:
    """A dependency releases its dependents only when its child is classified `finished`.
    `latest` maps index to the latest dispatch record of the group. Without a transcript
    (`unknown`), or when classify fails, the old rule applies so old runs do not hang."""
    entry = state["launched"].get(str(dep))
    if entry is None:
        return False  # still waiting itself
    if entry.get("id") is None:
        return True  # launch failed: release the dependents instead of hanging
    agent = agents.get(entry["id"])
    if now - entry["started"] < MIN_RUN_S:
        return False  # just launched: keep the grace period
    rec = (latest or {}).get(dep)
    if rec is None or rec.get("id") != entry["id"]:
        rec = {"id": entry["id"]}  # no record for this child: classify reports unknown
    try:
        kind = classify(rec, agent, now, load_stops().get(entry["id"])).kind
    except Exception as exc:  # one bad child must not block the waiter; an error is never "finished"
        print(f"Could not classify child {entry['id']}: {exc}", file=sys.stderr)
        return False
    if kind == "finished":
        return True
    if kind == "unknown":
        return item_ended(agent, entry["started"], now)
    return False  # limit, error, cut, thrashing, asking, running, user_stopped, displaced


def launch_waiting(state: dict, item: dict) -> None:
    group = item["group"]
    started = dt.datetime.now(dt.timezone.utc).isoformat()
    try:
        session_id, _ = start_group(
            group, state["common"]["cwd"], state["permission_mode"], parent=state["common"].get("parent")
        )
    except (Exception, SystemExit) as exc:
        print(f"Launch failed for '{session_name(group)}': {exc}", file=sys.stderr)
        session_id = None
    state["launched"][str(item["index"])] = {"id": session_id, "started": time.time()}
    if session_id is None:
        print(f"No session id for '{session_name(group)}'; its dependents are released.", file=sys.stderr)
        return
    note_launch(session_id)
    record({"id": session_id, **base_fields(item, started, state["common"])})
    if state["view"] == "konsole":
        open_konsole(session_id)


def write_state(path: str, state: dict) -> None:
    """Persist the waiter state atomically, so a crash never leaves a half-written file."""
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh)
    os.replace(tmp, path)


def try_launch(state: dict, item: dict, agents: dict, agents_at: float) -> bool:
    """Launch one waiting item if its dependencies ended and a slot is free. Runs under the launch lock."""
    now = time.time()
    with launch_lock():
        records = load_records(STATE_FILE)
        if already_started(state, item, records):
            return True
        latest = last_per_index([r for r in records if r.get("group") == state["common"]["group"]])
        if not all(dep_ended(state, dep, agents, now, latest) for dep in item["after"]):
            return False
        if free_slots(agents, records, now=agents_at, limit=state.get("max"), group=state["common"]["group"]) < 1:
            return False
        launch_waiting(state, item)
        return True


def run_start(state: dict) -> float:
    """Start of the run: the oldest launch recorded in the state, or now when there is none."""
    starts = [float(entry["started"]) for entry in state.get("launched", {}).values() if entry.get("started")]
    return min(starts) if starts else time.time()


def child_settled(rec: dict, stop, entry: dict | None) -> bool:
    """A child needs no more supervision: finished, user stopped, displaced, gave up, or unknown with no transcript."""
    if stop.kind == "running":
        return False  # a running child is never settled, even when given up by hand
    if stop.kind in ("finished", "user_stopped", "displaced"):
        return True
    if stop.kind == "unknown" and own_transcript(rec) is None:
        return True
    return bool(entry and entry.get("gave_up"))


def supervise(state: dict, agents: dict, records: list[dict], now: float) -> tuple[bool, bool]:
    """Classify every launched child of the group, store its stop, and return (settled, soon).
    `soon` means something may change within a minute, so the waiter should tick faster.
    One child raising never stops the others."""
    settled, soon = True, False
    latest = last_per_index([r for r in records if r.get("group") == state["common"]["group"]])
    for rec in latest.values():
        child = rec.get("id")
        if rec.get("state") == "waiting" or not child:
            continue
        started = iso_epoch(rec["started"]) if rec.get("started") else 0.0
        if now - started < MIN_RUN_S:
            settled = False  # just launched: grace period
            soon = True
            continue
        try:
            stop = classify(rec, agents.get(child), now, load_stops().get(child))
            entry = record_stop(child, stop, now)
        except Exception as exc:
            print(f"Could not supervise child {child}: {exc}", file=sys.stderr)
            settled = False
            continue
        if not child_settled(rec, stop, entry):
            settled = False
        if stop.kind == "running":
            soon = True
        if stop.kind in ("cut", "error", "thrashing") and can_resume(entry, now):
            soon = True  # an abandoned run (gave up or stale) is not worth a fast tick
        if stop.kind == "limit" and stop.resume_at is not None and stop.resume_at - now <= 120:
            soon = True
        if stop.kind in RESUMABLE and entry and not entry.get("gave_up") and resume_due(entry, now):
            try:
                resume_child(state, rec, now)
            except Exception as exc:  # one child must not affect the others
                print(f"Could not resume child {child}: {exc}", file=sys.stderr)
    return settled, soon


def can_resume(entry: dict | None, now: float) -> bool:
    """A stored stop can still be resumed: not given up and not older than the stale window."""
    if not entry or entry.get("gave_up"):
        return False
    since = float(entry.get("since") or now)
    return now - since <= STALE_S


def stop_agent(child: str, agent: dict) -> bool:
    """Stop an idle live job with `claude stop` and wait until it has no pid. False when it stays."""
    if not agent.get("pid"):
        return True
    try:
        subprocess.run(["claude", "stop", child], capture_output=True, text=True, timeout=STOP_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"Could not stop child {child}: {exc}", file=sys.stderr)
        return False
    for poll in range(STOP_WAIT_S + 1):
        live = (load_live_agents() or {}).get(child) or {}
        if not live.get("pid"):
            return True
        if poll < STOP_WAIT_S:
            time.sleep(1)
    return False


def stop_copy(child: str, new_id: str) -> None:
    """Stop the copy that a resume started beside the original, by the id it returned."""
    try:
        subprocess.run(["claude", "stop", new_id], capture_output=True, text=True, timeout=STOP_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"Could not stop the copy {new_id} of {child}: {exc}", file=sys.stderr)
        return
    print(f"Stopped the copy {new_id} started beside {child}.", file=sys.stderr)


def resume_child(state: dict, rec: dict, now: float) -> None:
    """Resume one stopped child of the group. The claim (checks, record_resume, note_launch) runs under
    the launch lock, so several supervisors of one group resume it exactly once. Records are never changed."""
    child = str(rec.get("id"))
    kind = ""
    with launch_lock():
        agents = load_live_agents()
        if agents is None:
            print(f"Resume of {child} skipped: agents unreadable.", file=sys.stderr)
            return
        agent = agents.get(child)
        # ids that existed before our launch: a returned id outside this set is a copy we started
        known = set(agents) | {str(r.get("id")) for r in load_records(STATE_FILE)}
        entry = load_stops().get(child)
        stop = classify(rec, agent, now, entry)
        kind = str(stop.kind)
        if kind not in RESUMABLE or not entry or entry.get("kind") != kind:
            return
        if not resume_due(entry, now) or is_busy(agent):
            return
        own = own_transcript(rec)
        if own is None:
            return
        session = str((agent or {}).get("sessionId") or "")
        if session and session != own.stem:
            return  # the job hosts another session
        if free_slots(
            agents, load_records(STATE_FILE), now=now, limit=state.get("max"), group=state["common"]["group"]
        ) < 1:
            return
        attempt = int(record_resume(child, now)["attempts"])
        note_launch(child)
    if not stop_agent(child, agent or {}):
        print(f"Resume of {child} ({kind}, attempt {attempt}) failed: the job did not stop.", file=sys.stderr)
        return
    cmd = ["claude", "--bg", "--resume", own.stem]
    if state.get("permission_mode"):
        cmd += ["--permission-mode", state["permission_mode"]]
    cmd.append(resume_prompt(kind))
    try:
        proc = subprocess.run(
            cmd, cwd=rec["cwd"], env=child_env(rec.get("parent")), capture_output=True, text=True,
            timeout=RESUME_TIMEOUT_S,
        )
        out = (proc.stdout or "") + (proc.stderr or "")
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"Resume of {child} ({kind}, attempt {attempt}) failed: {exc}", file=sys.stderr)
        return
    match = BG_RE.search(out)
    new_id = match.group(1) if match else None
    ok = new_id == child and not COPY_RE.search(out)
    if new_id and new_id != child and new_id not in known:
        stop_copy(child, new_id)
    print(
        f"Resume of {child} ({kind}, attempt {attempt}): {'ok' if ok else 'failed'}"
        f"{'' if ok else f' (returned {new_id or 'no id'})'}",
        file=sys.stderr,
    )


def wait_main(path: str) -> int:
    """Launch waiting items in pending order, one per free slot, then supervise every launched child
    until each one is finished, asking, user stopped, displaced or given up (rule 2)."""
    with open(path, encoding="utf-8") as fh:
        state = json.load(fh)
    state["v"] = 2
    state["pid"] = os.getpid()
    state["deadline"] = run_start(state) + RUN_WINDOW_S  # also extends old 12 h deadlines
    write_state(path, state)
    print(f"Waiter started with {len(state['pending'])} waiting group(s).", file=sys.stderr)
    while True:
        if time.time() > state["deadline"]:
            print(f"Stopped after the 7 day window; {len(state['pending'])} group(s) never started.", file=sys.stderr)
            return 1
        refresh_existing(state)
        agents_at = time.time()  # taken before the read: the snapshot may take a while
        agents = load_live_agents()
        soon = bool(state["pending"])
        settled = False
        if agents is not None:
            for item in list(state["pending"]):
                if try_launch(state, item, agents, agents_at):
                    state["pending"].remove(item)
                    state["deadline"] = max(state["deadline"], time.time() + RUN_WINDOW_S)
                    write_state(path, state)
            settled, children_soon = supervise(state, agents, load_records(STATE_FILE), time.time())
            soon = soon or children_soon
            write_state(path, state)
            if settled and not state["pending"]:
                return 0
        time.sleep(POLL_INTERVAL_S if soon else IDLE_POLL_S)


def pid_alive(pid, state_path: str) -> bool:
    """True only when pid is a live waiter for state_path (a reused pid running something else is not one)."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    if os.path.isdir(PROC_DIR):
        try:
            with open(os.path.join(PROC_DIR, str(pid), "cmdline"), "rb") as fh:
                argv = fh.read().split(b"\0")
        except OSError:
            return False
        return b"--wait" in argv and os.path.abspath(state_path).encode() in argv
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def waiter_alive(state: dict, state_path: str) -> bool:
    """pid_alive, plus a process scan for the old versions that did not save the waiter pid."""
    if state.get("v") == 2 or not os.path.isdir(PROC_DIR):
        return pid_alive(state.get("pid"), state_path)
    return any(pid_alive(int(name), state_path) for name in os.listdir(PROC_DIR) if name.isdigit())


def set_waiter_pid(state_path: str, pid: int) -> None:
    """Record the pid of a waiter right after it starts, so a revive never starts a second one."""
    try:
        with open(state_path, encoding="utf-8") as fh:
            state = json.load(fh)
    except (OSError, ValueError):
        return
    if isinstance(state, dict):
        state["pid"] = pid
        write_state(state_path, state)


def revive_main(auto: bool = False) -> int:
    """Restart a waiter for each state file that still has items to start and whose waiter is dead.
    auto: called by the hooks and the viewer, so it skips queues left alone for too long."""
    revived = []
    with launch_lock():
        records = load_records(STATE_FILE)
        for path in sorted(glob.glob(os.path.join(STATE_DIR, "prompt-splitter-wait-*.json"))):
            try:
                with open(path, encoding="utf-8") as fh:
                    state = json.load(fh)
            except (OSError, ValueError):
                continue
            if not isinstance(state, dict) or not isinstance(state.get("common"), dict):
                continue
            if not state["common"].get("group"):
                continue
            if auto and time.time() - os.path.getmtime(path) > AUTO_REVIVE_MAX_AGE_S:
                continue
            if waiter_alive(state, path):
                continue
            reconcile(state, records)
            if not state["pending"] and not has_resumable(state["common"]["group"], records):
                continue
            state["v"] = 2
            group_id = os.path.basename(path)[len("prompt-splitter-wait-"):-len(".json")]
            state["deadline"] = run_start(state) + RUN_WINDOW_S  # the wait_main window; a long downtime does not expire it
            write_state(path, state)
            start_waiter_process(path, group_id)
            revived.append(f"{group_id} ({len(state['pending'])} item(s))")
    if revived:
        print("Waiter reiniciado para: " + ", ".join(revived) + ".")
    elif not auto:
        print("Nenhuma fila pendente para reiniciar.")
    return 0


def stale_at(value, now: float) -> bool:
    """Whether a stop time (epoch s, or None when unknown) is older than the auto-resume horizon."""
    return value is not None and now - float(value) > STALE_S


def has_resumable(group: str, records: list[dict]) -> bool:
    """True when a child of the group needs a supervisor: asking, running, or resumable (not given up,
    not stale). Children without a decisive stored entry are classified from their transcripts. Only runs
    started inside the 7 day window are looked at, and the window is checked before any transcript is read."""
    now = time.time()
    members = [r for r in records if r.get("group") == group]
    if not any(run_recent(iso_epoch(r.get("started")), now) for r in members):
        return False
    stored = load_stops()
    agents = None
    for rec in last_per_index(members).values():
        entry = stored.get(str(rec.get("id")))
        if entry and entry.get("gave_up"):
            continue
        kind = (entry or {}).get("kind")
        if kind == "asking":
            return True
        if kind in RESUMABLE and not stale_at((entry or {}).get("resume_at"), now):
            return True
        if agents is None:
            agents = load_live_agents() or {}
        stop = classify(rec, agents.get(str(rec.get("id"))), now, entry)
        if stop.kind == "running":
            return True
        if stop.kind in RESUMABLE and not stale_at(stop.resume_at or stop.at, now):
            return True
    return False


def spawn_waiter(state: dict, group_id: str) -> str:
    # group_id is the run key: the group id, plus ".<batch>" for an appended batch, so an
    # appended run never overwrites the state file of a waiter that is still running.
    """Write the waiter state file and start one detached waiter for this run."""
    os.makedirs(STATE_DIR, exist_ok=True)
    state_path = os.path.join(STATE_DIR, f"prompt-splitter-wait-{group_id}.json")
    write_state(state_path, state)
    return start_waiter_process(state_path, group_id)


def start_waiter_process(state_path: str, group_id: str) -> str:
    """Start one detached waiter reading state_path; returns its log path."""
    log_path = os.path.join(STATE_DIR, f"prompt-splitter-waiter-{group_id}.log")
    env = dict(os.environ, CLAUDE_SPLIT_CHILD="1")
    env.pop("CLAUDE_CODE_SESSION_ID", None)
    with open(log_path, "a", encoding="utf-8") as log:
        proc = subprocess.Popen(
            [sys.executable, os.path.abspath(__file__), "--wait", os.path.abspath(state_path)],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    set_waiter_pid(state_path, proc.pid)
    return log_path


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("plan", nargs="?")
    parser.add_argument("--view", choices=["konsole", "none"], default="none")
    parser.add_argument("--permission-mode", choices=PERMISSION_MODES, default=None)
    parser.add_argument(
        "--parent",
        default=None,
        help="Parent Claude session id (defaults to CLAUDE_CODE_SESSION_ID).",
    )
    target_opts = parser.add_mutually_exclusive_group()
    target_opts.add_argument(
        "--append",
        default=None,
        metavar="GROUP",
        help="Append the plan to this existing split group (default: the group this session belongs to).",
    )
    target_opts.add_argument(
        "--new-group", action="store_true", help="Start a new split group even if this session already has one."
    )
    parser.add_argument(
        "--max", type=int, default=None, metavar="N", help="Override the launch limit for this dispatch (N >= 1)."
    )
    parser.add_argument(
        "--revive", action="store_true", help="Restart waiters for queues whose waiter process is gone."
    )
    parser.add_argument("--auto", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--wait", default=None, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.max is not None and args.max < 1:
        parser.error("--max must be an integer >= 1")
    if args.wait:
        return wait_main(args.wait)
    if args.revive:
        return revive_main(auto=args.auto)
    if not args.plan:
        parser.error("plan.json is required")
    session = args.parent or os.environ.get("CLAUDE_CODE_SESSION_ID") or None
    target = None
    if not args.new_group:
        records = load_records()
        group_wanted = args.append or session_group(records, session)
        if group_wanted:
            target = append_target(records, group_wanted)
            if target is None and args.append:
                fail(f"Split group '{args.append}' has no records to append to.")

    with open(args.plan, encoding="utf-8") as fh:
        plan = json.load(fh)
    cwd = plan["cwd"]
    groups = plan.get("groups") or []
    if not groups:
        print("Plan has no groups.", file=sys.stderr)
        return 1
    if target:
        # A new batch of the existing group: same group id and parent, numbering continues.
        group_id = target["group"]
        parent = target["parent"]
        batch = target["batch"]
        run_key = f"{group_id}.{batch}"
        items = plan_items(groups, target["names"], target["index_base"], target["chain_base"])
        existing = sorted({d for item in items for d in item["after"] if d <= target["index_base"]})
        common = {
            "cwd": os.path.realpath(cwd),
            "parent": parent,
            "group": group_id,
            "total": target["index_base"] + len(items),
            "parent_transcript": target["parent_transcript"] or find_parent_transcript(parent),
            "parent_cwd": target["parent_cwd"] or os.getcwd(),
            "batch": batch,
        }
    else:
        parent = session
        group_id = uuid.uuid4().hex[:8]
        run_key = group_id
        batch = 1
        existing = []
        items = plan_items(groups)  # exits 2 before anything is launched or recorded
        common = {
            "cwd": os.path.realpath(cwd),
            "parent": parent,
            "group": group_id,
            "total": len(items),
            "parent_transcript": find_parent_transcript(parent),
            "parent_cwd": os.getcwd(),
            "batch": batch,
        }
    limit = args.max or max_sessions(load_config())
    agents_at = time.time()  # taken before the read: the snapshot may take a while
    agents = load_live_agents()  # None when unreadable: everything is queued for the waiter
    rows = []  # (item, session name, id or status)
    launched: dict[str, dict] = {}
    pending: list[dict] = []
    queued = 0
    launched_now = 0
    with launch_lock():
        for item in items:
            index = item["index"]
            group = item["group"]
            started = dt.datetime.now(dt.timezone.utc).isoformat()
            name = session_name(group)
            if item["after"]:
                record({
                    "id": f"wait-{group_id}-{index}",  # indices never repeat inside a group
                    "state": "waiting",
                    **base_fields(item, started, common),
                })
                pending.append(item)
                rows.append((item, name, "aguardando"))
                continue
            if agents is None or free_slots(agents, load_records(STATE_FILE), now=agents_at, limit=limit) < 1:
                # No free slot now: keep it queued (no dependencies) for the waiter.
                queued_item = {**item, "after": []}
                record({
                    "id": f"wait-{group_id}-{index}",
                    "state": "waiting",
                    **base_fields(queued_item, started, common),
                })
                pending.append(queued_item)
                queued += 1
                rows.append((item, name, "na fila"))
                continue
            session_id, name = start_group(group, cwd, args.permission_mode, parent=parent)
            if session_id is None:
                launched[str(index)] = {"id": None, "started": time.time()}
                rows.append((item, name, "-"))
                continue
            launched[str(index)] = {"id": session_id, "started": time.time()}
            launched_now += 1
            note_launch(session_id)
            record({"id": session_id, **base_fields(item, started, common)})
            if args.view == "konsole":
                open_konsole(session_id)
            rows.append((item, name, session_id))

    # Every run gets a supervisor, even when nothing is pending: it keeps watching the launched
    # children and resumes the ones that stop (rules 2 and 3).
    state = {
        "v": 2,
        "pid": None,
        "max": limit,
        "common": common,
        "permission_mode": args.permission_mode,
        "view": args.view,
        "deadline": time.time() + RUN_WINDOW_S,
        "launched": launched,
        "pending": pending,
        "existing": existing,
    }
    with launch_lock():
        spawn_waiter(state, run_key)
    if queued:
        print(
            f"{launched_now} iniciados, {queued} na fila (limite de {limit} sessoes ao mesmo tempo, "
            "ou menos se faltar memoria); os da fila comecam sozinhos."
        )
    if len(pending) > queued:
        print(f"{len(pending) - queued} grupo(s) aguardam os anteriores; o waiter os inicia quando estiverem prontos.")

    if target:
        first, last = items[0]["label"], items[-1]["label"]
        span = first if first == last else f"{first} a {last}"
        print(f"Anexado ao grupo {group_id} (lote {batch}, itens {span}); os resultados voltam para a mesma sessao principal.")
    width = max(len(name) for _, name, _ in rows)
    label_width = max(len(item["label"]) for item, _, _ in rows)
    print(f"  {'#'.ljust(label_width)}  {'name'.ljust(width)}  id")
    for item, name, sid in rows:
        print(f"{PENDING_MARK} {item['label'].ljust(label_width)}  {name.ljust(width)}  {sid}")
    print(LEGEND)
    print("\nWatch: `claude agents` (panel), `claude attach <id>`, `/prompt-splitter:sessions`.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
