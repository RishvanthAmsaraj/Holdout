#!/bin/sh
# Pin the guardrail files: record their SHA-256 hashes for CI and make them immutable on this machine.
#
# Install a reviewed copy first, then run THAT copy as root (never the file in the agent's checkout: the agent
# can edit it, and root would run whatever it says, Phase 1 review R7-01):
#
#   git show <reviewed-commit>:scripts/lock_guardrails.sh > /tmp/qr-lock && less /tmp/qr-lock   # read it
#   sudo install -o root -g root -m 0755 /tmp/qr-lock /usr/local/sbin/qr-lock-guardrails
#
#   sudo qr-lock-guardrails lock AGENT_USER /srv/qr/quantradar    # check AGENT_USER cannot move the checkout, lock
#   sudo qr-lock-guardrails unlock /srv/qr/quantradar             # writable again, to change a guardrail by hand
#   sudo qr-lock-guardrails status AGENT_USER /srv/qr/quantradar  # every flag, the hashes and the ancestor check
#   sh scripts/lock_guardrails.sh list                             # what lock flags (no root, changes nothing)
#
# Take the reviewed commit from a clone the agent cannot write (your git host, or a clone you own). As root the
# script executes nothing from the checkout: it hashes and flags files, and refuses to run from inside it.
#
# The Claude Code hooks are a tripwire that catches the usual ways to touch these files; the immutable flag
# (Linux `chattr +i`, macOS `chflags schg`) is the boundary, and only under one condition this script checks:
# nobody but root can change, rename or delete a flagged file or directory, or create a file in a flagged
# directory, but anyone who can write (or owns, and so can chmod) a directory ABOVE a flagged one can move it
# aside and recreate its path with other content (R6-01, R7-02). So:
#
# - the directories that lead to a guardrail are flagged too (`tests/`, `tools/`, `.claude/` and everything in
#   them that holds a guardrail), so none of them can be renamed and no file can be planted next to a guardrail
#   (a native extension `tests/__init__.*.so` would stand in for `tests/__init__.py`). While locked, add new
#   tests in a subdirectory of `tests/` (the root of `tests/` takes no new file) and unlock to add one there;
# - the checkout itself cannot be flagged (it takes new files all the time), so `lock` refuses unless AGENT_USER,
#   the OS user the agent runs as, neither owns nor can write the checkout's parent or any directory above it,
#   on the physical path (give the path without symlinks, and start Claude Code there). Put the checkout under
#   a directory owned by another user (e.g. /srv/qr owned by root, mode 755), or run the agent in a sandbox or a
#   container. Run the agent as its own user: if it runs as you, it can do whatever you can.
#
# What is locked: EVERY file under .claude/ (an existing .claude/settings.local.json included: Claude Code writes
# it when you approve a command for good, and it could set disableAllHooks), tests/_netguard.py and
# tests/__init__.py (which installs the guard from source), tools/pytest-qr-netguard/, and this script and
# scripts/check_guardrails.py. Their __pycache__ directories are emptied, recreated empty and flagged, so no
# bytecode can be planted next to a guardrail (Python runs an unchecked-hash .pyc without reading the source).
# Only .claude/worktrees/ is left out (a checkout of its own: never start a session there); a .git anywhere else
# below .claude/ or the plugin makes lock refuse (R7-06). Bytecode in a pycache prefix tree is beyond any flag
# here: the qr_netguard plugin refuses to run with a prefix, and CI is the boundary for that. While locked,
# Claude Code cannot save local settings. Commit .claude/guardrails.sha256 after locking, and turn on
# `--require-manifest` in CI in the same commit: CI (scripts/check_guardrails.py) then fails on any change.
set -eu

action="${1:-status}"
manifest=".claude/guardrails.sha256"
self_dir="$(cd "$(dirname "$0")" && pwd -P)"
self="$self_dir/$(basename "$0")"

usage() {
    echo "usage: qr-lock-guardrails lock AGENT_USER CHECKOUT | unlock CHECKOUT | status [AGENT_USER CHECKOUT] | list [CHECKOUT]" >&2
    exit 2
}

