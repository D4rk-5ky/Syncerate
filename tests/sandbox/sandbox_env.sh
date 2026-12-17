#!/usr/bin/env bash
# Syncerate sandbox environment: two file-backed ZFS pools, Sanoid/Syncoid and a
# private OpenSSH server on 127.0.0.1, for end-to-end tests of the real CLI.
#
#   sudo SYNCERATE_SANDBOX_CONFIRM=yes tests/sandbox/sandbox_env.sh setup
#   sudo SYNCERATE_SANDBOX_CONFIRM=yes tests/sandbox/sandbox_env.sh teardown
#   tests/sandbox/sandbox_env.sh status
#
# Intended for a disposable VM or container. "setup" creates pools, an SSH daemon,
# a test account and a sudoers rule. Everything it creates is named and located
# so that "teardown" removes exactly that and nothing else:
#   * pools syncerate_sbx_src, syncerate_sbx_dst and syncerate_sbx_tiny, whose
#     only vdevs are image files inside $SANDBOX_DIR (other pools are never touched);
#   * sshd on 127.0.0.1:$SANDBOX_SSH_PORT with its own config, host key and PID file;
#   * the local account syncerate-sbx and /etc/sudoers.d/syncerate-sbx.
# Kernel ZFS is used when /dev/zfs exists; otherwise zfs-fuse is started.

set -euo pipefail

SANDBOX_DIR="${SYNCERATE_SANDBOX_DIR:-/var/tmp/syncerate-sandbox}"
SANDBOX_SSH_PORT="${SYNCERATE_SANDBOX_SSH_PORT:-2222}"
SANDBOX_USER="syncerate-sbx"
SUDOERS_FILE="/etc/sudoers.d/syncerate-sbx"
POOLS=(syncerate_sbx_src syncerate_sbx_dst syncerate_sbx_tiny)
PACKAGES=(zfs-fuse sanoid openssh-server openssh-client pv mbuffer lzop)

die() { echo "sandbox: $*" >&2; exit 1; }
log() { echo "sandbox: $*"; }

require_root_and_confirmation() {
    [ "$(id -u)" -eq 0 ] || die "must run as root (creates pools, sshd and a test account)"
    [ "${SYNCERATE_SANDBOX_CONFIRM:-}" = "yes" ] || die \
        "refusing to change this system; set SYNCERATE_SANDBOX_CONFIRM=yes in a disposable VM/container"
    case "$SANDBOX_DIR" in
        /|/home|/root|/etc|/usr|/var|/tmp|/var/tmp|"") die "unsafe SYNCERATE_SANDBOX_DIR: $SANDBOX_DIR" ;;
        *[[:space:]]*) die "SYNCERATE_SANDBOX_DIR must not contain whitespace (it is written into sshd_config); the project folder itself may contain spaces" ;;
    esac
}

pool_vdevs() {  # Print the file vdev paths of one pool.
    # File vdevs are always listed by absolute path; -P is not supported by zfs-fuse.
    { zpool status -P "$1" 2>/dev/null || zpool status "$1" 2>/dev/null; } | awk '$1 ~ /^\// {print $1}'
}

