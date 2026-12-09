# syntax=docker/dockerfile:1
# factory-46c-s8 — stub model image: a stdlib-only OpenAI-compatible server
# (factory/cell/stub_model.py) for contract tests and the worker Job sidecar.
# No weights, no network, no deps.  Local build only — never pushed.
#
#   docker build -f deploy/cell/images/stub-model/Dockerfile -t factory-stub-model:local .
FROM python:3.15-slim@sha256:41ffdbb4535cfbbf0217721cee1e491b961b3e72f2bd53b5504317a11f3ad381

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    STUB_MODEL_HOST=127.0.0.1 \
    STUB_MODEL_PORT=8000

COPY factory/cell/stub_model.py /opt/stub/stub_model.py

USER 65534:65534
EXPOSE 8000
ENTRYPOINT ["python", "-P", "/opt/stub/stub_model.py"]
