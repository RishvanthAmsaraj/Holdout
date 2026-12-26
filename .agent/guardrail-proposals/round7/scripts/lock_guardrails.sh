#!/bin/sh
# Pin the guardrail files: record their SHA-256 hashes for CI and make them immutable on this machine.
#
# A human runs only a reviewed copy of this script, never the one in the agent's checkout, and runs nothing else
# from that checkout either: the agent can edit every file in it, its .venv (whose .pth files run when any of its
# Python starts) and its .git (whose config and hooks run with git), Phase 1 review R7-01, R8-01, R8-03. Do every
# step below in a fresh login session (`sudo -k` first), from a clone you own, never from the agent's checkout:
#
#   d="$(mktemp -d)"   # private (mode 700): no other user can create, replace or rewrite a file in it
#   git -C ~/qr-review show <reviewed-commit>:scripts/lock_guardrails.sh >"$d/qr-lock" && less "$d/qr-lock"
#   sudo install -o root -g root -m 0755 "$d/qr-lock" /usr/local/sbin/qr-lock-guardrails
#   sha256sum /usr/local/sbin/qr-lock-guardrails "$d/qr-lock"   # the same hash twice: root's copy is what you read
#
#   sudo usermod --expiredate 1 AGENT_USER               # no cron or at job, and no login, starts a process of the
#                                                         # agent's user mid-run (or: crontab -r -u AGENT_USER, atrm
#                                                         # its jobs, loginctl disable-linger AGENT_USER; and no
#                                                         # system service may run as it)
#   sudo pkill -KILL -u AGENT_USER                       # lock refuses while AGENT_USER runs anything
#   sudo pkill -KILL -U AGENT_USER                       # ... a setuid program it started included
#   sudo qr-lock-guardrails lock AGENT_USER /srv/qr/quantradar
#   cp /srv/qr/quantradar/.claude/guardrails.sha256 ~/qr-review/.claude/
#   (cd ~/qr-review && python3 -I scripts/check_guardrails.py)   # YOUR copy: OK means the locked files are the
#                                                         # reviewed commit's, byte for byte; commit the manifest there
#   sudo usermod --expiredate '' AGENT_USER              # only after your check says OK
#   sudo qr-lock-guardrails status AGENT_USER /srv/qr/quantradar  # flags, hashes, settings and the ancestor check
#   qr-lock-guardrails list /srv/qr/quantradar           # what lock flags (no root needed, changes nothing)
#   sudo qr-lock-guardrails unlock /srv/qr/quantradar    # writable again, to change a guardrail by hand
#
# usermod, loginctl and runuser are Linux's. On macOS and the BSDs, disable the account and its launchd, cron and at
# jobs with the system's own tools, and use `sudo -u AGENT_USER` for runuser; this procedure has been tried on Linux
# only (R10-05). Either way your own check, at the end, is what proves the lock.
#
# The installed copy refuses to run as root from inside the checkout (a symlink to it included) or from a place
# anyone but root could change. As root it executes nothing from the checkout: it hashes and flags files, and runs
# the few file operations below the checkout (emptying the bytecode caches, creating the empty manifest, removing
# it when a lock is abandoned) as AGENT_USER, and it refuses a guarded file that is a symlink or has a second name
# (a hard link), so nothing planted there can turn a root write or flag against the system (R9-04).
#
# The Claude Code hooks are a tripwire that catches the usual ways to touch these files; the immutable flag
# (Linux `chattr +i`, macOS `chflags schg`) is the boundary, and only under one condition this script checks:
# nobody but root can change, rename or delete a flagged file or directory, or create a file in a flagged
# directory, but anyone who can write (or owns, and so can chmod) a directory ABOVE a flagged one can move it
# aside and recreate its path with other content (R6-01, R7-02). So:
#
# - the directories that lead to a guardrail are flagged too (`tests/`, `tools/`, `scripts/`, `.claude/` and
#   everything in them that holds a guardrail), so none of them can be renamed and no file can be planted next to
#   a guardrail (a native extension `tests/__init__.*.so` would stand in for `tests/__init__.py`). While locked,
#   the root of `tests/` and `scripts/` take no new file: add tests in a subdirectory of `tests/`, and unlock to
#   add a script;
# - the checkout itself cannot be flagged (it takes new files all the time), so `lock` refuses unless AGENT_USER,
#   the OS user the agent runs as, neither owns nor can write the checkout's parent or any directory above it,
#   on the physical path (give the path without symlinks, and start Claude Code there). Put the checkout under
#   a directory owned by another user (e.g. /srv/qr owned by root, mode 755), or run the agent in a sandbox or a
#   container. Run the agent as its own user: if it runs as you, it can do whatever you can.
#
# What is locked: EVERY file and directory under .claude/ and tools/pytest-qr-netguard/, tests/_netguard.py and
# tests/__init__.py (which installs the guard from source), and this script and scripts/check_guardrails.py.
# Their __pycache__ directories are emptied, recreated empty and flagged, so no bytecode can be planted next to a
# guardrail (Python runs an unchecked-hash .pyc without reading the source). Only .claude/worktrees/ is left out
# (a checkout of its own: never start a session there). Bytecode in a pycache prefix tree is beyond any flag here:
# the qr_netguard plugin refuses to run with a prefix, and CI is the boundary for that.
#
# lock refuses, and changes nothing, while any of these holds: AGENT_USER runs a process (it could swap a path
# while root works on it); .claude/settings.local.json exists (git ignores it, so no review or CI ever sees it,
# and it can set disableAllHooks: read it, carry what you want into settings.json through a reviewed commit, delete
# it); a settings file mentions disableAllHooks; a .git sits below the guardrails (R7-06); or a guardrail path is a
# symlink, a special file or a file with a second name, or has whitespace or a glob character in its name (R8-08,
# R9-04). It then flags every directory, parents first, then every file, and only then checks what it froze and
# hashes it, so what it records is what is locked. While locked, Claude Code cannot save local settings.
#
# It checks that AGENT_USER runs nothing before it starts and again once everything is frozen, and gives up (taking
# off every flag it set) if a process of that user appeared in between (R9-03). A process that started and ended in
# between is beyond any check here: what lock records is what it froze, not necessarily what you reviewed. Only
# your own check_guardrails.py, run in your clone against the manifest, shows that; status cannot.
#
# If status fails: do NOT run lock again (it pins whatever is there now). Something changed a guardrail or a flag:
# stop AGENT_USER's processes, unlock, compare every guarded file with the reviewed commit from your own clone,
# and restore them from it AS AGENT_USER, never as yourself or as root, whom a link planted in the checkout would
# lead elsewhere (R9-11), and without the agent's .git:
#   git -C ~/qr-review archive <reviewed-commit> -- PATHS | sudo runuser -u AGENT_USER -- tar -x -C /srv/qr/quantradar
# (runuser works while the account is expired; elsewhere than Linux, sudo -u AGENT_USER). Lock again only when your
# copy of check_guardrails.py says OK (SECURITY.md).
set -eu
set -f # no pathname expansion: every list below holds literal names, one per line (R8-08)
nl='
'
IFS="$nl"

