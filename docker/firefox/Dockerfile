# syntax=docker/dockerfile:1
FROM lscr.io/linuxserver/firefox:latest

ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update && \
    apt-get install -y --no-install-recommends \
      wayvnc \
      python3-aiohttp \
      python3-structlog \
      python3-configargparse && \
    apt-get clean && \
    rm -rf /var/lib/apt/lists/*

COPY firefox-testbed.html /defaults/firefox-testbed.html
COPY container-wl-copy /usr/local/bin/container-wl-copy
COPY container-wl-watch /usr/local/bin/container-wl-watch
COPY entrypoint-vnc.sh /usr/local/bin/entrypoint-vnc.sh

RUN chmod 755 \
      /usr/local/bin/container-wl-copy \
      /usr/local/bin/container-wl-watch \
      /usr/local/bin/entrypoint-vnc.sh

EXPOSE 3000 5900

ENTRYPOINT ["/usr/local/bin/entrypoint-vnc.sh"]
