#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"

export PUID="${PUID:-$(id -u)}"
export PGID="${PGID:-$(id -g)}"
# A staging directory of its own: sharing the Firefox one would clash on broker.sock
if [[ -z "${STAGING_DIR:-}" ]]; then
  if [[ -n "${XDG_RUNTIME_DIR:-}" && -d "${XDG_RUNTIME_DIR}" ]]; then
    STAGING_DIR="$XDG_RUNTIME_DIR/vnc-drop-gnome"
  elif [[ -d "/run/user/$PUID" ]]; then
    STAGING_DIR="/run/user/$PUID/vnc-drop-gnome"
  else
    STAGING_DIR="$HOME/.cache/vnc-drop-gnome"
  fi
fi
DOWNLOADS_DIR="${DOWNLOADS_DIR:-$HOME/Downloads}"

mkdir -p "$STAGING_DIR" "$DOWNLOADS_DIR"
export STAGING_DIR="$(cd -- "$STAGING_DIR" && pwd)"
export DOWNLOADS_DIR="$(cd -- "$DOWNLOADS_DIR" && pwd)"

# VNC password (8 characters at most): $VNC_PASSWORD, else generated once and kept private
if [[ -z "${VNC_PASSWORD:-}" ]]; then
  PASSWORD_FILE="${XDG_CONFIG_HOME:-$HOME/.config}/vncpxy/gnome-vnc-password"
  if [[ ! -s "$PASSWORD_FILE" ]]; then
    (
      umask 077
      mkdir -p "$(dirname -- "$PASSWORD_FILE")"
      random_chars="$(head -c 256 /dev/urandom | base64 -w0 | tr -dc 'A-Za-z0-9')"
      printf '%s\n' "${random_chars:0:8}" >"$PASSWORD_FILE"
    )
    echo "Generated a VNC password for port 5910 in $PASSWORD_FILE" >&2
  fi
  chmod 600 "$PASSWORD_FILE"
  VNC_PASSWORD="$(<"$PASSWORD_FILE")"
fi
export VNC_PASSWORD

if [[ $# -eq 0 ]]; then
  set -- up -d --build
fi

exec docker compose -f "$SCRIPT_DIR/docker-compose.gnome.yml" "$@"