action="${1:-status}"
manifest=".claude/guardrails.sha256"
frozen=""
resolve() { # resolve PATH: PATH with every symlink followed (R8-03: a link to the checkout's copy is that copy)
    readlink -f -- "$1" 2>/dev/null || realpath -- "$1" 2>/dev/null
}
self="$(resolve "$0" || true)"
if [ -n "$self" ]; then self_dir="$(dirname "$self")"; else self_dir="$(cd "$(dirname "$0")" && pwd -P)"; fi

usage() {
    echo "usage: qr-lock-guardrails lock AGENT_USER CHECKOUT | unlock CHECKOUT | status [[AGENT_USER] CHECKOUT] | list [CHECKOUT]" >&2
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

walk() { # walk DIR TYPE: entries of TYPE below DIR (DIR included), all but .claude/worktrees (a checkout of its own)
    find "$1" -path .claude/worktrees -prune -o -type "$2" -print
}

guarded_files() { # every file lock flags and hashes (a guarded path that is not a plain file is refused first)
    {
        for f in tests/_netguard.py tests/__init__.py scripts/lock_guardrails.sh scripts/check_guardrails.py; do
            if [ -e "$f" ] || [ -L "$f" ]; then echo "$f"; fi
        done
        for dir in .claude tools/pytest-qr-netguard; do
            if [ -d "$dir" ]; then
                walk "$dir" f | grep -v -e '/__pycache__/' -e '^\.claude/guardrails\.sha256$' || true
            fi
        done
    } | LC_ALL=C sort -u
}

guarded_dirs() { # the directories lock flags: every one below .claude/ and the plugin, their emptied __pycache__,
    # and the ones that lead to a guardrail (tests/, tools/, scripts/), so none can be renamed (R6-01, R8-03)
    {
        printf '%s\n' tests tests/__pycache__ tools scripts scripts/__pycache__ .claude/hooks/__pycache__ \
            tools/pytest-qr-netguard/src/qr_pytest_netguard/__pycache__
        for dir in .claude tools/pytest-qr-netguard; do
            if [ -d "$dir" ]; then walk "$dir" d | grep -v '/__pycache__/' || true; fi
        done
    } | LC_ALL=C sort -u
}

planted_git() { # any .git below the guardrail trees but in .claude/worktrees (R7-06)
    for dir in .claude tools/pytest-qr-netguard tests scripts; do
        if [ -d "$dir" ]; then find "$dir" -path .claude/worktrees -prune -o -name .git -print; fi
    done
}

unsafe_entries() { # what root must not touch: a guardrail path that is a symlink or a special file, or a name a
    # one-per-line list cannot carry or a shell could expand (R8-08)
    for f in tests/_netguard.py tests/__init__.py scripts/lock_guardrails.sh scripts/check_guardrails.py; do
        if [ -L "$f" ] || { [ -e "$f" ] && [ ! -f "$f" ]; } || { [ -f "$f" ] && [ "$(links_of "$f")" != 1 ]; }; then
            echo "$f"
        fi
    done
    for d in .claude tests tools scripts tools/pytest-qr-netguard; do
        if [ -L "$d" ] || { [ -e "$d" ] && [ ! -d "$d" ]; }; then echo "$d"; fi
    done
    for dir in .claude tools/pytest-qr-netguard; do
        if [ -d "$dir" ] && [ ! -L "$dir" ]; then
            find "$dir" -path .claude/worktrees -prune -o ! -type f ! -type d -print
            # a second name: the flag goes on the inode, which may be a file outside the checkout (R9-04)
            find "$dir" -path .claude/worktrees -prune -o -type f -links +1 -print
            find "$dir" -path .claude/worktrees -prune -o -name '*[[:space:]*?[\\]*' -print
        fi
    done
}

settings_problems() { # local settings no review sees, and hooks switched off (R8-09)
    if [ -e .claude/settings.local.json ] || [ -L .claude/settings.local.json ]; then
        echo ".claude/settings.local.json exists: git ignores it, so no review or CI sees it, and it can set" \
            "disableAllHooks (carry what you want into settings.json through a reviewed commit, then delete it)"
    fi
    for f in .claude/settings.json .claude/settings.local.json; do
        if [ -f "$f" ] && [ ! -L "$f" ] && grep -q disableAllHooks "$f"; then
            echo "$f mentions disableAllHooks"
        fi
    done
}

sha256() {
    if command -v sha256sum >/dev/null 2>&1; then sha256sum "$@"; else shasum -a 256 "$@"; fi
}

set_flag() { # set_flag on|off PATH: one path, never through a final symlink (chattr refuses one, chflags -h
    # changes the link itself)
    case "$(uname -s)" in
    Linux)
        if [ "$1" = on ]; then chattr +i "$2"; else chattr -i "$2"; fi
        ;;
    Darwin | *BSD)
        if [ "$1" = on ]; then chflags -h schg "$2"; else chflags -h noschg "$2"; fi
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
    Darwin | *BSD) # the flag names alone, comma-separated (ls -lO also prints the name and owner, and the BSDs
        # spell its option -o), R9-09
        case ",$(stat -f %Sf "$1" 2>/dev/null)," in *,schg,*) return 0 ;; *) return 1 ;; esac
        ;;
    *) return 1 ;;
    esac
}

