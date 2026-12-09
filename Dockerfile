# Two stages: pip runs in a slim builder, and only the installed packages are
# copied into a distroless runtime that has Python and nothing else: no shell,
# no package manager and no pip. Both images are pinned by digest, and
# Dependabot (.github/dependabot.yml) proposes updates as they are patched.
# The builder's Python minor version must match the runtime's (3.13).

FROM python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7 AS build
ENV PIP_DISABLE_PIP_VERSION_CHECK=1
COPY requirements.txt /tmp/requirements.txt
# Every package, including the ones requests pulls in, is pinned with a hash.
RUN pip install --no-cache-dir --require-hashes --no-compile --target /deps -r /tmp/requirements.txt

FROM gcr.io/distroless/python3-debian13:nonroot@sha256:a776eb5b6be753e3b29c1c45ddb7c4f1c1f813c35089f9598686d2b3b2e984ec

LABEL org.opencontainers.image.title="octopus-prometheus-exporter" \
      org.opencontainers.image.description="Read-only Prometheus exporter for the Octopus Deploy REST API"

ENV PYTHONPATH=/app/deps \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app
COPY --from=build /deps /app/deps
COPY exporter.py check_permissions.py /app/

# 65532 is distroless's "nonroot" user. A numeric user lets Kubernetes enforce runAsNonRoot.
USER 65532:65532
EXPOSE 9810

HEALTHCHECK --interval=60s --timeout=5s --start-period=30s --retries=3 \
    CMD ["python3", "-c", "import os, ssl, urllib.request; s = 'https' if os.environ.get('METRICS_TLS_CERT_FILE') else 'http'; urllib.request.urlopen(f\"{s}://127.0.0.1:{os.environ.get('LISTEN_PORT', '9810')}/metrics\", timeout=4, context=ssl._create_unverified_context())"]

ENTRYPOINT ["python3", "/app/exporter.py"]
