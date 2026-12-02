#!/bin/sh
# Runs Workbench as the host's user (spec 13; platform-neutral). On a native Linux engine, bind-mounted output
# roots belong to whoever provisioned Workbench, so `wb up` passes that user's uid and gid (WB_UID, WB_GID).
# Docker Desktop keeps the default, 1000. The container starts as root only to:
#   - give the state volume to that user (only the files that are not theirs yet),
#   - give that user, the same way, the folders Workbench writes in an rw root (WB_OWNED_DIRS from `wb up`: the ci
#     and toolchain pin_cache and records); a folder made on the host or by root reads as root's and refuses writes,
#   - make sure the uid has a passwd entry (OpenSSH refuses to run for a uid without one),
#   - copy the release it starts into the state volume (image/code.sh), before that volume is given to the user,
#   - keep what only Workbench may read out of a check's reach (see below),
# and then drops every privilege but those that start, and stop, a check's steps as a user of their own.
#
# A check's steps (ci.run) are a project's code. They run as a step user of a pool (WB_STEP_POOL users from
# WB_STEP_UID, default 32 from 1101, each with a group of its own of the same number), one per run (wb_core.steps), with
# the common step group (WB_STEP_GID, default 1100) as their one other group. A step user owns nothing of Workbench's:
#   - the config folder, its shared layers and the secrets are mounted under /run/wb (sdk/python/wb/compose.py), made
#     700 and Workbench's here: mounted files keep their drive's modes, so the folder above them keeps steps out.
#     /etc/wb and /run/secrets, where older code looked, are links into it, which the same folder guards;
#   - /var/lib/wb-steps (WB_STEPS_DIR) is the steps' area: the clean trees a run checks and each run's home, each the
#     run's own group's (2770), so Workbench makes them, the run's steps write in them and no other run's may enter;
#     the area and the folders above the runs' own are passed through only (0711), and the pool's locks are Workbench's;
#   - each user of the pool builds in a Gradle home of its own (WB_STEPS_GRADLE_HOME-steps/<uid>), which Gradle
#     makes everything in, since it sets the modes of what it keeps there and only an owner may; Workbench owns
#     the home itself (sticky) and what Gradle runs from it (gradle.properties, init.d), and this script leaves
#     the owners inside alone. The shared home (WB_STEPS_GRADLE_HOME) is their read-only dependency cache: the
#     common step group's, readable and never writable by steps;
#   - Workbench keeps setuid and setgid, to start a step as a step user, and kill, to stop it; the step itself
#     starts with no capabilities and no way to gain one (setpriv --no-new-privs, in the actions engine).
set -eu

# The state volume as a step may see it: /var/lib/wb is traversed (711), never listed, and every entry in it is
# Workbench's alone (go-rwx) but those a check's steps read: the release copy their tools import (releases), the rescue
# repository their Gradle resolves from (toolchain), the Store their {gradle} launcher and pins come from when it is
# under the state (store), and in cache/ the Gradle home they build with, the Python environments they run and the pin
# cache (cache/ itself 711). The private folders Workbench makes later are made here first (db, jobs, logs, vast, ci),
# so whatever the daemon writes in them afterwards, with its ordinary umask, is behind a folder steps cannot enter; an
# entry this list does not know is closed at the next start. No umask change: the allowed folders are meant to be
# readable, and the private ones are closed by their folder, not by each file's mode.
# Makes folder $1 and each missing one above it, one at a time, each given to $uid:$gid as it is made; folders that
# were there already are left as they are.
owned_path() {
  [ -e "$1" ] && return 0
  owned_path "$(dirname "$1")" || return 1
  mkdir "$1" && chown "${uid}:${gid}" "$1"
}