enter() { # enter CHECKOUT: cd into the checkout by its physical path, refusing a path through a symlink
    given="$1"
    [ -d "$given" ] || {
        echo "refused: $given is not a directory" >&2
        exit 2
    }
    physical="$(cd "$given" && pwd -P)"
    case "$given" in
    /*) ;;
    *)
        echo "refused: give the checkout as an absolute path (it is $physical)" >&2
        exit 2
        ;;
    esac
    if [ "${given%/}" != "$physical" ]; then
        echo "refused: $given goes through a symlink; give the physical path $physical (and start Claude Code there)" >&2
        exit 2
    fi
    [ -f "$physical/pyproject.toml" ] && [ -d "$physical/.claude" ] || {
        echo "refused: $physical is not a QuantRadar checkout (no pyproject.toml or .claude/)" >&2
        exit 2
    }
    cd "$physical"
    checkout="$physical"
}

walk() { # walk DIR TYPE: entries of TYPE below DIR (DIR included), skipping tool caches and .claude/worktrees only
    find "$1" \( -name '.*_cache' -o -path .claude/worktrees \) -prune -o -type "$2" -print
}

guarded_files() {
    {
        for f in tests/_netguard.py tests/__init__.py scripts/lock_guardrails.sh scripts/check_guardrails.py; do
            [ -f "$f" ] && echo "$f"
        done
        for dir in .claude tools/pytest-qr-netguard; do
            if [ -d "$dir" ]; then
                walk "$dir" f | grep -v -e '/__pycache__/' -e '\.pyc$' -e '/guardrails\.sha256$' || true
                walk "$dir" l
            fi
        done
    } | LC_ALL=C sort -u
}

guarded_dirs() { # the directories lock flags: every one below .claude/ and the plugin, their emptied
    # __pycache__, and the ones that lead to a guardrail (tests/, tools/), so none can be renamed (R6-01)
    {
        echo tests
        echo tests/__pycache__
        echo tools
        for dir in .claude tools/pytest-qr-netguard; do
            if [ -d "$dir" ]; then walk "$dir" d | grep -v '/__pycache__/' || true; fi
        done
        echo .claude/hooks/__pycache__
        echo tools/pytest-qr-netguard/src/qr_pytest_netguard/__pycache__
    } | LC_ALL=C sort -u
}

planted_git() { # any .git below the guardrail trees but in .claude/worktrees (R7-06)
    for dir in .claude tools/pytest-qr-netguard tests; do
        [ -d "$dir" ] && find "$dir" -path .claude/worktrees -prune -o -name .git -print
    done
    return 0
}

empty_bytecode() { # every __pycache__ next to a guardrail: removed and recreated empty (then flagged)
    for dir in .claude tools/pytest-qr-netguard; do
        [ -d "$dir" ] && find "$dir" -path .claude/worktrees -prune -o -type d -name __pycache__ -prune \
            -exec rm -rf {} +
    done
    rm -rf tests/__pycache__
    mkdir -p tests/__pycache__ .claude/hooks/__pycache__ tools/pytest-qr-netguard/src/qr_pytest_netguard/__pycache__
}

sha256() {
    if command -v sha256sum >/dev/null 2>&1; then sha256sum "$@"; else shasum -a 256 "$@"; fi
}

set_flag() { # set_flag on|off PATH...
    mode="$1"
    shift
    case "$(uname -s)" in
    Linux)
        if [ "$mode" = on ]; then chattr +i "$@"; else chattr -i "$@"; fi
        ;;
    Darwin | *BSD)
        if [ "$mode" = on ]; then chflags schg "$@"; else chflags noschg "$@"; fi
        ;;
    *)
        echo "no immutable flag on $(uname -s); only the CI manifest is in force" >&2
        return 1
        ;;
    esac
}

flagged() { # flagged PATH: does PATH carry the immutable flag?
    case "$(uname -s)" in
    Linux) lsattr -d "$1" 2>/dev/null | cut -d' ' -f1 | grep -q i ;;
    Darwin | *BSD) ls -ldO "$1" 2>/dev/null | grep -q schg ;;
    *) return 1 ;;
    esac
}

require_root() {
    if [ "$(id -u)" -ne 0 ]; then
        echo "run this as root: sudo qr-lock-guardrails $action ..." >&2
        exit 2
    fi
    case "$self" in
    "$checkout"/*)
        echo "refused: this copy of the script is inside the checkout it would lock, where the agent can edit it." >&2
        echo "Install a reviewed copy owned by root and run that (see the header of this file)." >&2
        exit 2
        ;;
    esac
}

as_user() { # as_user USER CMD...: run CMD as USER (root only)
    user="$1"
    shift
    if command -v runuser >/dev/null 2>&1; then
        runuser -u "$user" -- "$@"
    elif command -v sudo >/dev/null 2>&1; then
        sudo -n -u "$user" -- "$@"
    else
        cmd=""
        for arg in "$@"; do cmd="$cmd'$(printf '%s' "$arg" | sed "s/'/'\\\\''/g")' "; done
        su "$user" -s /bin/sh -c "$cmd"
    fi
}

writable_by() { # writable_by USER DIR: prints W or R; anything else means the check itself failed (R7-09)
    as_user "$1" sh -c 'if test -w "$1"; then echo W; else echo R; fi' sh "$2" 2>/dev/null || true
}

owner_of() {
    stat -c %u "$1" 2>/dev/null || stat -f %u "$1"
}

ancestors_safe() { # ancestors_safe USER: USER neither owns nor can write a directory above the checkout
    user="$1"
    uid="$(id -u "$user")"
    if [ "$(as_user "$user" sh -c 'echo ok' 2>/dev/null || true)" != ok ]; then
        echo "refused: cannot run a check as $user here (runuser, sudo -n or su), so its access is unknown" >&2
        return 1
    fi
    dir="$(dirname "$checkout")"
    while :; do
        if [ "$(owner_of "$dir")" = "$uid" ]; then
            echo "refused: $user owns $dir, so it could chmod it and move this checkout aside (R7-02)." >&2
            echo "Put the checkout under a directory owned by another user (e.g. /srv/qr owned by root)." >&2
            return 1
        fi
        case "$(writable_by "$user" "$dir")" in
        R) ;;
        W)
            echo "refused: $user can write $dir, so it could move this checkout aside and recreate every" >&2
            echo "guardrail path with other content. Put the checkout under a directory $user cannot write" >&2
            echo "(e.g. /srv/qr owned by root, mode 755), or run the agent in a sandbox, then lock again." >&2
            return 1
            ;;
        *)
            echo "refused: could not tell whether $user can write $dir" >&2
            return 1
            ;;
        esac
        [ "$dir" = / ] && return 0
        dir="$(dirname "$dir")"
    done
}

hashes_match() { # the files lock recorded, unchanged, and nothing guarded left out (no code from the checkout)
    [ -f "$manifest" ] || {
        echo "no manifest yet: run lock" >&2
        return 1
    }
    rc=0
    if ! sha256 -c --quiet "$manifest" >/dev/null 2>&1 && ! sha256 -c "$manifest" >/dev/null 2>&1; then
        echo "a guardrail file differs from the manifest" >&2
        rc=1
    fi
    listed="$(cut -c67- "$manifest" | LC_ALL=C sort -u)"
    for f in $(guarded_files); do
        if ! printf '%s\n' "$listed" | grep -qxF "$f"; then
            echo "not in the manifest: $f" >&2
            rc=1
        fi
    done
    return "$rc"
}

case "$action" in
lock)
    [ $# -eq 3 ] || usage
    agent="$2"
    enter "$3"
    require_root
    if [ "$agent" = root ] || ! id -u "$agent" >/dev/null 2>&1; then
        echo "refused: '$agent' must be an existing user other than root (the agent must not run as root)" >&2
        exit 2
    fi
    planted="$(planted_git)"
    if [ -n "$planted" ]; then
        echo "refused: a .git below the guardrails would take them out of the lock: $planted" >&2
        exit 3
    fi
    ancestors_safe "$agent" || exit 3
    if [ -d .claude/worktrees ]; then
        echo "note: .claude/worktrees is left unlocked (a checkout of its own: never start a session there)" >&2
    fi
    # shellcheck disable=SC2046 # locking twice: clear the flags so the manifest can be rewritten
    set_flag off $(guarded_dirs) $(guarded_files) "$manifest" 2>/dev/null || true
    empty_bytecode
    files="$(guarded_files)"
    # shellcheck disable=SC2086 # one path per line, no spaces in these names
    sha256 $files >"$manifest"
    echo "recorded $(wc -l <"$manifest" | tr -d ' ') files in $manifest"
    # shellcheck disable=SC2046
    set_flag on $files "$manifest" $(guarded_dirs)
    echo "locked $checkout for agent user $agent; commit $manifest and turn on --require-manifest in CI"
    ;;
unlock)
    [ $# -eq 2 ] || usage
    enter "$2"
    require_root
    # shellcheck disable=SC2046
    set_flag off $(guarded_dirs) $(guarded_files) "$manifest" 2>/dev/null || true
    echo "unlocked $checkout; run 'sudo qr-lock-guardrails lock AGENT_USER $checkout' after editing"
    ;;
list)
    if [ $# -ge 2 ]; then enter "$2"; else cd "$self_dir/.." && checkout="$(pwd -P)"; fi
    guarded_files
    guarded_dirs
    ;;
status)
    if [ $# -ge 3 ]; then
        agent="$2"
        enter "$3"
    elif [ $# -eq 1 ]; then
        cd "$self_dir/.." && checkout="$(pwd -P)"
        agent=""
    else
        usage
    fi
    missing=0
    total=0
    for path in $(guarded_files) $(guarded_dirs) "$manifest"; do
        [ -e "$path" ] || continue
        total=$((total + 1))
        if ! flagged "$path"; then
            missing=$((missing + 1))
            [ "$missing" -le 20 ] && echo "not immutable: $path"
        fi
    done
    echo "$((total - missing)) of $total guardrail paths carry the immutable flag"
    rc=0
    if [ -f "$manifest" ]; then
        if hashes_match; then echo "guardrail hashes: OK"; else rc=1; fi
        if [ "$missing" -gt 0 ]; then
            echo "the manifest exists but $missing paths are not immutable: run lock again (a recreated copy has no flag)" >&2
            rc=1
        fi
    else
        echo "no manifest yet: the guardrails are not locked" >&2
    fi
    planted="$(planted_git)"
    if [ -n "$planted" ]; then
        echo "a .git below the guardrails takes them out of the lock: $planted" >&2
        rc=1
    fi
    if [ -n "$agent" ]; then
        if [ "$(id -u)" -ne 0 ]; then
            echo "the ancestor check needs root (it runs a test as $agent)" >&2
            rc=1
        elif ancestors_safe "$agent"; then
            echo "ancestors: $agent can neither own nor write any directory above $checkout"
        else
            rc=1
        fi
    fi
    exit "$rc"
    ;;
*)
    usage
    ;;
esac