pool_is_ours() {  # True only when every vdev is an image file inside SANDBOX_DIR.
    local vdevs
    vdevs="$(pool_vdevs "$1")"
    [ -n "$vdevs" ] || return 1
    while read -r vdev; do
        case "$vdev" in "$SANDBOX_DIR"/images/*) ;; *) return 1 ;; esac
    done <<< "$vdevs"
}

start_zfs() {
    if [ -e /dev/zfs ]; then
        log "using kernel ZFS"
        return
    fi
    command -v zfs-fuse >/dev/null || die "no kernel ZFS and zfs-fuse is not installed (run: $0 install)"
    # A daemon that is still shutting down (e.g. right after a teardown) is
    # visible to pgrep but does not answer; wait for it to finish exiting.
    if pgrep -x zfs-fuse >/dev/null && ! zpool list >/dev/null 2>&1; then
        for _ in $(seq 1 100); do pgrep -x zfs-fuse >/dev/null || break; sleep 0.1; done
    fi
    if ! pgrep -x zfs-fuse >/dev/null; then
        mkdir -p /var/run/zfs
        nohup zfs-fuse --no-daemon >"$SANDBOX_DIR/zfs-fuse.log" 2>&1 &
        echo $! >"$SANDBOX_DIR/zfs-fuse.pid"
        for _ in $(seq 1 50); do zpool list >/dev/null 2>&1 && break; sleep 0.1; done
        log "started zfs-fuse (userspace ZFS)"
    fi
    zpool list >/dev/null 2>&1 || die "ZFS is not responding"
}

create_pool() {  # name size
    local name="$1" size="$2" image="$SANDBOX_DIR/images/$1.img"
    if zpool list "$name" >/dev/null 2>&1; then
        pool_is_ours "$name" || die "pool $name exists and is not a sandbox pool; not touching it"
        zpool destroy "$name"
    fi
    rm -f "$image"
    truncate -s "$size" "$image"
    zpool create -f -m "$SANDBOX_DIR/mnt/$name" "$name" "$image"
}

setup_ssh() {
    local s="$SANDBOX_DIR/ssh"
    mkdir -p "$s/authorized_keys" /run/sshd
    chmod 700 "$s"
    [ -f "$s/host_ed25519" ] || ssh-keygen -q -t ed25519 -N "" -f "$s/host_ed25519"
    # Client keys: plain, and passphrase-protected (passphrase stored 0600).
    [ -f "$s/id_plain" ] || ssh-keygen -q -t ed25519 -N "" -C syncerate-sandbox-plain -f "$s/id_plain"
    if [ ! -f "$s/id_encrypted" ]; then
        head -c 24 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' >"$s/encrypted_key_passphrase"
        chmod 600 "$s/encrypted_key_passphrase"
        ssh-keygen -q -t ed25519 -N "$(cat "$s/encrypted_key_passphrase")" \
            -C syncerate-sandbox-encrypted -f "$s/id_encrypted"
    fi
    cat "$s/id_plain.pub" "$s/id_encrypted.pub" >"$s/authorized_keys/root"
    : >"$s/authorized_keys/$SANDBOX_USER"   # password-only account
    cat >"$s/sshd_config" <<EOF
Port $SANDBOX_SSH_PORT
ListenAddress 127.0.0.1
HostKey $s/host_ed25519
PidFile $s/sshd.pid
AuthorizedKeysFile $s/authorized_keys/%u
PermitRootLogin prohibit-password
PasswordAuthentication yes
KbdInteractiveAuthentication no
UsePAM yes
StrictModes no
AllowUsers root $SANDBOX_USER
Subsystem sftp internal-sftp
EOF
    # Pin the host key for normal runs; tests that need the unknown-host prompt
    # use their own empty known_hosts file.
    echo "[127.0.0.1]:$SANDBOX_SSH_PORT $(cat "$s/host_ed25519.pub")" >"$s/known_hosts"
    if [ -f "$s/sshd.pid" ] && kill -0 "$(cat "$s/sshd.pid")" 2>/dev/null; then
        kill "$(cat "$s/sshd.pid")"; sleep 0.5
    fi
    /usr/sbin/sshd -f "$s/sshd_config"
    for _ in $(seq 1 50); do [ -f "$s/sshd.pid" ] && break; sleep 0.1; done
    log "sshd listening on 127.0.0.1:$SANDBOX_SSH_PORT"
}

setup_user() {
    local pw_file="$SANDBOX_DIR/ssh/sandbox_user_password"
    id "$SANDBOX_USER" >/dev/null 2>&1 || useradd --system --create-home --shell /bin/bash "$SANDBOX_USER"
    [ -f "$pw_file" ] || { head -c 24 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' >"$pw_file"; chmod 600 "$pw_file"; }
    echo "$SANDBOX_USER:$(cat "$pw_file")" | chpasswd
    # Syncoid elevates remote zfs commands with sudo for non-root users.
    echo "$SANDBOX_USER ALL=(root) NOPASSWD: $(command -v zfs), $(command -v zpool)" >"$SUDOERS_FILE"
    chmod 440 "$SUDOERS_FILE"
    visudo -cf "$SUDOERS_FILE" >/dev/null || { rm -f "$SUDOERS_FILE"; die "invalid sudoers rule"; }
}

cmd_install() {
    [ "$(id -u)" -eq 0 ] || die "install must run as root"
    DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends "${PACKAGES[@]}"
}

cmd_setup() {
    require_root_and_confirmation
    for tool in zpool zfs syncoid sanoid sshd ssh pv mbuffer; do
        command -v "$tool" >/dev/null || die "missing $tool (run: $0 install)"
    done
    mkdir -p "$SANDBOX_DIR/images" "$SANDBOX_DIR/mnt" "$SANDBOX_DIR/cases" "$SANDBOX_DIR/ssh"
    chmod 700 "$SANDBOX_DIR" "$SANDBOX_DIR/ssh"
    start_zfs
    create_pool syncerate_sbx_src 512M
    create_pool syncerate_sbx_dst 512M
    create_pool syncerate_sbx_tiny 96M
    setup_user
    setup_ssh
    echo "ready" >"$SANDBOX_DIR/READY"
    log "sandbox ready in $SANDBOX_DIR"
}

destroy_pool() {  # Force-destroy one sandbox pool, retrying while it is busy.
    local pool="$1"
    for _ in $(seq 1 20); do
        zpool destroy -f "$pool" 2>/dev/null && return 0
        sleep 0.5
    done
    return 1
}

cmd_teardown() {
    require_root_and_confirmation
    # Every step runs even if an earlier one fails; failures are reported at the end.
    local failed=0
    rm -f "$SANDBOX_DIR/READY"
    if [ -f "$SANDBOX_DIR/ssh/sshd.pid" ]; then
        kill "$(cat "$SANDBOX_DIR/ssh/sshd.pid")" 2>/dev/null || true
    fi
    for pool in "${POOLS[@]}"; do
        if zpool list "$pool" >/dev/null 2>&1; then
            if ! pool_is_ours "$pool"; then
                log "skipping non-sandbox pool $pool"
            elif ! destroy_pool "$pool"; then
                log "could not destroy pool $pool"; failed=1
            fi
        fi
    done
    # Only a zfs-fuse daemon started by setup is stopped; never one started elsewhere.
    if [ -f "$SANDBOX_DIR/zfs-fuse.pid" ]; then
        local zfs_pid
        zfs_pid="$(cat "$SANDBOX_DIR/zfs-fuse.pid")"
        if kill "$zfs_pid" 2>/dev/null; then
            # Wait until it has really exited, so an immediate new setup starts cleanly.
            for _ in $(seq 1 100); do kill -0 "$zfs_pid" 2>/dev/null || break; sleep 0.1; done
        fi
    fi
    rm -f "$SUDOERS_FILE"
    if id "$SANDBOX_USER" >/dev/null 2>&1; then
        userdel --remove "$SANDBOX_USER" 2>/dev/null || { log "could not remove user $SANDBOX_USER"; failed=1; }
    fi
    if [ "$failed" -eq 0 ]; then
        rm -rf -- "$SANDBOX_DIR"
        log "sandbox removed"
    else
        log "teardown incomplete; pool images kept in $SANDBOX_DIR so pools can be removed later"
        return 1
    fi
}

cmd_status() {
    echo "sandbox dir : $SANDBOX_DIR ($( [ -f "$SANDBOX_DIR/READY" ] && echo ready || echo not ready))"
    for pool in "${POOLS[@]}"; do
        if zpool list -H -o name,size,health "$pool" 2>/dev/null; then :; else echo "$pool: absent"; fi
    done
    if [ -f "$SANDBOX_DIR/ssh/sshd.pid" ] && kill -0 "$(cat "$SANDBOX_DIR/ssh/sshd.pid")" 2>/dev/null; then
        echo "sshd        : running on 127.0.0.1:$SANDBOX_SSH_PORT"
    else
        echo "sshd        : not running"
    fi
}

case "${1:-}" in
    install) cmd_install ;;
    setup) cmd_setup ;;
    teardown) cmd_teardown ;;
    status) cmd_status ;;
    *) echo "usage: $0 {install|setup|teardown|status}" >&2; exit 2 ;;
esac