close_state() {
  state="$1"; owner="$2"; group="$3"
  chown "${owner}:${group}" "$state"
  chmod 711 "$state"
  for name in db jobs logs vast ci; do
    if [ ! -e "$state/$name" ]; then
      mkdir -p "$state/$name"
      chown "${owner}:${group}" "$state/$name"
    fi
  done
  for entry in "$state"/* "$state"/.[!.]*; do
    [ -e "$entry" ] && [ ! -L "$entry" ] || continue  # a link would have chmod change what it points at
    case "${entry##*/}" in
      releases|toolchain|store) ;;
      cache) chmod 711 "$entry" ;;
      *) chmod go-rwx "$entry" ;;
    esac
  done
  for entry in "$state/cache"/* "$state/cache"/.[!.]*; do
    [ -e "$entry" ] && [ ! -L "$entry" ] || continue
    case "${entry##*/}" in
      gradle|python|pins) ;;
      gradle-steps) chmod 711 "$entry" ;;  # passed through to each user's own Gradle home
      *) chmod go-rwx "$entry" ;;
    esac
  done
}

uid="${WB_UID:-1000}"
gid="${WB_GID:-1000}"
step_gid="${WB_STEP_GID:-1100}"     # the common step group: the shared Gradle home's
step_uid="${WB_STEP_UID:-1101}"     # the pool's first user: each run takes one of WB_STEP_POOL users from here
step_pool="${WB_STEP_POOL:-32}"
steps="${WB_STEPS_DIR:-/var/lib/wb-steps}"
gradle="${WB_STEPS_GRADLE_HOME:-/var/lib/wb/cache/gradle}"
private=/run/wb
. "${WB_CODE_SCRIPT:-/opt/wb/code.sh}"
if ! wb_pick_code copy; then
  exit 1
