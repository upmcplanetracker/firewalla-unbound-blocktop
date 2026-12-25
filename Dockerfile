# syntax=docker/dockerfile:1.7
# blocktop: htop-style dashboard of what Unbound on Firewalla blocks.
# Runs as 1000:1000 with a read-only rootfs. Pin PYTHON_IMAGE to a digest in releases
# (Dependabot keeps it current): python:3.13-slim-trixie@sha256:<digest>

# ---------------------------------------------------------------- build ----
FROM python:3.15-slim-trixie@sha256:614f36057c9e5cc2d5e0f537d9e6986170e27bc010d05aefe969ab3e11da9f5f AS build
ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONDONTWRITEBYTECODE=1
WORKDIR /src
COPY requirements.txt ./
# venv without pip: the runtime image ships no package installer.
RUN python -m venv --without-pip /opt/venv \
 && python -m pip --python /opt/venv/bin/python install \
      --require-hashes --no-deps --only-binary=:all: -r requirements.txt
COPY blocktop /app/blocktop
RUN /opt/venv/bin/python -m compileall -q /app /opt/venv \
 && printf '#!/bin/sh\nexec /opt/venv/bin/python -m blocktop "$@"\n' > /app/blocktop.sh \
 && chmod 0755 /app/blocktop.sh

# -------------------------------------------------------------- runtime ----
FROM python:3.15-slim-trixie@sha256:614f36057c9e5cc2d5e0f537d9e6986170e27bc010d05aefe969ab3e11da9f5f
LABEL org.opencontainers.image.title="blocktop" \
      org.opencontainers.image.description="htop-style TUI of what Unbound on Firewalla blocks" \
      org.opencontainers.image.source="https://github.com/upmcplanetracker/firewalla-unbound-blocktop" \
      org.opencontainers.image.licenses="MIT"

# openssh-client, and tini as PID 1 (see ENTRYPOINT); /data pre-owned by 1000:1000 so no root
# step at runtime.
# ssh refuses to run without a passwd entry for the current UID, so create one.
# APT_REFRESH: CI passes a per-run value so a cached layer can't ship stale Debian packages.
ARG APT_REFRESH=none
RUN echo "apt refresh: ${APT_REFRESH}" \
 && apt-get update \
 && apt-get upgrade -y --no-install-recommends \
 && apt-get install -y --no-install-recommends openssh-client tini \
 && rm -rf /var/lib/apt/lists/* \
 && python -m pip uninstall -y -q pip \
 && groupadd --gid 1000 blocktop \
 && useradd --uid 1000 --gid 1000 --no-create-home --home-dir /tmp \
      --shell /usr/sbin/nologin blocktop \
 && mkdir -p /data/logs /data/db \
 && chown -R 1000:1000 /data \
 && chmod 0750 /data /data/logs /data/db

COPY --from=build /opt/venv /opt/venv
COPY --from=build /app/blocktop /app/blocktop
COPY --from=build /app/blocktop.sh /usr/local/bin/blocktop

# Build identity, shown in the startup summary (late, so it never busts the layer cache).
ARG BUILD_REF=unknown
ARG BUILD_SHA=unknown
ENV BLOCKTOP_BUILD_REF=$BUILD_REF \
    BLOCKTOP_BUILD_SHA=$BUILD_SHA

ENV PATH=/opt/venv/bin:$PATH \
    PYTHONPATH=/app \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    HOME=/tmp \
    TERM=xterm-256color \
    COLORTERM=truecolor

USER 1000:1000
WORKDIR /data
VOLUME ["/data/logs", "/data/db"]
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
  CMD ["blocktop", "healthcheck"]
# ssh leaves a process for reusing its connection, which PID 1 inherits. tini cleans it up when it
# ends; blocktop as PID 1 left a zombie per connection. -s: also when the container already has an
# init (RunInit=true, --init).
ENTRYPOINT ["/usr/bin/tini", "-s", "--", "blocktop"]
CMD ["supervise"]
