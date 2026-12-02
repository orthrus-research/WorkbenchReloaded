# syntax=docker/dockerfile:1.7
# Workbench Reloaded: wb-core (spec 13). Built from a checkout or release root: `wb build`, wb deploy when the image's
# inputs changed (wb.compose.image_inputs), or docker build -f image/Dockerfile -t wb-core:dev .
# Every input is pinned: the base by digest, apt by a snapshot.ubuntu.com instant (image/pins.toml, compiled into
# image/apt-image.txt and image/tools.lock by `python image/pins.py lock`), each JDK by SHA-256 per platform
# (image/jdks.lock, resolved from image/jdks.toml by `python image/pins.py refresh`).

ARG BASE=ubuntu:26.04@sha256:d66b366dac61b575bee2aef07e9c26e8070096fbe84a3d4d3eb0da069b5d76db
ARG APT_SNAPSHOT=20261120T000000Z

FROM ${BASE} AS jdks
ARG APT_SNAPSHOT
# BuildKit sets TARGETARCH (amd64, arm64); without it, the build machine's own architecture.
ARG TARGETARCH
# snapshot.ubuntu.com is HTTPS only, so the trust store comes first, from the live archive; every package
# after it is read from the pinned snapshot.
RUN apt-get update -qq \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends ca-certificates >/dev/null \
 && echo "APT::Snapshot \"${APT_SNAPSHOT}\";" > /etc/apt/apt.conf.d/50wb-snapshot \
 && apt-get update -qq \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends wget >/dev/null \
 && rm -rf /var/lib/apt/lists/*
COPY image/jdks.lock /tmp/jdks.lock
RUN set -eu; mkdir -p /opt/jdk; \
    case "${TARGETARCH:-$(dpkg --print-architecture)}" in \
      amd64) platform=linux-x64 ;; arm64) platform=linux-aarch64 ;; \
      *) echo "no JDK platform for architecture ${TARGETARCH:-$(dpkg --print-architecture)}" >&2; exit 1 ;; \
    esac; \
    grep -q "^[^#][^ ]* $platform " /tmp/jdks.lock || { echo "image/jdks.lock has no $platform build" >&2; exit 1; }; \
    grep -v '^#' /tmp/jdks.lock | while read -r key lock_platform vendor version sha url release; do \
      [ -n "$key" ] && [ "$lock_platform" = "$platform" ] || continue; \
      wget -q -O "/tmp/jdk-$key.tar.gz" "$url"; \
      echo "$sha  /tmp/jdk-$key.tar.gz" | sha256sum -c - >/dev/null; \
      mkdir -p "/opt/jdk/$key"; \
      tar -xzf "/tmp/jdk-$key.tar.gz" -C "/opt/jdk/$key" --strip-components=1; \
      rm "/tmp/jdk-$key.tar.gz"; \
      rm -rf "/opt/jdk/$key/lib/src.zip" "/opt/jdk/$key/src.zip" "/opt/jdk/$key/demo" "/opt/jdk/$key/sample"; \
      echo "jdk $key ($vendor $version, $platform): $("/opt/jdk/$key/bin/java" -version 2>&1 | head -1)"; \
    done

# Optional tools (image/pins.toml [tool.*], compiled into image/tools.lock): only those TOOLS names, each checked by
# its SHA-256 and its programs linked into /opt/tools/bin. `wb build` fills TOOLS from the machine's
# [core.image] tools; without it, /opt/tools/bin is empty.
FROM ${BASE} AS tools
ARG APT_SNAPSHOT
ARG TOOLS=""
COPY image/tools.lock /tmp/tools.lock
RUN set -eu; mkdir -p /opt/tools/bin; \
    if [ -z "$TOOLS" ]; then exit 0; fi; \
    apt-get update -qq; \
    DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends ca-certificates >/dev/null; \
    echo "APT::Snapshot \"${APT_SNAPSHOT}\";" > /etc/apt/apt.conf.d/50wb-snapshot; \
    apt-get update -qq; \
    DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends wget xz-utils >/dev/null; \
    for name in $(echo "$TOOLS" | tr ',' ' '); do \
      line=$(grep -v '^#' /tmp/tools.lock | awk -v n="$name" '$1 == n'); \
      if [ -z "$line" ]; then echo "no tool $name in image/tools.lock" >&2; exit 1; fi; \
      set -- $line; \
      wget -q -O /tmp/tool.archive "$3"; \
      echo "$2  /tmp/tool.archive" | sha256sum -c - >/dev/null; \
      mkdir -p "/opt/tools/$name"; \
      tar -xf /tmp/tool.archive -C "/opt/tools/$name" --strip-components=1; \
      rm /tmp/tool.archive; \
      for folder in $(echo "$4" | tr ',' ' '); do \
        for program in "/opt/tools/$name/$folder"/*; do \
          if [ -f "$program" ] && [ -x "$program" ]; then ln -sf "$program" /opt/tools/bin/; fi; \
        done; \
      done; \
      echo "tool $name: $(ls /opt/tools/bin | tr '\n' ' ')"; \
    done; \
    rm -rf /var/lib/apt/lists/*

FROM ${BASE}
ARG APT_SNAPSHOT
LABEL org.opencontainers.image.title="wb-core" \
      org.opencontainers.image.description="Workbench Reloaded daemon"
COPY image/apt-image.txt /tmp/apt-image.txt
RUN apt-get update -qq \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends ca-certificates >/dev/null \
 && dpkg-query -W ca-certificates \
 && echo "APT::Snapshot \"${APT_SNAPSHOT}\";" > /etc/apt/apt.conf.d/50wb-snapshot \
 && apt-get update -qq \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends \
      $(grep -v '^#' /tmp/apt-image.txt | tr '\n' ' ') >/dev/null \
 && rm -rf /var/lib/apt/lists/* /tmp/apt-image.txt
COPY --from=jdks /opt/jdk /opt/jdk
COPY --from=tools /opt/tools /opt/tools
RUN useradd --create-home --uid 1000 --shell /bin/bash wb 2>/dev/null || useradd --create-home --shell /bin/bash wb; \
    mkdir -p /var/lib/wb /etc/wb && chown wb:wb /var/lib/wb
# No Workbench code: wb up and wb deploy mount the release they start, and the entrypoint copies it into the state
# volume and runs it there (image/code.sh). So the image is built only when what is above, or this folder, changes.
COPY image/entrypoint.sh image/code.sh /opt/wb/
# Mounted checkouts belong to the host's user; Workbench only reads them (ci clones them first).
RUN git config --system --add safe.directory '*'
RUN printf '#!/bin/sh\n. /opt/wb/code.sh\nwb_pick_code read || exit 3\nexec python3 -m wb.cli "$@"\n' > /usr/local/bin/wb \
 && chmod +x /usr/local/bin/wb /opt/wb/entrypoint.sh \
 && python3 -c "import json, sqlite3, ssl" \
 && du -sh /opt/jdk | sed 's/^/jdks: /'
ENV PATH=/opt/tools/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
    PYTHONDONTWRITEBYTECODE=1 \
    WB_CONFIG=/run/wb/config \
    WB_IN_CONTAINER=1 \
    WB_STATE_DIR=/var/lib/wb \
    JAVA_HOME=/opt/jdk/26 \
    JAVA_HOME_8_X64=/opt/jdk/8 \
    JAVA_HOME_17_X64=/opt/jdk/17 \
    JAVA_HOME_25_X64=/opt/jdk/25 \
    JAVA_HOME_26_X64=/opt/jdk/26 \
    JAVA_HOME_27_X64=/opt/jdk/27
# No USER: the entrypoint drops to the host's user (WB_UID, WB_GID; default 1000) before Workbench starts, and keeps
# a check's steps to a user of their own (WB_STEP_UID, WB_STEP_GID; default 1100). The
# daemon's commit is the release's (its RELEASE.json), which the entrypoint exports as WB_COMMIT.
WORKDIR /var/lib/wb
VOLUME ["/var/lib/wb"]
EXPOSE 7377
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 CMD \
  python3 -c "import os,urllib.request as u;p=os.environ.get('WB_SECRETS_DIR','/run/wb/secrets')+'/wb_token';p=p if os.path.exists(p) else '/run/secrets/wb_token';t=open(p).read().strip();r=u.Request('http://127.0.0.1:7377/v1/health',headers={'Authorization':'Bearer '+t});u.urlopen(r,timeout=4)" || exit 1
ENTRYPOINT ["/opt/wb/entrypoint.sh", "python3", "-m", "wb_core"]