fi
if [ "$(id -u)" = "0" ]; then
  getent group "$gid" >/dev/null 2>&1 || echo "wbhost:x:${gid}:" >> /etc/group
  getent passwd "$uid" >/dev/null 2>&1 || echo "wbhost:x:${uid}:${gid}:Workbench:/home/wb:/bin/sh" >> /etc/passwd  # scrub: allow (container path)
  mkdir -p /var/lib/wb
  find /var/lib/wb \( -path "$gradle" -o -path "${gradle}-steps" \) -prune -o \( ! -uid "$uid" -o ! -gid "$gid" \) \
    -exec chown -h "${uid}:${gid}" {} + 2>/dev/null || true
  set -f; ifs="$IFS"; IFS=:
  for dir in ${WB_OWNED_DIRS:-}; do
    # Every folder made on the way is the user's too: mkdir -p would leave the ones between the root and the folder
    # root's, in the user's own root on the host (a Linux bind mount keeps owners), where they could not remove them.
    owned_path "$dir" 2>/dev/null || continue
    find "$dir" \( ! -uid "$uid" -o ! -gid "$gid" \) -exec chown -h "${uid}:${gid}" {} + 2>/dev/null || true
  done
  IFS="$ifs"; set +f
  chown "${uid}:${gid}" /home/wb 2>/dev/null || true  # scrub: allow
  # What only Workbench may read: the folder above every private mount.
  mkdir -p "$private"
  chown "${uid}:${gid}" "$private"
  chmod 700 "$private"
  [ -e /run/secrets ] || ln -s "$private/secrets" /run/secrets
  if [ -d /etc/wb ] && [ ! -L /etc/wb ] && ! grep -q " /etc/wb " /proc/mounts && [ -z "$(ls -A /etc/wb)" ]; then
    rmdir /etc/wb && ln -s "$private/config" /etc/wb
  fi
  step_args=""
  step_last=$((step_uid + step_pool - 1))
  if [ "$step_uid" -gt 0 ] && [ "$step_pool" -gt 0 ] && [ "$step_gid" != "$gid" ] && [ "$step_gid" != "0" ] \
     && { [ "$uid" -lt "$step_uid" ] || [ "$uid" -gt "$step_last" ]; } \
     && { [ "$gid" -lt "$step_uid" ] || [ "$gid" -gt "$step_last" ]; } \
     && { [ "$step_gid" -lt "$step_uid" ] || [ "$step_gid" -gt "$step_last" ]; }; then
    # The pool: one user per run, each with a group of its own of the same number. Workbench is a member of every one
    # of their groups (below), so it can make a run's folders that run's group's; no run's user is in another's.
    getent group "$step_gid" >/dev/null 2>&1 || echo "wbstep:x:${step_gid}:" >> /etc/group
    groups="$step_gid"
    n="$step_uid"
    while [ "$n" -le "$step_last" ]; do
      getent group "$n" >/dev/null 2>&1 || echo "wbstep${n}:x:${n}:" >> /etc/group
      getent passwd "$n" >/dev/null 2>&1 || echo "wbstep${n}:x:${n}:${n}:Workbench check steps:${steps}:/usr/sbin/nologin" >> /etc/passwd  # scrub: allow (container path)
      groups="${groups},${n}"
      n=$((n + 1))
    done
    # The steps' area and the folders above the runs' own: Workbench's, passed through and never listed or written by
    # steps (0711), so one run's user cannot rename or remove another run's folder; the pool's locks are Workbench's.
    mkdir -p "$steps" "$steps/trees" "$steps/homes" "$steps/jobs" "$steps/pool"
    chown "${uid}:${step_gid}" "$steps" "$steps/trees" "$steps/homes" "$steps/jobs" "$steps/pool"
    chmod 0711 "$steps" "$steps/trees" "$steps/homes" "$steps/jobs"
    chmod 0700 "$steps/pool"
    # The shared Gradle home, the steps' read-only dependency cache: the step group's, readable and setgid, never
    # writable by steps (a step builds in a home of its own), and what Gradle runs stays Workbench's. Its parent (the state's cache folder) is made
    # Workbench's first: on a new state volume mkdir -p would leave it root's, and Workbench could make nothing else
    # there (its Python environments).
    parent="$(dirname "$gradle")"
    if [ ! -d "$parent" ]; then
      mkdir -p "$parent"
      chown "${uid}:${gid}" "$parent"
    fi
    mkdir -p "$gradle"
    chown "${uid}:${step_gid}" "$gradle"
    chmod 2755 "$gradle"
    find "$gradle" -mindepth 1 \( -path "$gradle/init.d" -o -path "$gradle/gradle.properties" \) -prune -o \
      ! -gid "$step_gid" -exec chgrp -h "$step_gid" {} + 2>/dev/null || true
    find "$gradle" -mindepth 1 \( -path "$gradle/init.d" -o -path "$gradle/gradle.properties" \) -prune -o \
      -type d \( ! -perm -2050 -o -perm -020 \) -exec chmod g+rxs,g-w {} + 2>/dev/null || true
    find "$gradle" -mindepth 1 \( -path "$gradle/init.d" -o -path "$gradle/gradle.properties" \) -prune -o \
      -type f \( ! -perm -040 -o -perm -020 \) -exec chmod g+r,g-w {} + 2>/dev/null || true
    for kept in "$gradle/init.d" "$gradle/gradle.properties"; do
      [ -e "$kept" ] && chown -R "${uid}:${gid}" "$kept" && chmod -R go-w "$kept"
    done
    close_state /var/lib/wb "$uid" "$gid"
    # WB_STEP_UID names the pool's first user too, for a release from before the pool, which runs every step as it.
    step_args="WB_STEP_UIDS=${step_uid}-${step_last} WB_STEP_UID=${step_uid} WB_STEP_GID=${step_gid} WB_STEPS_DIR=${steps}"
    exec setpriv --reuid="$uid" --regid="$gid" --groups="$groups" \
      --inh-caps=-all,+setuid,+setgid,+kill --ambient-caps=-all,+setuid,+setgid,+kill \
      --bounding-set=-all,+setuid,+setgid,+kill \
      env HOME=/home/wb $step_args "$@"  # scrub: allow
  fi
  exec setpriv --reuid="$uid" --regid="$gid" --clear-groups --inh-caps=-all env HOME=/home/wb "$@"  # scrub: allow
fi
exec "$@"
