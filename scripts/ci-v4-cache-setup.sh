#!/bin/bash
# SPDX-License-Identifier: GPL-2.0-only
# The CI host's shared build-cache plane for xnu-runnerd's guests (idempotent: a second run changes nothing).
#
#   - Directories under --root: cache/ (shared by every slot: Cargo registry and git, SwiftPM, Homebrew, pip, uv, npm,
#     ccache) and work/gN (one per slot, its own: its sccache dir, DerivedData and Cargo targets). What one slot alone
#     writes and later runs (build outputs) is never in the export every slot can write to.
#   - NFSv4 exports: cache/ to every slot's link (192.168.(77+N).0/24), work/gN only to slot N's link, all squashed to
#     --user, from a privileged port only (no "insecure": the guest mounts with resvport). With --root not a
#     filesystem of its own, subtree_check: without it a client that makes up a file handle (the filesystem's root
#     inode's is no secret) reaches every file of that filesystem as --user. The guest mounts them with mount_nfs
#     -o vers=4 (see --emit-guest-mount).
#   - A Redis on the host as the shared backend of sccache and ccache (both speak redis://), LRU-capped, saved to disk
#     on shutdown so the cache survives the idle poweroff, with a password (redis-auth.conf, 0600), CONFIG / MODULE /
#     DEBUG / REPLICAOF off, and its systemd unit sandboxed (a job that reaches Redis cannot make it write a file
#     anywhere but its own dir). Each guest runs its own local sccache server (port 4226) that reads and writes it;
#     sccache-dist is not used (it builds on Linux only). Needs Redis 7 or later (enable-*-command).
#   - The ports (2049, Redis) answer only on lo and the xnu+ links, each link only from its own subnet (chain
#     XNU-CACHE), from a boot unit (xnu-ci-firewall.service) as well: the VM powers itself off when idle and iptables
#     rules do not survive a boot.
#   - /dev/shm checked against what the slots' RAM copy-on-write layers need (--slots x --cow-budget-gb + 1).
#   - --broker-user USER: a udev rule giving USER the channel devices, so xnu-runnerd starts xnu-broker unprivileged.
#   - --emit-env FILE: the guests' environment (xnu-runnerd --cache-env FILE); ${XNU_HOST_IP} and ${XNU_SLOT} are filled
#     in per slot by xnu-runnerd. --emit-guest-mount FILE: the guest script that mounts the cache (--cache-mount-script).
#     --emit-guest-sudoers FILE: what that script may do as root, for the golden image's /etc/sudoers.d (macOS lets no
#     user but root mount NFS): mkdir of the two mount points and mount_nfs of each slot's two exports there with the
#     script's options, every argument exact (no wildcard).
#
# Usage: ci-v4-cache-setup.sh [--dry-run] [--no-system] [--install] [--check] [--slots N] [--root DIR] [--user USER]
#          [--redis-port P] [--redis-maxmemory 8gb] [--no-redis] [--no-nfs] [--cow-budget-gb N] [--etc-dir DIR]
#          [--broker-user USER] [--persist-targets] [--emit-env FILE] [--emit-guest-mount FILE]
#          [--emit-guest-sudoers FILE]
#   --dry-run    print what would be done, write nothing
#   --no-system  write the files (under --etc-dir), run no system command (for tests)
set -euo pipefail

SLOTS=4
ROOT=/srv/xnu-ci
USER_NAME=${SUDO_USER:-$(id -un)}
REDIS_PORT=6379
REDIS_MAXMEM=8gb
REDIS=1
NFS=1
COW_BUDGET_GB=3
ETC=/etc
BROKER_USER=""
PERSIST_TARGETS=0
EMIT_ENV=""
EMIT_MOUNT=""
EMIT_SUDOERS=""
DRY=0
NOSYS=0
INSTALL=0
CHECK=0
GUEST_CACHE=/Volumes/xnu-cache
GUEST_WORK=/Volumes/xnu-work
# the guest's mount_nfs options: NFSv4 (4.0 on macOS) over TCP from a privileged port (the exports are "secure"), no
# ACLs, set-user-ID files or devices; file locks kept (XNU's NFS refuses a version 4 mount without them, and Cargo
# locks its registry); soft, so a host that went away fails a build instead of hanging it
GUEST_NFS_OPTS=vers=4,tcp,noacl,nosuid,nodev,resvport,soft,intr

