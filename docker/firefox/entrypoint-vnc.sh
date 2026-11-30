#!/usr/bin/env bash
set -euo pipefail

PUID="${PUID:-1000}"
PGID="${PGID:-1000}"
VNC_GEOMETRY="${VNC_GEOMETRY:-1280x800}"
STAGING_DIR="${STAGING_DIR:-/run/user/1000/vnc-drop}"

groupmod -o -g "$PGID" abc >/dev/null 2>&1 || true
usermod -o -u "$PUID" -g "$PGID" abc >/dev/null 2>&1 || true

export HOME="/config"
export XDG_RUNTIME_DIR="/config/.XDG"
export WAYLAND_DISPLAY="wayland-0"
export MOZ_ENABLE_WAYLAND=1
export XDG_SESSION_TYPE="wayland"

# Always clean stale Wayland / wayvncctl sockets in /config/.XDG volume on boot
rm -rf "$XDG_RUNTIME_DIR"
mkdir -p "$XDG_RUNTIME_DIR" "$HOME/.config/labwc" "$HOME/Downloads" "$STAGING_DIR"
chmod 700 "$XDG_RUNTIME_DIR"
if [ -f /defaults/labwc.xml ] && [ ! -f "$HOME/.config/labwc/rc.xml" ]; then
  cp /defaults/labwc.xml "$HOME/.config/labwc/rc.xml"
fi
if [ ! -f "$HOME/.config/user-dirs.dirs" ]; then
  echo 'XDG_DOWNLOAD_DIR="$HOME/Downloads"' > "$HOME/.config/user-dirs.dirs"
fi
if [ "$STAGING_DIR" != "/run/user/1000/vnc-drop" ]; then
  mkdir -p /run/user/1000
  ln -sfn "$STAGING_DIR" /run/user/1000/vnc-drop
  chown -h abc:abc /run/user/1000 /run/user/1000/vnc-drop 2>/dev/null || true
fi
chown abc:abc "$HOME" "$HOME/Downloads" "$STAGING_DIR" 2>/dev/null || true
chown -R abc:abc "$XDG_RUNTIME_DIR" "$HOME/.config" "$HOME/.cache" 2>/dev/null || true

cat <<'EOF' > /tmp/run-wayland-session.sh
#!/usr/bin/env bash
set -euo pipefail
export HOME="/config"
export XDG_RUNTIME_DIR="/config/.XDG"
export WAYLAND_DISPLAY="wayland-0"
export MOZ_ENABLE_WAYLAND=1
export WLR_BACKENDS=headless
export WLR_LIBINPUT_NO_DEVICES=1
export STAGING_DIR="${STAGING_DIR:-/run/user/$(id -u)/vnc-drop}"

labwc >/tmp/labwc.log 2>&1 &

for _ in $(seq 1 50); do
  if [ -S "$XDG_RUNTIME_DIR/wayland-0" ] && wlr-randr >/dev/null 2>&1; then
    break
  fi
  sleep 0.2
done

wlr-randr --output HEADLESS-1 --custom-mode "${VNC_GEOMETRY:-1280x800}" || true

profile_dir="$(find "$HOME/.mozilla/firefox" -mindepth 1 -maxdepth 1 -type d -name '*.default*' -print -quit 2>/dev/null || true)"
if [[ -z "$profile_dir" ]]; then
  mkdir -p "$HOME/.mozilla/firefox"
  profile_dir="$HOME/.mozilla/firefox/vncpxy"
  /usr/bin/firefox -CreateProfile "vncpxy $profile_dir" >/dev/null 2>&1 || true
fi
if [[ -d "$profile_dir" ]]; then
  cat > "$profile_dir/user.js" <<'PREFS'
user_pref("browser.startup.page", 3);
user_pref("browser.sessionstore.resume_from_crash", true);
user_pref("browser.sessionstore.max_resumed_crashes", 1);
PREFS
fi

# Start notification daemon and remote->local Wayland clipboard watcher
dunst >/tmp/dunst.log 2>&1 &
/usr/local/bin/container-wl-watch >/tmp/wl-watch.log 2>&1 &

(
  while true; do
    rm -f "$XDG_RUNTIME_DIR/wayvncctl"
    wayvnc --max-fps=30 0.0.0.0 5900 >/tmp/wayvnc.log 2>&1 || true
    sleep 0.5
  done
) &

if [ -d /opt/vncpxy/vncpxy ]; then
  (
    while true; do
      PYTHONPATH=/opt/vncpxy python3 -m vncpxy.cli \
        --host 0.0.0.0 \
        --port 3000 \
        --no-auth \
        --api-token "${VNCPXY_API_TOKEN:-vncpxy-demo-token-2026}" \
        --rfb-backend tcp \
        --vnc-target 127.0.0.1:5900 \
        --staging-dir "$STAGING_DIR" \
        --plugin-sock "$STAGING_DIR/broker.sock" >/tmp/vncpxy.log 2>&1 || true
      sleep 1
    done
  ) &
fi

echo "[firefox-vnc] wayvnc (5900) + vncpxy web UI (3000) + container-wl-watch listening"

while true; do
  /usr/bin/firefox --profile "$profile_dir" --no-remote file:///defaults/firefox-testbed.html >/tmp/firefox.log 2>&1 || true
  sleep 1
done
EOF
chmod 755 /tmp/run-wayland-session.sh

echo "[firefox-vnc] Starting headless labwc Wayland compositor (${VNC_GEOMETRY})..."
exec s6-setuidgid abc dbus-run-session -- /tmp/run-wayland-session.sh