through_link() { # through_link PATH: is PATH, or a directory on the way to it, a symlink?
    rest="$1"
    p=""
    while [ -n "$rest" ]; do
        part="${rest%%/*}"
        if [ "$part" = "$rest" ]; then rest=""; else rest="${rest#*/}"; fi
        p="${p:+$p/}$part"
        if [ -L "$p" ]; then return 0; fi
    done
    return 1
}

freeze() { # freeze PATH...: flag each in order (parents first, so a path's parents are frozen before it is
    # flagged), stopping at the first failure; $frozen holds what was flagged, newest first, for thaw
    for p in "$@"; do
        set_flag on "$p" || return 1
        frozen="$p$nl$frozen"
    done
}

thaw() { # thaw: take off the flags freeze set, children first (their parents stay frozen until then)
    for p in $frozen; do set_flag off "$p" 2>/dev/null || true; done
    frozen=""
}

unflag_all() { # every flag on a guarded path, children before parents, never through a symlink or a second name
    for p in $(printf '%s\n' "$manifest" $(guarded_files) $(guarded_dirs) | LC_ALL=C sort -r -u); do
        if [ -e "$p" ] && ! through_link "$p"; then
            if [ -f "$p" ] && [ "$(links_of "$p")" != 1 ]; then
                echo "left flagged: $p has a second name (a hard link), so it may be a file outside the checkout" >&2
                continue
            fi
            set_flag off "$p" 2>/dev/null || true
        fi
    done
}

