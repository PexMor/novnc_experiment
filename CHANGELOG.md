# Changelog

## Unreleased

- Stopped baking the remote mouse cursor into the Firefox VNC framebuffer so
  browser-based sessions show only the local pointer.
- Wait for a Wayland clipboard MIME type to become available before triggering
  Ctrl+V, preventing large image paste from racing the `wl-copy` holder. Image
  payloads are staged as files and offered as `text/uri-list`, matching the file
  paste format consumed by Discord, WhatsApp, and Messenger web composers.
  Supported types include PNG, JPEG, WebP, GIF, BMP, TIFF, SVG, AVIF, HEIC/HEIF,
  and ICO.
- Persist and restore Firefox tabs across Portainer image redeployments by using
  an explicit profile with session-restore preferences and a graceful stop period.
- Added mouse wheel and trackpad scrolling to the workbench, sent as standard RFB scroll buttons 4-7 (discrete steps, no smooth scrolling). Browser swipe-back and zoom are suppressed over the remote display, and the built-in test backend shows received scroll counts.
- Added a GNOME Shell Wayland testbed (`run_gnome.sh`, `docker-compose.gnome.yml`, `docker/gnome/`) with Firefox ESR on `http://127.0.0.1:3010/` and password-protected VNC on `127.0.0.1:5910`. It runs GNOME 48 under systemd without privileged mode, using a rebuilt `gnome-remote-desktop` with its VNC backend enabled.
- Added `app-gnome.toml` for optional LAN-only `cadpxy` publishing of the GNOME testbed.
- Added a Mutter D-Bus clipboard agent for the GNOME testbed (multi-MIME sync both ways, paste after file drop) and `--no-resize` for guests with a fixed desktop size.
- Changed the workbench to write remote `text/html` to the local clipboard as HTML with a plain-text fallback.
- Added `--vnc-password` / `VNCPXY_VNC_PASSWORD`: `vncpxy` authenticates to a password-protected upstream VNC server and offers the browser the "None" security type. Adds the `pycryptodome` dependency, loaded only when a password is set.
- Added `run_firefox.sh` and updated `docker-compose.firefox.yml` / `docker/firefox/` to run the Wayland Firefox container with the invoking host user's `PUID`/`PGID`, a shared host `~/Downloads` bind mount at `/config/Downloads`, and the `vncpxy` noVNC web interface built in on `http://127.0.0.1:3000/` (and `127.0.0.1:8795`).

## 0.1.0 - 2026-11-16

- Added `vncpxy` CLI with `configargparse` layered configuration (`CLI > env > ~/.config/vncpxy/config.toml > defaults`) and mandatory constant-time `--api-token` authentication.
- Added `structlog` dual-mode logging (`console` on color PTYs, `jsonl` in pipes/Docker) with `--log-format` and `--log-level`.
- Implemented custom RFB `0xFE` 12-byte framing (`!BHBII`), `VNCFileReassembler` (`Channel 0x0002`) with `OP_ACK` progress and `OP_ABORT` cleanup, `ClipboardBridge` (`Channel 0x0001`) with `wl-copy`/`xclip`/`--wayland-container` guest integration, and `PluginBroker` (`Channels 0x0010–0xFFFF`) with Unix socket IPC and built-in `0x0020` companion plugin.
- Added built-in synthetic RFB 3.8 800×600 diagnostic server and upstream TCP VNC proxy mode.
- Added `docker/firefox/` (`FROM lscr.io/linuxserver/firefox:latest`) and `docker-compose.firefox.yml` running headless `labwc` Wayland compositor + `wayvnc` + Wayland Firefox (`MOZ_ENABLE_WAYLAND=1`) with `/usr/local/bin/container-wl-copy` and `/defaults/firefox-testbed.html`.
- Added browser noVNC extension workbench (`src/vncpxy/static/`) and `app.toml` for protected `cadpxy` publishing.
