#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"

export PUID="${PUID:-$(id -u)}"
export PGID="${PGID:-$(id -g)}"
if [[ -z "${STAGING_DIR:-}" ]]; then
  if [[ -n "${XDG_RUNTIME_DIR:-}" && -d "${XDG_RUNTIME_DIR}" ]]; then
    STAGING_DIR="$XDG_RUNTIME_DIR/vnc-drop"
  elif [[ -d "/run/user/$PUID" ]]; then
    STAGING_DIR="/run/user/$PUID/vnc-drop"
  else
    STAGING_DIR="$HOME/.cache/vnc-drop"
  fi
fi
DOWNLOADS_DIR="${DOWNLOADS_DIR:-$HOME/Downloads}"

mkdir -p "$STAGING_DIR" "$DOWNLOADS_DIR"
export STAGING_DIR="$(cd -- "$STAGING_DIR" && pwd)"
export DOWNLOADS_DIR="$(cd -- "$DOWNLOADS_DIR" && pwd)"

if [[ $# -eq 0 ]]; then
  set -- up -d --build
fi

exec docker compose -f "$SCRIPT_DIR/docker-compose.firefox.yml" "$@"