owner_of() {
    stat -c %u "$1" 2>/dev/null || stat -f %u "$1"
}

links_of() {
    stat -c %h "$1" 2>/dev/null || stat -f %l "$1"
}

perm_has() { # perm_has PATH BITS: does PATH's mode have every bit in BITS (octal)? (find -perm is POSIX)
    [ -n "$(find "$1" -prune -perm "-$2" -print 2>/dev/null)" ]
}

trusted_copy() { # this script and every directory above it belong to root, and nobody else can change them (a
    # sticky directory such as /tmp keeps others from replacing what root put in it) (R8-01, R8-03)
    if [ -z "$self" ]; then
        echo "refused: cannot resolve this script's own path (no readlink -f or realpath here)" >&2
        return 1
    fi
    p="$self"
    while :; do
        if [ "$(owner_of "$p")" != 0 ]; then
            echo "refused: $p belongs to uid $(owner_of "$p"), not root, so that user could replace this script" >&2
            return 1
        fi
        if { perm_has "$p" 0020 || perm_has "$p" 0002; } && { [ "$p" = "$self" ] || ! perm_has "$p" 1000; }; then
            echo "refused: others can write $p, so they could replace this script" >&2
            return 1
        fi
        [ "$p" = / ] && return 0
        p="$(dirname "$p")"
    done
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
    trusted_copy || exit 2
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

agent_idle() { # agent_idle USER [WAIT]: USER runs no process, so nothing can swap a path while root works on it.
    # WAIT seconds let processes killed just before go (each lingers as a zombie until its parent reaps it). Once
    # lock has begun, any process of USER, a zombie included, is one that ran meanwhile: no wait then (R9-03).
    uid="$(id -u "$1")"
    if ! command -v pgrep >/dev/null 2>&1; then
        echo "refused: no pgrep here, so lock cannot tell whether $1 is running anything" >&2
        return 1
    fi
    tries="${2:-0}"
    while :; do
        running=""
        # by effective user, then by real user: a setuid program USER started runs as another one (R10-04)
        for by in -u -U; do
            some="$(pgrep -l "$by" "$uid" 2>/dev/null)" && rc=0 || rc=$?
            case "$rc" in
            0) running="$running$some " ;;
            1) ;;
            *)
                echo "refused: pgrep could not tell whether $1 is running anything" >&2
                return 1
                ;;
            esac
        done
        if [ -z "$running" ]; then return 0; fi
        if [ "$tries" -le 0 ]; then break; fi
        tries=$((tries - 1))
        sleep 1
    done
    echo "refused: $1 is running processes; stop them first (sudo pkill -KILL -u $1; sudo pkill -KILL -U $1):" >&2
    printf '%s\n' "$running" | head -5 >&2
    return 1
}

prepare_as_agent() { # as AGENT_USER: empty every __pycache__ next to a guardrail, recreate the four lock flags
    # empty, and create an empty manifest for root to fill once everything around it is frozen
    as_user "$1" sh -eu -c '
        cd "$1"
        for dir in .claude tools/pytest-qr-netguard; do
            if [ -d "$dir" ]; then
                find "$dir" -path .claude/worktrees -prune -o -type d -name __pycache__ -prune -exec rm -rf {} +
            fi
        done
        rm -rf tests/__pycache__ scripts/__pycache__
        mkdir -p tests/__pycache__ scripts/__pycache__ .claude/hooks/__pycache__ \
            tools/pytest-qr-netguard/src/qr_pytest_netguard/__pycache__
        rm -f "$2"
        : >"$2"
    ' sh "$checkout" "$manifest"
}

