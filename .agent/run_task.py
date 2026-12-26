"""Run one ledger task's verification_command verbatim; flip passes=true only on exit code 0.

Usage: python3 -I .agent/run_task.py P1-01 [P1-02 ...]
Every run (pass or fail) is appended to the ledger's history. Refuses to flip a task whose
dependencies are not passing yet.
"""

import datetime
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LEDGER = ROOT / ".agent" / "tasks_ledger.json"


def main(ids):
    data = json.loads(LEDGER.read_text(encoding="utf-8"))
    by_id = {t["id"]: t for t in data["tasks"]}
    status = 0
    for tid in ids:
        task = by_id[tid]
        blocked = [d for d in task.get("depends_on", []) if not by_id[d]["passes"]]
        started = datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        proc = subprocess.run(["bash", "-c", task["verification_command"]], cwd=ROOT, capture_output=True, text=True)
        tail = (proc.stdout + proc.stderr).strip().splitlines()[-3:]
        entry = {"task": tid, "ran_at": started, "command": task["verification_command"], "exit_code": proc.returncode}
        if proc.returncode == 0 and blocked:
            entry["note"] = f"exit 0 but not flipped: dependencies not passing yet: {', '.join(blocked)}"
        elif proc.returncode == 0:
            task["passes"] = True
        else:
            status = 1
        data["history"].append(entry)
        print(f"{tid}: exit {proc.returncode}{' (blocked by ' + ', '.join(blocked) + ')' if blocked else ''}")
        for line in tail:
            print(f"    {line}")
    LEDGER.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return status


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
