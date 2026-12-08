# aiagent-md Docker-first backend images (D3-F, D4-D).
# Multi-stage, reproducible, multi-arch (linux/amd64, linux/arm64) build.
# Each service image carries ONLY its required package set; Chromium is installed ONLY when INSTALL_BROWSER=1
# (default 0 for control services, saving ~450 MiB per image).
ARG PYTHON_IMAGE=python:3.13-slim@sha256:e48f59cdba69a3cbd9ed2cf0f348d90d45a8d350d98134cf1070bc106ee9ed90

FROM ${PYTHON_IMAGE} AS build
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
RUN pip install --no-cache-dir uv==0.12.3
WORKDIR /src
COPY backend/pyproject.toml backend/uv.lock backend/.python-version ./
COPY backend/packages ./packages
# Fail the build unless the vendored nihongo bundle matches its pinned upstream commit byte for byte.
COPY backend/tools/sync_nihongo.py ./tools/sync_nihongo.py
RUN python ./tools/sync_nihongo.py
ARG PACKAGES
# --locked: the lockfile is authoritative; a drift fails the build.
RUN uv export --locked --no-dev --no-hashes --no-editable $(for p in ${PACKAGES}; do printf -- "--package %s " "$p"; done) \
      --format requirements-txt -o /tmp/req.txt && \
    python -m venv /opt/venv && \
    /opt/venv/bin/pip install --no-cache-dir --no-deps -r /tmp/req.txt && \
    find /opt/venv -type d -name "__pycache__" -prune -exec rm -rf {} + && \
    find /opt/venv -type d -name "tests" -prune -exec rm -rf {} +

FROM ${PYTHON_IMAGE} AS runtime-base
ARG INSTALL_BROWSER=0
ARG OCI_REVISION=dev
LABEL org.opencontainers.image.source="https://github.com/choko510/aiagent-md" \
      org.opencontainers.image.revision="${OCI_REVISION}" \
      org.opencontainers.image.title="aiagent-md-backend"
RUN groupadd -g 10001 aiagent && useradd -u 10001 -g 10001 -M -s /usr/sbin/nologin aiagent
COPY --from=build /opt/venv /opt/venv
COPY backend/migrations /opt/aiagent/migrations
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    AIAGENT_PROFILE=production \
    AIAGENT_DEPLOYMENT_MODE=docker \
    AIAGENT_MIGRATIONS_DIR=/opt/aiagent/migrations \
    PLAYWRIGHT_BROWSERS_PATH=/opt/pw-browsers \
    HOME=/tmp
RUN if [ "${INSTALL_BROWSER}" = "1" ] && [ -x /opt/venv/bin/playwright ]; then \
      apt-get update && apt-get install -y --no-install-recommends libatomic1 && \
      /opt/venv/bin/playwright install --with-deps chromium && \
      chmod -R a+rX /opt/pw-browsers && \
      rm -rf /var/lib/apt/lists/* /tmp/*; \
    fi
USER 10001:10001