frozen_as_listed() { # frozen_as_listed DIRS FILES: once frozen, everything is what lock listed, and nothing new
    rc=0
    for d in $1; do
        if [ -L "$d" ] || [ ! -d "$d" ] || ! flagged "$d"; then
            echo "not a flagged directory: $d" >&2
            rc=1
        fi
    done
    for f in $2; do
        if [ -L "$f" ] || [ ! -f "$f" ] || [ "$(links_of "$f")" != 1 ] || ! flagged "$f"; then
            echo "not a flagged plain file with one name: $f" >&2
            rc=1
        fi
    done
    if [ "$(guarded_dirs)" != "$1" ] || [ "$(guarded_files)" != "$2" ]; then
        echo "the guarded files or directories changed while lock ran" >&2
        rc=1
    fi
    for d in tests/__pycache__ scripts/__pycache__ .claude/hooks/__pycache__ \
        tools/pytest-qr-netguard/src/qr_pytest_netguard/__pycache__; do
        if [ -n "$(ls -A "$d" 2>/dev/null)" ]; then
            echo "not empty: $d" >&2
            rc=1
        fi
    done
    found="$(
        unsafe_entries
        planted_git
        settings_problems
    )"
    if [ -n "$found" ]; then
        printf 'appeared while lock ran: %s\n' $found >&2
        rc=1
    fi
    if [ -L "$manifest" ] || [ ! -f "$manifest" ] || [ "$(links_of "$manifest")" != 1 ]; then
        echo "$manifest is not a plain file with one name" >&2
        rc=1
    fi
    return "$rc"
}

