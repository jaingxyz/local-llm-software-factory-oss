# syntax=docker/dockerfile:1
# factory-46c-s8 — worker Job image: runs one card harness round
# (factory/engine/strands_session.py) against a loopback model sidecar.
#
# Build context is the REPO ROOT; /.dockerignore is an allowlist, so only
# factory/ code, the three config files below and deploy/cell/images/ are
# visible.  No personal data (class P), no KB, no state/, no secrets, no
# config/repos.yaml.  Local build only — never pushed (see deploy/cell/README.md).
#
#   docker build -f deploy/cell/images/worker/Dockerfile -t factory-cell-worker:local .
FROM python:3.15-slim@sha256:41ffdbb4535cfbbf0217721cee1e491b961b3e72f2bd53b5504317a11f3ad381

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    FACTORY_HOME=/opt/factory

# git: the harness diffs the worktree to detect an empty round.
RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/* \
    && git config --system --add safe.directory /work

COPY deploy/cell/images/worker/requirements.lock /tmp/worker-requirements.lock
RUN pip install --require-hashes -r /tmp/worker-requirements.lock && rm /tmp/worker-requirements.lock

WORKDIR /opt/factory
COPY factory/ /opt/factory/factory/
COPY config/factory-flags.yaml config/model-endpoints.yaml config/cost-caps.yaml /opt/factory/config/
COPY deploy/cell/images/worker/entrypoint.sh /usr/local/bin/factory-worker-entrypoint

RUN useradd --uid 10001 --create-home --shell /usr/sbin/nologin factory \
    && mkdir -p /work /prompt \
    && chown factory:factory /work
USER 10001:10001

ENTRYPOINT ["/usr/local/bin/factory-worker-entrypoint"]
