"""Validate .agent/tasks_ledger.json (stdlib only).

Usage:
    python3 -I .agent/validate_ledger.py                     # structural + consistency checks
    python3 -I .agent/validate_ledger.py --require-all-pass  # additionally require every task to pass

Exit code 0 when valid; 1 with a list of problems otherwise.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

LEDGER = Path(__file__).resolve().parent / "tasks_ledger.json"
REQUIRED = ("id", "phase", "title", "acceptance_criteria", "verification_command", "passes")
ID_RE = re.compile(r"^P([0-5])-(\d{2})$")
VRS = {"VR-1", "VR-2", "VR-3", "VR-4", "VR-5"}


def main(argv: list[str]) -> int:
    errors: list[str] = []
    try:
        data = json.loads(LEDGER.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"cannot load {LEDGER}: {exc}")
        return 1

    tasks = data.get("tasks")
    if not isinstance(tasks, list) or not tasks:
        print("ledger must contain a non-empty 'tasks' list")
        return 1

    by_id: dict[str, dict] = {}
    for i, t in enumerate(tasks):
        where = t.get("id", f"tasks[{i}]") if isinstance(t, dict) else f"tasks[{i}]"
        if not isinstance(t, dict):
            errors.append(f"{where}: not an object")
            continue
        for key in REQUIRED:
            if key not in t:
                errors.append(f"{where}: missing '{key}'")
        m = ID_RE.match(str(t.get("id", "")))
        if not m:
            errors.append(f"{where}: id must match P<phase>-<NN>")
        elif t.get("phase") != int(m.group(1)):
            errors.append(f"{where}: phase {t.get('phase')!r} does not match id prefix")
        if not isinstance(t.get("title"), str) or not t.get("title", "").strip():
            errors.append(f"{where}: empty title")
        ac = t.get("acceptance_criteria")
        if not isinstance(ac, list) or not ac or not all(isinstance(a, str) and a.strip() for a in ac):
            errors.append(f"{where}: acceptance_criteria must be a non-empty list of strings")
        if not isinstance(t.get("verification_command"), str) or not t["verification_command"].strip():
            errors.append(f"{where}: empty verification_command")
        if not isinstance(t.get("passes"), bool):
            errors.append(f"{where}: passes must be a boolean")
        bad_vr = set(t.get("verifies", [])) - VRS
        if bad_vr:
            errors.append(f"{where}: unknown verification requirement(s) {sorted(bad_vr)}")
        if t.get("id") in by_id:
            errors.append(f"{where}: duplicate id")
        by_id[str(t.get("id"))] = t

    for tid, t in by_id.items():
        for dep in t.get("depends_on", []):
            if dep not in by_id:
                errors.append(f"{tid}: depends on unknown task {dep}")
            elif dep == tid:
                errors.append(f"{tid}: depends on itself")
            elif by_id[dep].get("phase", 99) > t.get("phase", -1):
                errors.append(f"{tid}: depends on later-phase task {dep}")
            elif t.get("passes") is True and by_id[dep].get("passes") is not True:
                errors.append(f"{tid}: marked passing but dependency {dep} is not")

    # cycle check (depth-first search)
    state: dict[str, int] = {}

    def visit(node: str, path: list[str]) -> None:
        if state.get(node) == 1:
            errors.append("dependency cycle: " + " -> ".join([*path, node]))
            return
        if state.get(node) == 2 or node not in by_id:
            return
        state[node] = 1
        for dep in by_id[node].get("depends_on", []):
            visit(dep, [*path, node])
        state[node] = 2

    for tid in by_id:
        visit(tid, [])

    phases = {t.get("phase") for t in by_id.values()}
    for p in range(1, 6):
        if p not in phases:
            errors.append(f"phase {p} has no tasks")
    covered = set().union(*(set(t.get("verifies", [])) for t in by_id.values()))
    for vr in sorted(VRS - covered):
        errors.append(f"{vr} is not covered by any task")

    if "--require-all-pass" in argv:
        # the task whose own check this is cannot pass before it has run: every other one has to
        own = "--require-all-pass"
        failing = [
            tid for tid, t in by_id.items() if t.get("passes") is not True and own not in t["verification_command"]
        ]
        if failing:
            errors.append(f"{len(failing)} task(s) not passing: {', '.join(failing)}")

    if errors:
        print(f"{len(errors)} problem(s) in {LEDGER.name}:")
        for e in errors:
            print(f"  - {e}")
        return 1
    passing = sum(1 for t in by_id.values() if t.get("passes") is True)
    print(f"{LEDGER.name}: {len(by_id)} tasks across phases {sorted(phases)}; {passing} passing; OK")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