usage() { sed -n '/^# Usage:/,/^set -euo/p' "$0" | sed '$d' >&2; exit 2; }
while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) DRY=1; shift;;
    --no-system) NOSYS=1; shift;;
    --install) INSTALL=1; shift;;
    --check) CHECK=1; shift;;
    --slots) SLOTS=${2:?}; shift 2;;
    --root) ROOT=${2:?}; shift 2;;
    --user) USER_NAME=${2:?}; shift 2;;
    --redis-port) REDIS_PORT=${2:?}; shift 2;;
    --redis-maxmemory) REDIS_MAXMEM=${2:?}; shift 2;;
    --no-redis) REDIS=0; shift;;
    --no-nfs) NFS=0; shift;;
    --cow-budget-gb) COW_BUDGET_GB=${2:?}; shift 2;;
    --etc-dir) ETC=${2:?}; shift 2;;
    --broker-user) BROKER_USER=${2:?}; shift 2;;
    --persist-targets) PERSIST_TARGETS=1; shift;;
    --emit-env) EMIT_ENV=${2:?}; shift 2;;
    --emit-guest-mount) EMIT_MOUNT=${2:?}; shift 2;;
    --emit-guest-sudoers) EMIT_SUDOERS=${2:?}; shift 2;;
    -h|--help) usage;;
    *) echo "ci-v4-cache-setup: unknown option: $1" >&2; usage;;
  esac
