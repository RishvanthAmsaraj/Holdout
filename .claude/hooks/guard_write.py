#!/usr/bin/env python3
"""PreToolUse hook for Edit/Write: block writes to secret files, to the guardrails themselves (.claude/ and
tests/_netguard.py: a human changes those) and content that looks like a credential. A .pem file may be
written when it holds certificates only; a private key in any file is blocked by its content."""

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _patterns import GUARDRAIL_PATH, SECRET_PATH, find_credentials


def _texts(tool_input):
    for key in ("content", "new_string", "new_source"):  # Write, Edit, NotebookEdit
        if isinstance(tool_input.get(key), str):
            yield tool_input[key]
    for edit in tool_input.get("edits") or []:
        if isinstance(edit, dict) and isinstance(edit.get("new_string"), str):
            yield edit["new_string"]


def check(tool_input):
    path = str(tool_input.get("file_path") or tool_input.get("notebook_path") or "").replace("\\", "/")
    if SECRET_PATH.search(path):
        return f"writing to {path} is not allowed (secret file)"
    if GUARDRAIL_PATH.search(path):
        return f"{path} is a guardrail; a human changes it, not the agent"
    if path.lower().endswith(".pem"):
        texts = list(_texts(tool_input))
        if not texts or not all("-----BEGIN CERTIFICATE-----" in t and "PRIVATE KEY" not in t for t in texts):
            return f"{path}: a .pem file may hold certificates only (keys belong in the environment or a vault)"
    for text in _texts(tool_input):
        found = find_credentials(text)
        if found:
            return f"content looks like a credential ({', '.join(found)}); use environment variables instead"
    return None


def main():
    try:
        event = json.load(sys.stdin)
        if not isinstance(event, dict):
            raise ValueError("hook input must be a JSON object")
        reason = check(event.get("tool_input") or {})
    except (ValueError, AttributeError) as exc:  # fail closed: an unreadable event is not an allowed event
        print(f"Blocked by .claude/hooks/guard_write.py: unreadable hook input ({exc}).", file=sys.stderr)
        return 2
    if reason:
        print(f"Blocked by .claude/hooks/guard_write.py: {reason}.", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
