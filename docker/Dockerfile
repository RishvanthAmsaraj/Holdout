# syntax=docker/dockerfile:1
# Holdout in a container: built with the locked dependencies, run as an unprivileged user, its state in /data.

FROM ghcr.io/astral-sh/uv:0.11.32 AS uv

FROM python:3.12-slim-bookworm AS build
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_NO_CONFIG=1 UV_PYTHON_DOWNLOADS=never UV_PROJECT_ENVIRONMENT=/opt/venv
WORKDIR /src
# The dependencies first: they change less often than the code. --frozen: exactly what the lock says; that the lock
# fits pyproject.toml is checked in CI (checking it needs the test tools, which do not come into the image).
COPY pyproject.toml uv.lock README.md LICENSE ./
RUN uv sync --frozen --no-dev --no-install-project --extra all
COPY src ./src
COPY config ./config
RUN uv sync --frozen --no-dev --no-editable --extra all

FROM python:3.12-slim-bookworm
RUN groupadd --system --gid 10001 holdout \
 && useradd --system --uid 10001 --gid holdout --home-dir /data --shell /usr/sbin/nologin holdout \
 && install -d -o holdout -g holdout -m 0700 /data
COPY --from=build /opt/venv /opt/venv
COPY --from=build /src/config /etc/holdout
ENV PATH=/opt/venv/bin:$PATH PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 QR_DATA_DIR=/data
USER holdout
WORKDIR /data
VOLUME /data
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD ["python", "-I", "-c", "import urllib.request as u; u.urlopen('http://127.0.0.1:8000/healthz', timeout=4)"]
ENTRYPOINT ["quantradar"]
CMD ["app", "serve", "--host", "0.0.0.0"]