done
case "$SLOTS" in ''|*[!0-9]*) echo "ci-v4-cache-setup: --slots N" >&2; exit 2;; esac
[ "$SLOTS" -ge 1 ] && [ "$SLOTS" -le 8 ] || { echo "ci-v4-cache-setup: --slots 1..8" >&2; exit 2; }
case "$REDIS_PORT" in ''|*[!0-9]*) echo "ci-v4-cache-setup: --redis-port P" >&2; exit 2;; esac
case "$ROOT" in /*) ;; *) echo "ci-v4-cache-setup: --root must be absolute" >&2; exit 2;; esac
case "$ROOT" in *[!A-Za-z0-9_./-]*) echo "ci-v4-cache-setup: --root: letters, digits, _ . / - only (it is in exports(5))" >&2; exit 2;; esac
case "$USER_NAME" in ''|*[!A-Za-z0-9_.-]*) echo "ci-v4-cache-setup: bad --user" >&2; exit 2;; esac
[ -z "$EMIT_SUDOERS" ] || [ "$NFS" = 1 ] ||
  { echo "ci-v4-cache-setup: --emit-guest-sudoers: there is nothing to mount with --no-nfs" >&2; exit 2; }

CHANGED=0
say() { printf 'ci-v4-cache-setup: %s\n' "$*"; }
# a system command: printed under --dry-run/--no-system, run with sudo (when not root) otherwise
sys() {
  if [ "$DRY" = 1 ] || [ "$NOSYS" = 1 ]; then printf '[skip] %s\n' "$*"; return 0; fi
  if [ "$(id -u)" = 0 ]; then "$@"; else sudo -n "$@"; fi
}
# write a file only when its content differs (idempotent); $3: mode
put() {
  local path=$1 content=$2 mode=${3:-0644}
  # (one written through sudo with a private mode is compared through sudo: else every run would write it again)
  if [ -f "$path" ] && [ "$(cat "$path" 2>/dev/null || { [ "$DRY" = 0 ] && [ "$NOSYS" = 0 ] && sys cat "$path"; })" = "$content" ]; then
    say "unchanged $path"; return 0
  fi
  CHANGED=1
  if [ "$DRY" = 1 ]; then say "would write $path"; return 0; fi
  local dir; dir=$(dirname "$path")
  if [ -w "$dir" ] || { [ ! -e "$dir" ] && mkdir -p "$dir" 2>/dev/null; }; then
    # made with its mode before anything is in it (redis-auth.conf is never readable by others, not even briefly)
    (umask 077 && printf '%s\n' "$content" > "$path.tmp.$$") && chmod "$mode" "$path.tmp.$$" && mv -f "$path.tmp.$$" "$path"
  else
    sys mkdir -p "$dir"
    sys install -m "$mode" /dev/null "$path.tmp.$$"
    printf '%s\n' "$content" | sys tee "$path.tmp.$$" >/dev/null
    sys mv -f "$path.tmp.$$" "$path"
  fi
  say "wrote $path"
}
mkd() {	# a directory owned by the cache user
  local d=$1 mode=$2
  if [ -d "$d" ] && [ "$(stat -c %a "$d")" = "${mode#0}" ]; then return 0; fi
  CHANGED=1
  if [ "$DRY" = 1 ]; then say "would create $d ($mode)"; return 0; fi
  if mkdir -p "$d" 2>/dev/null && chmod "$mode" "$d" 2>/dev/null; then
    [ "$(id -un)" = "$USER_NAME" ] || sys chown "$USER_NAME:" "$d" || true
  else
    sys mkdir -p "$d"; sys chmod "$mode" "$d"; sys chown "$USER_NAME:" "$d"
  fi
}
subnet() { printf '192.168.%d.0/24' $((77 + $1)); }

# ---- /dev/shm: room for the slots' RAM copy-on-write layers ----
NEED_GB=$((SLOTS * COW_BUDGET_GB + 1))
if [ -d /dev/shm ]; then
  SHM_TOTAL_GB=$(df -B1G --output=size /dev/shm 2>/dev/null | tail -1 | tr -d ' ' || echo 0)
  SHM_FREE_GB=$(df -B1G --output=avail /dev/shm 2>/dev/null | tail -1 | tr -d ' ' || echo 0)
  if [ "${SHM_FREE_GB:-0}" -ge "$NEED_GB" ]; then
    say "/dev/shm: ${SHM_FREE_GB}G free of ${SHM_TOTAL_GB}G >= ${NEED_GB}G for $SLOTS slot(s): RAM copy-on-write (shm)"
  else
    say "/dev/shm: ${SHM_FREE_GB}G free of ${SHM_TOTAL_GB}G < ${NEED_GB}G for $SLOTS slot(s) x ${COW_BUDGET_GB}G:" \
        "xnu-runnerd falls back to reflink/disk copy-on-write (more room: mount -o remount,size=${NEED_GB}G /dev/shm," \
        "if Linux has the memory beside the carve-out)"
  fi
fi

# ---- directories ----
CACHE_DIRS="cargo cargo/registry cargo/git ccache swiftpm homebrew pip uv npm"
SLOT_DIRS="sccache derived-data cargo-target"
mkd "$ROOT" 0755
mkd "$ROOT/cache" 0775
for d in $CACHE_DIRS; do mkd "$ROOT/cache/$d" 0775; done
mkd "$ROOT/work" 0755
for ((i = 0; i < SLOTS; i++)); do
  mkd "$ROOT/work/g$i" 0700
  for d in $SLOT_DIRS; do mkd "$ROOT/work/g$i/$d" 0700; done
done
[ "$REDIS" = 1 ] && mkd "$ROOT/redis" 0750

UID_N=$(id -u "$USER_NAME" 2>/dev/null || echo 1000)
GID_N=$(id -g "$USER_NAME" 2>/dev/null || echo 1000)

# ---- NFSv4 exports ----
if [ "$NFS" = 1 ]; then
  SUBTREE=no_subtree_check
  if ! mountpoint -q "$ROOT" 2>/dev/null; then
    SUBTREE=subtree_check
    say "$ROOT is not a filesystem of its own: exported with subtree_check (a dedicated filesystem there is faster" \
        "and needs no check: mount one at $ROOT and run this again)"
  fi
  OPTS="rw,async,$SUBTREE,all_squash,anonuid=$UID_N,anongid=$GID_N,secure"
  ex="# xnu-ci cache plane (ci-v4-cache-setup.sh): the shared cache to every slot's link, each work dir to its own"
  line="$ROOT/cache"
  for ((i = 0; i < SLOTS; i++)); do line="$line $(subnet "$i")($OPTS)"; done
  ex="$ex
$line"
  for ((i = 0; i < SLOTS; i++)); do ex="$ex
$ROOT/work/g$i $(subnet "$i")($OPTS)"; done
  put "$ETC/exports.d/xnu-ci.exports" "$ex"
fi

# ---- Redis: sccache/ccache backend ----
REDIS_PASS=""
AUTH_CONF="$ETC/xnu-ci/redis-auth.conf"
if [ "$REDIS" = 1 ]; then
  # one password, made once and kept (a second run changes nothing); the guests get it in the cache env
  if [ -f "$AUTH_CONF" ] || { [ "$DRY" = 0 ] && [ "$NOSYS" = 0 ] && sys test -f "$AUTH_CONF"; }; then
    REDIS_PASS=$( (cat "$AUTH_CONF" 2>/dev/null || sys cat "$AUTH_CONF") | awk '$1 == "requirepass" {print $2; exit}')
  fi
  if [ -z "$REDIS_PASS" ]; then
    if [ "$DRY" = 1 ]; then REDIS_PASS="DRY-RUN-PASSWORD"; else REDIS_PASS=$(od -An -N24 -tx1 /dev/urandom | tr -d ' \n'); fi
  fi
  put "$AUTH_CONF" "# xnu-ci cache plane: Redis's password (the guests have it in their cache env)
requirepass $REDIS_PASS" 0600
  # Redis runs as --user and reads it (written through sudo, it is root's)
  [ "$DRY" = 1 ] || [ "$NOSYS" = 1 ] || [ "$(stat -c %U "$AUTH_CONF" 2>/dev/null)" = "$USER_NAME" ] ||
    sys chown "$USER_NAME:" "$AUTH_CONF" || true
  conf="# xnu-ci cache plane (ci-v4-cache-setup.sh): sccache and ccache's shared store
# every address (the guests' links come up after Redis): xnu-ci-firewall.service lets in only lo and the xnu+ links,
# and the password keeps out what else reaches it
bind 0.0.0.0
protected-mode no
include $AUTH_CONF
# a job can reach this: nothing that writes a file elsewhere, loads code, or makes it another server's replica
enable-protected-configs no
enable-debug-command no
enable-module-command no
rename-command CONFIG \"\"
rename-command DEBUG \"\"
rename-command MODULE \"\"
rename-command SLAVEOF \"\"
rename-command REPLICAOF \"\"
rename-command MIGRATE \"\"
port $REDIS_PORT
maxmemory $REDIS_MAXMEM
maxmemory-policy allkeys-lru
dir $ROOT/redis
dbfilename xnu-ci-cache.rdb
save 900 1 300 1000
appendonly no
daemonize no
supervised systemd"
  put "$ETC/xnu-ci/redis.conf" "$conf"
  unit="[Unit]
Description=xnu-ci cache plane: Redis for sccache/ccache
After=network.target

[Service]
User=$USER_NAME
ExecStart=/usr/bin/redis-server $ETC/xnu-ci/redis.conf
Type=notify
TimeoutStopSec=120
Restart=on-failure
# what a job that reaches Redis could make it do stays in its own dir
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
PrivateDevices=yes
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectControlGroups=yes
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX
CapabilityBoundingSet=
ReadWritePaths=$ROOT/redis

[Install]
WantedBy=multi-user.target"
  put "$ETC/systemd/system/xnu-ci-redis.service" "$unit"
fi

# ---- the channel devices for an unprivileged broker ----
# channel 1 only (xnu-exec-v1): slot N's /dev/xnu-gN-chan1 (fki's guest slots, FKI 7) and slot 0's other name,
# /dev/xnu-chan1; channel 0 (the console) stays root's
if [ -n "$BROKER_USER" ]; then
  put "$ETC/udev/rules.d/90-xnu-chan.rules" \
    "# xnu-runnerd starts xnu-broker as $BROKER_USER (ci-v4-cache-setup.sh --broker-user)
KERNEL==\"xnu-chan1\", OWNER=\"$BROKER_USER\", MODE=\"0600\"
KERNEL==\"xnu-g[0-9]*-chan1\", OWNER=\"$BROKER_USER\", MODE=\"0600\""
fi

# ---- the guests' environment ----
env_snippet() {
  cat << EOF
# xnu-ci cache plane (ci-v4-cache-setup.sh --emit-env): xnu-runnerd --cache-env this file.
# \${XNU_HOST_IP} (the slot's host address, 192.168.(77+N).1) and \${XNU_SLOT} are filled in per slot.
RUSTC_WRAPPER=sccache
SCCACHE_SERVER_PORT=4226
SCCACHE_IDLE_TIMEOUT=0
CARGO_INCREMENTAL=0
HOMEBREW_NO_AUTO_UPDATE=1
EOF
  # the paths on the host's exports only with them: without NFS nothing is mounted there, and a tool told to keep its
  # cache in /Volumes/... (root's) fails instead of using its own default
  if [ "$NFS" = 1 ]; then
    cat << EOF
XNU_CACHE_MOUNT=$GUEST_CACHE
XNU_CACHE_NFS=\${XNU_HOST_IP}:$ROOT/cache
XNU_WORK_MOUNT=$GUEST_WORK
XNU_WORK_NFS=\${XNU_HOST_IP}:$ROOT/work/g\${XNU_SLOT}
SCCACHE_DIR=$GUEST_WORK/sccache
CARGO_HOME=$GUEST_CACHE/cargo
UV_CACHE_DIR=$GUEST_CACHE/uv
PIP_CACHE_DIR=$GUEST_CACHE/pip
HOMEBREW_CACHE=$GUEST_CACHE/homebrew
npm_config_cache=$GUEST_CACHE/npm
SWIFTPM_CACHE_PATH=$GUEST_CACHE/swiftpm
XNU_DERIVED_DATA=$GUEST_WORK/derived-data
EOF
  fi
  if [ "$REDIS" = 1 ]; then
    cat << EOF
SCCACHE_REDIS_ENDPOINT=redis://\${XNU_HOST_IP}:$REDIS_PORT
SCCACHE_REDIS_PASSWORD=$REDIS_PASS
CCACHE_REMOTE_STORAGE=redis://$REDIS_PASS@\${XNU_HOST_IP}:$REDIS_PORT
EOF
    [ "$NFS" = 0 ] || echo "CCACHE_DIR=$GUEST_CACHE/ccache"
  fi
  if [ "$PERSIST_TARGETS" = 1 ] && [ "$NFS" = 1 ]; then
    echo "CARGO_TARGET_DIR=$GUEST_WORK/cargo-target"
  fi
}
guest_mount() {
  cat << 'EOF'
#!/bin/bash
# xnu-ci: mount the host's shared cache in the guest (xnu-runnerd --cache-mount-script). As root through sudo: the
# golden image needs the rules of ci-v4-cache-setup.sh --emit-guest-sudoers, which allow these commands with exactly
# these arguments. Best effort: without them the guest builds without the cache.
# The shared cache (every slot) and this slot's own work export (its sccache dir, DerivedData, Cargo targets).
set -u
EOF
  printf 'OPTS=%s\n' "$GUEST_NFS_OPTS"
  cat << 'EOF'
rc=0
one() {
  local src=$1 m=$2
  [ -n "$src" ] || return 0
  if mount | grep -q " on $m "; then return 0; fi
  sudo -n /bin/mkdir -p "$m" && sudo -n /sbin/mount_nfs -o "$OPTS" "$src" "$m"
}
one "${XNU_CACHE_NFS:-}" "${XNU_CACHE_MOUNT:-/Volumes/xnu-cache}" || rc=1
one "${XNU_WORK_NFS:-}" "${XNU_WORK_MOUNT:-/Volumes/xnu-work}" || rc=1
exit "$rc"
EOF
}
# sudoers(5) takes \ , : = ( ) ! in a command's arguments only escaped
sudoers_escape() { printf '%s' "$1" | sed 's/[\\,:=()!]/\\&/g'; }
guest_sudoers() {
  local i ip o cmds
  o=$(sudoers_escape "$GUEST_NFS_OPTS")
  cmds="/bin/mkdir -p $GUEST_CACHE, /bin/mkdir -p $GUEST_WORK"
  for ((i = 0; i < SLOTS; i++)); do
    ip=192.168.$((77 + i)).1
    cmds="$cmds, \\
  /sbin/mount_nfs -o $o $(sudoers_escape "$ip:$ROOT/cache") $GUEST_CACHE, \\
  /sbin/mount_nfs -o $o $(sudoers_escape "$ip:$ROOT/work/g$i") $GUEST_WORK"
  done
  printf '%s\n' "# xnu-ci cache plane (ci-v4-cache-setup.sh --emit-guest-sudoers): in the golden image as
# /etc/sudoers.d/xnu-ci-cache (root:wheel, mode 0440; visudo -cf checks it). The guest's user (uid 501: xnu-agentd's
# and the SSH jobs') may make the two mount points and mount a slot's two exports there with the options of the guest
# mount script (--emit-guest-mount), and nothing else: every argument is exact. Which slot's exports a guest gets is
# the host's to say (each work export answers its own slot's link only).
Cmnd_Alias XNU_CI_CACHE_MOUNT = $cmds
#501 ALL = (root) NOPASSWD: XNU_CI_CACHE_MOUNT"
}
if [ -n "$EMIT_ENV" ]; then   # (0640: it has Redis's password)
  if [ "$EMIT_ENV" = - ]; then env_snippet; else
    put "$EMIT_ENV" "$(env_snippet)" 0640
    # xnu-runnerd (--cache-env) runs as --user: written through sudo it is root's, and unreadable to it
    [ "$DRY" = 1 ] || [ "$NOSYS" = 1 ] || [ "$(stat -c %U "$EMIT_ENV" 2>/dev/null)" = "$USER_NAME" ] ||
      sys chown "$USER_NAME:" "$EMIT_ENV"
  fi
fi
if [ -n "$EMIT_MOUNT" ]; then
  if [ "$EMIT_MOUNT" = - ]; then guest_mount; else put "$EMIT_MOUNT" "$(guest_mount)" 0755; fi
fi
if [ -n "$EMIT_SUDOERS" ]; then
  if [ "$EMIT_SUDOERS" = - ]; then guest_sudoers; else put "$EMIT_SUDOERS" "$(guest_sudoers)" 0644; fi
fi

# ---- packages, services, firewall ----
if [ "$INSTALL" = 1 ]; then
  pk=""
  [ "$NFS" = 1 ] && pk="$pk nfs-kernel-server"
  [ "$REDIS" = 1 ] && pk="$pk redis-server"
  # shellcheck disable=SC2086
  [ -n "$pk" ] && sys env DEBIAN_FRONTEND=noninteractive apt-get install -y -q $pk
fi
if [ "$NFS" = 1 ]; then
  sys systemctl enable --now nfs-server
  sys exportfs -ra
fi
if [ "$REDIS" = 1 ]; then
  sys systemctl daemon-reload
  sys systemctl enable --now xnu-ci-redis
fi
if [ -n "$BROKER_USER" ]; then
  sys udevadm control --reload
  sys udevadm trigger --subsystem-match=misc
fi
ports=""
[ "$NFS" = 1 ] && ports="2049"
[ "$REDIS" = 1 ] && ports="${ports:+$ports,}$REDIS_PORT"
if [ -n "$ports" ]; then
  fw="#!/bin/bash
# SPDX-License-Identifier: GPL-2.0-only
# xnu-ci cache plane (ci-v4-cache-setup.sh): the cache ports ($ports) answer on lo, and on slot N's link xnuN only
# from slot N's subnet; nothing else. Run at every boot by xnu-ci-firewall.service (iptables rules do not survive one).
set -eu
iptables -N XNU-CACHE 2>/dev/null || true
iptables -F XNU-CACHE
iptables -A XNU-CACHE -i lo -j RETURN"
  for ((i = 0; i < SLOTS; i++)); do
    fw="$fw
iptables -A XNU-CACHE -i xnu$i -s $(subnet "$i") -j RETURN"
  done
  fw="$fw
iptables -A XNU-CACHE -j DROP"
  # a rule per port, not -m multiport: a host kernel built with what it had loaded (localmodconfig) can lack
  # xt_multiport, and then the rule, and with it the whole firewall, fails; the tcp match is always there
  for p in ${ports//,/ }; do
    fw="$fw
iptables -C INPUT -p tcp --dport $p -j XNU-CACHE 2>/dev/null || iptables -I INPUT -p tcp --dport $p -j XNU-CACHE"
  done
  put "$ETC/xnu-ci/firewall.sh" "$fw" 0755
  put "$ETC/systemd/system/xnu-ci-firewall.service" "[Unit]
Description=xnu-ci cache plane: only the guests' links reach NFS and Redis
DefaultDependencies=no
Before=network-pre.target nfs-server.service xnu-ci-redis.service
Wants=network-pre.target

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/bin/bash $ETC/xnu-ci/firewall.sh

[Install]
WantedBy=multi-user.target"
  sys systemctl daemon-reload
  sys systemctl enable xnu-ci-firewall.service
  sys bash "$ETC/xnu-ci/firewall.sh"
fi
hp=${ports//,/ }
if [ "$hp" != "2049 6379" ]; then
  say "guests reach the cache ports only with XNU_NET_HOST_PORTS=\"$hp\" where vm-net-up.sh runs (its default is 2049 6379): in /etc/xnu-runnerd.env, and exported in /etc/xnulinux.conf"
fi

if [ "$CHECK" = 1 ]; then
  bad=0
  [ -d "$ROOT/cache" ] || { say "check: no $ROOT/cache"; bad=1; }
  if [ "$NFS" = 1 ] && [ "$NOSYS" = 0 ] && [ "$DRY" = 0 ]; then
    sys exportfs -v 2>/dev/null | grep -q "$ROOT/cache" || { say "check: $ROOT/cache not exported"; bad=1; }
  fi
  if [ "$REDIS" = 1 ] && [ "$NOSYS" = 0 ] && [ "$DRY" = 0 ]; then
    if command -v redis-cli >/dev/null; then
      # (with its password: without, Redis answers NOAUTH; REDISCLI_AUTH keeps it off the command line)
      [ "$(REDISCLI_AUTH=$REDIS_PASS redis-cli -p "$REDIS_PORT" ping 2>/dev/null)" = PONG ] ||
        { say "check: Redis does not answer on $REDIS_PORT"; bad=1; }
    else
      say "check: no redis-cli"; bad=1
    fi
  fi
  [ "$bad" = 0 ] && say "check: ok"
  exit "$bad"
fi
if [ "$CHANGED" = 0 ]; then say "nothing to change"; else say "done"; fi
