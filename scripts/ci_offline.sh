#!/bin/sh
# Run one CI command offline, in a sandbox that leaves nothing behind (Phase 1 review R3-02, R7-13, R8-02, R9-01,
# R10-01, R10-02). Run as root, from the checkout:
#
#   sudo --preserve-env=UV_PROJECT_ENVIRONMENT,... /bin/sh scripts/ci_offline.sh [--project] STEP_USER COMMAND [ARGS...]
#
# It enters new network, mount, PID, IPC and UTS namespaces, sets the sandbox up as root, drops every privilege,
# proves from inside that the sandbox holds (scripts/assert_offline.py), and only then runs COMMAND.
#
# - Network: only loopback.
# - Files: every mount of the host is read-only for the step, whatever its permissions (scripts/ci_sandbox.py). The
#   step may write only here, in memory, gone when it ends: /run, /home, /tmp, /var/tmp and /dev/shm. Mounting over
#   them also hides what the host keeps there: the runner's home (its files, its credentials, the scripts of later
#   steps) and the sockets of its daemons (D-Bus, systemd, systemd-resolved, Docker, snapd would reach the network
#   on the step's behalf). The step works on a copy of the checkout (without .venv) in a home of its own.
# - The environment ($UV_PROJECT_ENVIRONMENT and its parent directory: the locked third-party packages, uv) is
#   read-only as well, so no step can change what a later step runs. With --project, the step gets a private
#   writable layer over it (an overlay, gone when the step ends) and the project and the test guard are installed
#   there first, offline: their build runs the change's own build configuration.
# - Processes: the step sees none outside its namespace, and every process it starts ends with it.
# - Privileges: the step runs as STEP_USER, a throwaway user (never root nor the runner's own), with no groups, no
#   capabilities and no_new_privs, so no setuid program gives any back.
# - Its variables: a fixed PATH (the environment, uv, the system) and the few named in "keep" below. Nothing else of
#   the runner's environment: no token, no file command (GITHUB_ENV and the like).
set -eu
PATH=/usr/sbin:/usr/bin:/sbin:/bin # root runs only the system's own programs, never one from the runner's PATH
export PATH

if [ "${1:-}" != --inside ]; then
    # Every socket the host's processes listen on by path, wherever it is: the proof tries each from inside.
    QR_HOST_SOCKETS="$(sed -n 's|^[^/]* \(/.*\)$|\1|p' /proc/net/unix | sort -u)"
    QR_HOST_MNT="$(readlink /proc/self/ns/mnt)"
    export QR_HOST_SOCKETS QR_HOST_MNT
    exec unshare --net --mount --pid --fork --kill-child --mount-proc --ipc --uts -- /bin/sh "$0" --inside "$@"
fi
shift

project=""
if [ "${1:-}" = --project ]; then
    project=1
    shift
fi
user="$1"
shift
uid="$(id -u "$user")"
gid="$(id -g "$user")"
if [ "$uid" -eq 0 ]; then
    echo "ci_offline: the step user must not be root" >&2
    exit 2
fi
if [ -n "${SUDO_UID:-}" ] && [ "$uid" = "$SUDO_UID" ]; then
    echo "ci_offline: the step user must not be the runner's own user: make one at Install" >&2
    exit 2
fi
environment=""
if [ -n "${UV_PROJECT_ENVIRONMENT:-}" ]; then environment="$(dirname "$UV_PROJECT_ENVIRONMENT")"; fi
if [ -n "$project" ] && [ -z "$environment" ]; then
    echo "ci_offline: --project needs UV_PROJECT_ENVIRONMENT" >&2
    exit 2
fi

cd "$(pwd -P)" # a handle on the checkout: the mounts below may hide its path
/usr/bin/python3 -I -S scripts/ci_sandbox.py
mount -t tmpfs -o mode=0755,nosuid,nodev,noexec tmpfs /run
if [ -d /var/run ] && [ ! -L /var/run ]; then mount -t tmpfs -o mode=0755,nosuid,nodev,noexec tmpfs /var/run; fi
mount -t tmpfs -o mode=0755,nosuid,nodev tmpfs /home
for dir in /tmp /var/tmp /dev/shm; do
    if [ -d "$dir" ] && [ ! -L "$dir" ]; then mount -t tmpfs -o mode=1777,nosuid,nodev tmpfs "$dir"; fi
done
overlay=""
if [ -n "$project" ]; then
    overlay="$environment"
    mkdir -m 0700 /run/qr-layer
    mount -t tmpfs -o mode=0700,nosuid,nodev tmpfs /run/qr-layer
    mkdir /run/qr-layer/upper /run/qr-layer/work
    chown --reference="$environment" /run/qr-layer/upper
    chmod --reference="$environment" /run/qr-layer/upper
    layers="lowerdir=$environment,upperdir=/run/qr-layer/upper,workdir=/run/qr-layer/work"
    mount -t overlay -o "nosuid,nodev,$layers" overlay "$environment"
fi
home=/home/qr-step
mkdir -p "$home/checkout"
find . -mindepth 1 -maxdepth 1 ! -name .venv -exec cp -a {} "$home/checkout"/ \;
chown -hR "$uid:$gid" "$home"
cd "$home/checkout"

# shellcheck disable=SC2016 # expanded by the step's own shell
run='/usr/bin/python3 -I -S scripts/assert_offline.py || exit 1'
if [ -n "$project" ]; then
    run="$run
uv sync --quiet --offline --locked --no-build-isolation --extra all || exit 1"
fi
# The step's first process stays (no exec), to reap what the command leaves behind.
run="$run"'
"$@"
exit $?'
set -- /bin/sh -c "$run" ci-step "$@"
keep="UV_PROJECT_ENVIRONMENT UV_CACHE_DIR UV_PYTHON UV_PYTHON_INSTALL_DIR UV_NO_CONFIG BASE_REF GUARDRAIL_ARGS"
for var in $keep QR_HOST_SOCKETS SUDO_UID; do
    eval "value=\${$var-}"
    if [ -n "$value" ] || [ "$var" = QR_HOST_SOCKETS ]; then set -- "$var=$value" "$@"; fi
done
path=/usr/bin:/bin
if [ -n "$environment" ]; then path="$UV_PROJECT_ENVIRONMENT/bin:$environment/bin:$path"; fi
exec setpriv --reuid="$uid" --regid="$gid" --clear-groups --no-new-privs --inh-caps=-all --bounding-set=-all -- \
    /usr/bin/env -i "PATH=$path" "HOME=$home" "USER=$user" "LOGNAME=$user" LANG=C.UTF-8 CI=true "QR_LAYER=$overlay" "$@"
