# syntax=docker/dockerfile:1

# --- Stage 1: rebuild gnome-remote-desktop with the VNC backend enabled ---------
# Debian ships it RDP-only (meson option 'vnc' defaults to false).
FROM debian:trixie AS grd-build

ENV DEBIAN_FRONTEND=noninteractive

RUN sed -i 's/^Types: deb$/Types: deb deb-src/' /etc/apt/sources.list.d/debian.sources && \
    apt-get update && \
    apt-get install -y --no-install-recommends \
      build-essential devscripts dpkg-dev ca-certificates \
      libvncserver-dev && \
    apt-get build-dep -y gnome-remote-desktop

WORKDIR /build
RUN apt-get source gnome-remote-desktop && \
    cd gnome-remote-desktop-*/ && \
    : "Headless mode hard-codes 'extend' (a second, empty monitor); mirror the shell's one" && \
    sed -i 's/"vnc-screen-share-mode", GRD_RDP_SCREEN_SHARE_MODE_EXTEND,/"vnc-screen-share-mode", GRD_VNC_SCREEN_SHARE_MODE_MIRROR_PRIMARY,/' src/grd-settings-user.c && \
    grep -q 'GRD_VNC_SCREEN_SHARE_MODE_MIRROR_PRIMARY,' src/grd-settings-user.c && \
    : "Segfault when a client leaves before sending its encodings: it is already NULL here" && \
    sed -i 's/if (session_vnc->pending_framebuffer_resize \&\&$/if (session_vnc->pending_framebuffer_resize \&\& session_vnc->rfb_client \&\&/' src/grd-session-vnc.c && \
    grep -q 'pending_framebuffer_resize && session_vnc->rfb_client &&' src/grd-session-vnc.c && \
    sed -i 's/-Dfdk_aac=false \\/-Dfdk_aac=false -Dvnc=true \\/' debian/rules && \
    grep -q -- '-Dvnc=true' debian/rules && \
    DEB_BUILD_OPTIONS=nocheck dpkg-buildpackage -b -uc -us && \
    mkdir -p /out && \
    cp ../gnome-remote-desktop_*.deb /out/

# --- Stage 2: runtime ------------------------------------------------------------
FROM debian:trixie AS runtime

ENV DEBIAN_FRONTEND=noninteractive

COPY --from=grd-build /out/ /tmp/grd/
RUN apt-get update && \
    apt-get install -y --no-install-recommends \
      /tmp/grd/*.deb \
      systemd systemd-sysv libpam-systemd dbus dbus-user-session polkitd upower \
      gnome-shell gnome-session gnome-settings-daemon dconf-cli \
      nautilus gnome-text-editor gnome-console \
      firefox-esr \
      xwayland xdg-user-dirs xdg-desktop-portal-gnome xdg-desktop-portal-gtk \
      pipewire wireplumber at-spi2-core \
      libgl1-mesa-dri libegl-mesa0 \
      adwaita-icon-theme fonts-cantarell fonts-dejavu fonts-noto-color-emoji \
      python3 python3-gi gir1.2-glib-2.0 \
      python3-aiohttp python3-structlog python3-configargparse python3-pycryptodome \
      locales tzdata sudo procps && \
    rm -rf /tmp/grd /var/lib/apt/lists/*

COPY rootfs/ /
# The test page is shared with the Firefox instance (build context "testbed")
COPY --from=testbed firefox-testbed.html /usr/share/vncpxy-gnome/firefox-testbed.html

# Mask units that cannot or need not run here: tmp.mount needs CAP_SYS_ADMIN and
# colour management has no use. Do NOT mask xdg-document-portal, although it fails
# without FUSE: with it masked, xdg-desktop-portal exits and apps stop responding
RUN sed -i -e 's#/run/user/1000/vnc-drop#/srv/vnc-drop#g' -e 's#labwc + wayvnc#GNOME Shell#g' \
      /usr/share/vncpxy-gnome/firefox-testbed.html && \
    chmod 755 /usr/local/bin/entrypoint-gnome.sh /usr/local/bin/gnome-vnc-setup \
      /usr/local/bin/vncpxy-clip-agent /usr/local/bin/container-gnome-clip && \
    dconf update && \
    systemctl mask tmp.mount colord.service && \
    systemctl --global enable \
      vncpxy-gnome-session.service \
      gnome-remote-desktop-headless.service \
      vncpxy.service \
      vncpxy-gnome-clip.service \
      vncpxy-gnome-firefox.service

# The guest user is created at start with the host UID/GID (see the entrypoint).
# Never renumber an existing user with usermod: it rewrites file ownership under
# the home directory, where the host's Downloads folder is mounted.
RUN mkdir -p /home/abc /srv/vnc-drop /var/lib/systemd/linger && \
    touch /var/lib/systemd/linger/abc

ENV container=docker
STOPSIGNAL SIGRTMIN+3
EXPOSE 3000 5900
ENTRYPOINT ["/usr/local/bin/entrypoint-gnome.sh"]