hashes_match() { # the files lock recorded, unchanged, and nothing guarded left out (no code from the checkout)
    [ -f "$manifest" ] && [ ! -L "$manifest" ] || {
        echo "no manifest yet: run lock" >&2
        return 1
    }
    rc=0
    listed="$(cut -c67- "$manifest" | LC_ALL=C sort -u)"
    for f in $listed; do # read nothing the manifest names that is not a plain file in the checkout
        case "$f" in
        /* | ../* | */../* | *[[:space:]*?[\\]*)
            echo "the manifest names a path outside the checkout or an odd name: $f" >&2
            return 1
            ;;
        esac
        if through_link "$f" || { [ -e "$f" ] && [ ! -f "$f" ]; }; then
            echo "not a plain file: $f" >&2
            return 1
        fi
    done
    if ! sha256 -c --quiet "$manifest" >/dev/null 2>&1 && ! sha256 -c "$manifest" >/dev/null 2>&1; then
        echo "a guardrail file differs from the manifest" >&2
        rc=1
    fi
    for f in $(guarded_files); do
        if ! printf '%s\n' "$listed" | grep -qxF "$f"; then
            echo "not in the manifest: $f" >&2
            rc=1
        fi
    done
    return "$rc"
}

abandon() { # abandon MESSAGE: take off every flag this run set, remove the manifest it began (as the agent, like
    # every write below the checkout), and refuse: nothing stays pinned, and status says so (R9-08)
    echo "refused: $1" >&2
    thaw
    as_user "$agent" rm -f "$checkout/$manifest" 2>/dev/null || true
    echo "nothing is locked. Stop every process of the agent's user and look at the checkout before you try again." >&2
    exit 3
}

case "$action" in
lock)
    [ $# -eq 3 ] || usage
    agent="$2"
    enter "$3"
    require_root
    if [ "$agent" = root ] || ! id -u "$agent" >/dev/null 2>&1 || [ "$(id -u "$agent")" = 0 ]; then
        echo "refused: '$agent' must be an existing user other than root (the agent must not run as root)" >&2
        exit 2
    fi
    agent_idle "$agent" 3 || exit 3
    found="$(unsafe_entries)"
    if [ -n "$found" ]; then
        echo "refused: root would follow or misread these (a symlink, a special file, a file with a second name" >&2
        echo "(a hard link: it may be a file outside the checkout), or whitespace or a glob character in a name):" >&2
        printf '  %s\n' $found >&2
        exit 3
    fi
    found="$(planted_git)"
    if [ -n "$found" ]; then
        printf 'refused: a .git below the guardrails would take them out of the lock: %s\n' $found >&2
        exit 3
    fi
    found="$(settings_problems)"
    if [ -n "$found" ]; then
        printf 'refused: %s\n' $found >&2
        exit 3
    fi
    ancestors_safe "$agent" || exit 3
    if [ -d .claude/worktrees ]; then
        echo "note: .claude/worktrees is left unlocked (a checkout of its own: never start a session there)" >&2
    fi
    unflag_all # locking twice: the manifest and the caches are rewritten
    prepare_as_agent "$agent" || {
        echo "refused: could not empty the bytecode caches or create $manifest as $agent (a root-owned file in" >&2
        echo "them? remove it, then lock again). Nothing is locked." >&2
        exit 3
    }
    dirs="$(guarded_dirs)"
    files="$(guarded_files)"
    # Frozen from here on: nothing below a flagged directory can be renamed, replaced or added, so what is checked
    # and hashed next is what stays locked.
    freeze $dirs || abandon "could not flag every directory (one is a symlink, missing, or the flag is refused)"
    # No name can be added to a frozen directory: a file with one name now is no other file's second name when
    # its flag is set next (R9-04).
    for f in $files; do
        if [ -L "$f" ] || [ ! -f "$f" ] || [ "$(links_of "$f")" != 1 ]; then
            abandon "$f is not a plain file with one name (a hard link may lead outside the checkout)"
        fi
    done
    freeze $files || abandon "could not flag every file"
    frozen_as_listed "$dirs" "$files" || abandon "the checkout changed while lock ran"
    # Anything of the agent's running now ran before the freeze, and could have changed a file (R9-03).
    agent_idle "$agent" || abandon "$agent started a process while lock ran (a cron or at job, a service?)"
    tmp="$(mktemp -d)"
    trap 'rm -rf "$tmp"' EXIT
    # shellcheck disable=SC2086 # one path per line (IFS is a newline and globbing is off)
    sha256 $files >"$tmp/manifest" || abandon "could not hash the guardrail files"
    cat "$tmp/manifest" >"$manifest" # a plain file with one name, in a frozen directory: no link to follow
    freeze "$manifest" || abandon "could not flag $manifest"
    cmp -s "$tmp/manifest" "$manifest" || abandon "$manifest changed after root wrote it"
    echo "recorded $(wc -l <"$manifest" | tr -d ' ') files in $manifest"
    echo "locked $checkout for agent user $agent: this records what is frozen, not that it is what you reviewed."
    echo "Check that from your own clone: copy $manifest there and run python3 -I scripts/check_guardrails.py (OK"
    echo "means these are the reviewed files), then commit the manifest there and turn on --require-manifest in CI"
    ;;
unlock)
    [ $# -eq 2 ] || usage
    enter "$2"
    require_root
    unflag_all
    echo "unlocked $checkout; run 'sudo qr-lock-guardrails lock AGENT_USER $checkout' after editing"
    ;;
list)
    if [ $# -ge 2 ]; then enter "$2"; else cd "$self_dir/.." && checkout="$(pwd -P)"; fi
    guarded_files
    guarded_dirs
    ;;
status)
    agent=""
    case $# in
    1) cd "$self_dir/.." && checkout="$(pwd -P)" ;;
    2) enter "$2" ;;
    3)
        agent="$2"
        enter "$3"
        ;;
    *) usage ;;
    esac
    rc=0
    unsafe="$(unsafe_entries)"
    if [ -n "$unsafe" ]; then
        printf 'a symlink, a special file, a second name (hard link) or an odd name on a guardrail path: %s\n' \
            $unsafe >&2
        rc=1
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
    if [ -f "$manifest" ] || [ -L "$manifest" ]; then
        if [ -z "$unsafe" ] && hashes_match; then
            echo "guardrail hashes: OK (the files are what lock froze; only your own check, in your clone, shows"
            echo "that this is the reviewed content)"
        else
            rc=1
        fi
        if [ "$missing" -gt 0 ]; then
            echo "the manifest exists but $missing paths are not immutable" >&2
            rc=1
        fi
        if [ "$rc" -ne 0 ]; then
            echo "investigate: do NOT run lock again (it would pin what is there now). Stop the agent's processes," >&2
            echo "unlock, compare every guarded file with the reviewed commit from your own clone, and restore it" >&2
            echo "from there as the agent's user, never as yourself or root (SECURITY.md, 'If status fails')" >&2
        fi
    else
        echo "no manifest yet: the guardrails are not locked" >&2
    fi
    found="$(settings_problems)"
    if [ -n "$found" ]; then
        printf '%s\n' $found >&2
        rc=1
    fi
    found="$(planted_git)"
    if [ -n "$found" ]; then
        printf 'a .git below the guardrails takes them out of the lock: %s\n' $found >&2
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
