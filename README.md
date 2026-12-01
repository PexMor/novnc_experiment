# vncpxy — noVNC RFB `0xFE` Extension Proxy & Verification Workbench

`vncpxy` is a uv-managed Python WebSocket sidecar proxy and browser-based noVNC verification workbench demonstrating custom RFB protocol extensions (`MessageType = 0xFE`) for:

1. **Chunked File Drag-and-Drop (`AppChannelID = 0x0002`)**
   - HTML5 `dragenter`/`dragover`/`dragleave`/`drop` canvas capture with visual hover overlay.
   - 64 KiB chunked streaming (`OP_INIT = 0x01`, `OP_DATA_CHUNK = 0x02`, `OP_EOF = 0x03`).
   - Real-time server `OP_ACK (0x05)` progress tracking (`BytesWritten`) and bidirectional `OP_ABORT (0x04)` cancellation & partial-file cleanup.
   - Automatic staging directory storage + guest Wayland (`wl-copy --type text/uri-list`) / X11 (`xclip`) / container (`docker-wl-copy`) selection injection (`file://<abspath>`).
2. **Arbitrary MIME Clipboard Synchronization (`AppChannelID = 0x0001`)**
   - Bidirectional clipboard transport supporting `text/plain`, `text/html`, `image/png`, and `text/uri-list`.
3. **Generalized Dynamic App Plugin Bus (`AppChannelID = 0x0010–0xFFFF`)**
   - Client-side `VNCPluginManager` (`registerPlugin`, `sendToPlugin`, `onMessage`) paired with server-side `PluginBroker`.
   - Includes a built-in `0x0020` Echo/Telemetry companion plugin and a Unix domain socket IPC server (`--plugin-sock`) so external Python, Rust, or C++ companion binaries can attach dynamically.

## Scrolling

Mouse wheel and two-finger trackpad scrolling over the remote display are sent to the VNC server as standard RFB scroll buttons (4/5 vertical, 6/7 horizontal), so no extension or guest helper is needed.

- RFB only has discrete scroll steps: the remote reacts as to a mouse wheel. There is no pixel-smooth scrolling and no remote touchpad gesture.
- One step is sent per 50 px scrolled, at most 8 per direction for each browser event. A mouse wheel notch usually gives two steps.
- The direction is what your browser reports, so your system setting (such as macOS natural scrolling) applies.
- Over the remote display the browser does not scroll, swipe back or zoom. Trackpad pinch is ignored; Control+scroll is forwarded while the remote display has keyboard focus (click it once). The tools drawer scrolls locally.
- The VNC server decides which scroll buttons it honours and how far a step scrolls. Measured with Firefox in the testbeds (one step is a press and release of the button):

| Testbed VNC server | Up / down | Left / right | Per step |
| :--- | :--- | :--- | :--- |
| `wayvnc` 0.9.1 (Firefox) | yes | yes | one scroll notch: about 138 px vertical, 60 px horizontal |
| GNOME Remote Desktop 48 (GNOME) | yes | yes | **two** notches, one on press and one on release: about 228 px vertical, 120 px horizontal |

## Wire Frame Layout (`MessageType = 0xFE`)

All custom frames use a unified 12-byte big-endian header (`!BHBII`):

| Byte Offset | Field | Type | Description |
| :--- | :--- | :--- | :--- |
| `0` | `MessageType` | `UInt8` | `0xFE` (Custom Extension) |
| `1–2` | `AppChannelID` | `UInt16` | `0x0001` = Clipboard, `0x0002` = File Transfer, `0x0010–0xFFFF` = Dynamic Plugins |
| `3` | `Opcode` | `UInt8` | `0x00` = Register, `0x01` = Init/Event, `0x02` = Data Chunk, `0x03` = EOF, `0x04` = Abort, `0x05` = ACK |
| `4–7` | `StreamID` | `UInt32` | Unique transfer/request identifier |
| `8–11` | `PayloadLength` | `UInt32` | Byte length of payload |
| `12+` | `Payload` | `Byte[]` | Structured metadata, JSON event, or binary chunk |

## Quick Start with Real Firefox Wayland Container (`linuxserver/docker-firefox`)

```bash
# Build and start the headless Wayland (labwc + wayvnc + vncpxy web UI + Firefox) container
# with your host UID/GID and shared ~/Downloads:
./run_firefox.sh

# Open in browser:
#   http://127.0.0.1:3000/
```

### Synology NAS / Portainer

The GitHub Actions workflow publishes the Firefox image from the
`racinmat/novnc_experiment` fork to
`ghcr.io/racinmat/novnc_experiment-firefox:latest`. The source and application are
baked into the image; Portainer only pulls and runs it.

1. Ensure the package is public, or configure Portainer with registry
   credentials that can read GHCR.
2. Create `/volume1/docker/vnc-proxy/{config,staging,downloads}` on the NAS and
   give the configured `PUID` / `PGID` ownership.
3. Deploy the `vnc-proxy.compose.yaml` stack from the `home-setup` repository.
4. In the Cloudflare Tunnel, add a public hostname whose origin URL is
   `http://127.0.0.1:3001`.
5. Protect that hostname with a Cloudflare Access application. The workbench
   intentionally has no authentication and gives a viewer control of Firefox
   and the mounted Downloads directory.

Both published ports bind to the NAS loopback interface. Host-networked
`cloudflared` can reach port 3001, while clients on the LAN cannot reach it
directly. Port 5900 remains available to host-network tooling only.

Useful checks on the NAS:

```bash
docker ps --filter name=vnc-proxy-firefox
docker logs --tail=100 vnc-proxy-firefox
curl --fail http://127.0.0.1:3001/
```

If GHCR reports `denied` or `manifest unknown`, verify the package visibility
and make sure the image publishing workflow has completed successfully.

## Quick Start with a Full GNOME Shell Wayland Desktop

A second testbed with a real GNOME 48 desktop (headless GNOME Shell on Wayland, Files, Text Editor, Console, Firefox ESR). LinuxServer has no GNOME image, so this one is built here from Debian trixie. It can run next to the Firefox instance.

```bash
./run_gnome.sh            # build and start (same as: ./run_gnome.sh up -d --build)
./run_gnome.sh logs -f    # any docker compose command works
./run_gnome.sh down       # stops the GNOME instance only

# Open in browser (GNOME starts in the Activities overview):
#   http://127.0.0.1:3010/
```

The first build takes several minutes: it rebuilds GNOME Remote Desktop from source.

| Port (localhost only) | Purpose |
| :--- | :--- |
| `127.0.0.1:3010` | `vncpxy` web workbench, **no authentication** |
| `127.0.0.1:5910` | VNC for external viewers, password required |

| Variable | Default | Meaning |
| :--- | :--- | :--- |
| `VNC_PASSWORD` | generated once, kept in `~/.config/vncpxy/gnome-vnc-password` (0600) | 1-8 characters from `A-Z a-z 0-9 . _ @ % + = : , -` |
| `VNC_GEOMETRY` | `1280x800` | desktop size, fixed until the container is re-created |
| `DOWNLOADS_DIR` | `~/Downloads` | shared with the guest's `~/Downloads` |
| `STAGING_DIR` | `$XDG_RUNTIME_DIR/vnc-drop-gnome` | dropped files; seen as `/srv/vnc-drop` in the guest |
| `PUID` / `PGID` | your user | owner of the guest desktop and the files it writes |
| `TZ` | `Etc/UTC` | guest time zone |

**Publishing with `cadpxy` (optional).** `cadpxy publish app-gnome.toml` serves the workbench at `/vncpxy-gnome/`; `cadpxy unpublish vncpxy-gnome` removes it.

> **Warning:** port 3010 has no authentication. Anyone who can reach the published URL controls the guest desktop, including its terminal, and can read and write the shared folders.

The file sets `external = "lan-tls"` so that the app is not routed to every default prefix, which may include an internet tunnel. Change it to a prefix name from `cadpxy status` on your host. `external` is routing, not access control. Only one viewer can be connected at a time.

**Clipboard and file drop.** GNOME has no `wl-copy`/`wtype` support, so a guest agent (`vncpxy-clip-agent`) uses Mutter's D-Bus interfaces.

- Text, HTML and PNG sync both ways. Of a guest copy offering several formats, one is forwarded: PNG, else HTML, else text.
- As in the Firefox instance, clipboard content sent from the workbench is followed by Ctrl+V in the focused guest window.
- A dropped file is staged, put on the guest clipboard as a file list and pasted: with a Files window focused, a copy lands in that folder.
- It also appears in Downloads as a link into the staging directory; an existing file is never replaced (the link gets a ` (1)` suffix). With the default staging directory the link works on the host too, while that directory exists (`$XDG_RUNTIME_DIR` is cleared at logout). With a `STAGING_DIR` outside `$XDG_RUNTIME_DIR` it only works in the guest.
- Running next to the Firefox instance, staging folders and clipboards stay separate, but `~/Downloads` is shared by default, so the link for a file dropped in one instance also appears in the other, where it may not open. The Firefox instance replaces a same-named Downloads entry when you drop a file there; the GNOME instance never does.
- Resize requests get HTTP 501; set `VNC_GEOMETRY` instead.
- The first start of an app can take about 20 seconds with software rendering.

Debug the agent with `docker exec vncpxy-gnome journalctl _SYSTEMD_USER_UNIT=vncpxy-gnome-clip.service`.

**Container privileges.** The guest runs systemd, so unlike the Firefox container it uses a private cgroup namespace with `security_opt: writable-cgroups=true` (needs Docker 28 or newer) and tmpfs on `/run`. It uses no privileged mode, added capabilities or devices, and no GPU: rendering is in software. Inside the guest, the sandbox options of `polkit` and `upower` are switched off because they would need `CAP_SYS_ADMIN`.

**Limits.** This is a localhost test instance, not a hardened remote desktop: anyone with a local account on the host can control it through port 3010, and the guest user can read the shared folders. There is no runtime resize, audio or GPU acceleration, and the guest home (other than Downloads) is lost when the container is re-created. The document portal fails for lack of FUSE (`xdg-document-portal.service`), which is expected and leaves the guest user manager `degraded`. Only one VNC viewer can be connected at a time, counting the workbench.

**Rebuild notes.** `docker/gnome/Dockerfile` rebuilds Debian's `gnome-remote-desktop` with `-Dvnc=true` (Debian ships RDP only) and two patches: headless mode otherwise streams a second, empty monitor instead of the desktop, and the VNC server segfaults when a client leaves mid-handshake. The build stops if any edit no longer applies. The base is pinned to trixie (GNOME 48); newer GNOME releases are reported to drop VNC. `./run_gnome.sh build --no-cache` picks up Debian updates.

Because GNOME only offers password-protected VNC, `vncpxy` logs in upstream itself (`--vnc-password` / `VNCPXY_VNC_PASSWORD`) and offers the browser an unprotected handshake.

## Running Tests

```bash
uv run pytest
```
