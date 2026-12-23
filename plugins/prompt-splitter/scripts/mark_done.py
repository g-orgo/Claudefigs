#!/usr/bin/env python3
"""Mark split items as done by hand, or undo the mark.

A marked item counts as ended for the queue (its dependents start, its slot is freed),
for /prompt-splitter:sessions and for the pane, even while its session is still busy.
Use it when a split finished its work but stays "running" (follow-up messages, a leftover
background shell, a session that never goes idle).

Usage:
  mark_done.py <ref> [<ref> ...]      mark (ref = 8-char id, split name, or name without "split-")
  mark_done.py --undo <ref> [...]     remove the mark
  mark_done.py --list                 list the marks
  mark_done.py --self                 mark the session that runs this command (CLAUDE_SESSION_ID)
"""
import argparse
import datetime as dt
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from slots import DONE_FILE, STATE_FILE, load_done_marks, load_records  # noqa: E402


def resolve(ref: str, records: list[dict]) -> dict | None:
    """Most recent started record whose id, name or name without "split-" matches ref."""
    ref = ref.strip()
    names = {ref, ref if ref.startswith("split-") else "split-" + ref}
    for rec in reversed(records):
        if rec.get("state") == "waiting":
            continue
        rid = str(rec.get("id") or "")
        if rid == ref or (rid and ref.startswith(rid)) or rec.get("name") in names:
            return rec
    return None


def save(marks: dict) -> None:
    tmp = DONE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(marks, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    os.replace(tmp, DONE_FILE)


def main() -> int:
    parser = argparse.ArgumentParser(description="Mark split items as done by hand.")
    parser.add_argument("refs", nargs="*", help="8-char id, split name, or name without split-")
    parser.add_argument("--undo", action="store_true", help="remove the mark instead")
    parser.add_argument("--list", action="store_true", help="list the marks")
    parser.add_argument("--self", dest="self_", action="store_true", help="mark this session")
    args = parser.parse_args()

    marks = load_done_marks()
    if args.list:
        if not marks:
            print("Nenhum split marcado como concluido.")
        for rid, mark in marks.items():
            print(f"{rid}  {mark.get('name', '?')}  marcado em {mark.get('at', '?')}")
        return 0

    refs = list(args.refs)
    if args.self_:
        session = os.environ.get("CLAUDE_SESSION_ID") or os.environ.get("CLAUDE_CODE_SESSION_ID") or ""
        if not session:
            print("Nao achei o id desta sessao; passe o id ou o nome do split.", file=sys.stderr)
            return 2
        refs.append(session[:8])
    if not refs:
        parser.print_usage(sys.stderr)
        return 2

    records = load_records(STATE_FILE)
    failed = False
    for ref in refs:
        rec = resolve(ref, records)
        if rec is None:
            print(f"Split nao encontrado: {ref}", file=sys.stderr)
            failed = True
            continue
        rid, name = rec["id"], rec.get("name", "?")
        if args.undo:
            if marks.pop(rid, None) is None:
                print(f"{name} ({rid}) nao estava marcado.")
            else:
                print(f"Marca removida: {name} ({rid}) volta a seguir o estado ao vivo.")
        else:
            marks[rid] = {"name": name, "at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")}
            print(f"Marcado como concluido: {name} ({rid}). Os itens que esperavam por ele podem comecar.")
    save(marks)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
