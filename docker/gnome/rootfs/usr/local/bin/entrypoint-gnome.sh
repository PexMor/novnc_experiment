#!/usr/bin/env bash
# Prepare the guest user and its settings, then hand PID 1 to systemd.
set -euo pipefail

PUID="${PUID:-1000}"
PGID="${PGID:-1000}"
VNC_GEOMETRY="${VNC_GEOMETRY:-1280x800}"
VNC_PASSWORD="${VNC_PASSWORD:-}"
TZ="${TZ:-Etc/UTC}"
ENV_FILE=/etc/vncpxy-gnome.env
HOST_STAGING_DIR="${HOST_STAGING_DIR:-}"
# Only used to make Downloads links resolve on the host; drop paths we cannot quote
[[ "$HOST_STAGING_DIR" =~ ^/[A-Za-z0-9._/-]*$ ]] || HOST_STAGING_DIR=""

die() { echo "[gnome-vnc] error: $*" >&2; exit 1; }

[[ "$PUID" =~ ^[1-9][0-9]*$ ]] || die "PUID must be a non-root numeric user id, got '$PUID'"
[[ "$PGID" =~ ^[1-9][0-9]*$ ]] || die "PGID must be a non-root numeric group id, got '$PGID'"
[[ "$VNC_GEOMETRY" =~ ^[0-9]{3,4}x[0-9]{3,4}$ ]] || die "VNC_GEOMETRY must look like 1280x800"
# VNC authentication uses at most 8 characters; the safe set keeps the env file unambiguous
[[ "$VNC_PASSWORD" =~ ^[A-Za-z0-9._@%+=:,-]{1,8}$ ]] ||
  die "VNC_PASSWORD must be 1-8 characters from A-Z a-z 0-9 . _ @ % + = : , -"

# Create (never renumber) the guest user; -o tolerates ids already used by the image
if ! id abc >/dev/null 2>&1; then
  groupadd -o -g "$PGID" abc
  useradd -o -u "$PUID" -g "$PGID" -M -d /home/abc -s /bin/bash abc
fi

# Non-recursive on purpose: bind mounts below the home must keep their ownership
chown abc:abc /home/abc
for skel_file in /etc/skel/.[!.]*; do
  target="/home/abc/$(basename "$skel_file")"
  [[ -e "$target" ]] || install -o abc -g abc -m 0644 "$skel_file" "$target"
done
chown abc:abc /srv/vnc-drop 2>/dev/null || true

if [[ -f "/usr/share/zoneinfo/$TZ" ]]; then
  ln -sfn "/usr/share/zoneinfo/$TZ" /etc/localtime
fi

# PID 1's environment does not reach systemd user units, so pass settings by file
(
  umask 077
  cat > "$ENV_FILE" <<SETTINGS
VNC_GEOMETRY=$VNC_GEOMETRY
VNC_PASSWORD=$VNC_PASSWORD
VNCPXY_VNC_PASSWORD=$VNC_PASSWORD
VNCPXY_API_TOKEN=${VNCPXY_API_TOKEN:-vncpxy-demo-token-2026}
STAGING_DIR=/srv/vnc-drop
HOST_STAGING_DIR=$HOST_STAGING_DIR
LANG=C.UTF-8
SETTINGS
)
chown abc:abc "$ENV_FILE"

echo "[gnome-vnc] starting systemd (GNOME ${VNC_GEOMETRY}, uid ${PUID}, gid ${PGID})"
exec /sbin/init
