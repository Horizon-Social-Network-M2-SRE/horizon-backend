# syntax=docker/dockerfile:1

# ---- build: install dependencies into a virtualenv ----
FROM python:3.13-slim AS build
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /src
RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"
# Dependencies first, from pyproject.toml only: this layer is reused until they change,
# so a code change does not reinstall everything.
COPY pyproject.toml ./
RUN python -c "import tomllib; print('\n'.join(tomllib.load(open('pyproject.toml', 'rb'))['project']['dependencies']))" > requirements.txt \
 && pip install -r requirements.txt
COPY app ./app
# pip is not needed once the app is installed: its vendored urllib3/msgpack fail the image scan.
RUN pip install --no-deps . && pip uninstall -y pip

# ---- runtime: only the virtualenv, non-root user ----
FROM python:3.13-slim AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PATH="/opt/venv/bin:$PATH"
# Debian security fixes newer than the base image, and no pip at run time (nothing installs there).
RUN apt-get update && apt-get -y upgrade && rm -rf /var/lib/apt/lists/* \
 && python -m pip uninstall -y pip \
 && groupadd --system --gid 10001 app \
 && useradd --system --uid 10001 --gid app --no-create-home --shell /usr/sbin/nologin app
COPY --from=build /opt/venv /opt/venv
WORKDIR /app
USER 10001:10001
EXPOSE 8000
# The gateway (Traefik, the Ingress) strips /api before forwarding. The root path tells /docs to
# load the schema and call the API under /api. Run with -e UVICORN_ROOT_PATH= to call it directly.
ENV UVICORN_ROOT_PATH=/api
HEALTHCHECK --interval=15s --timeout=3s --start-period=10s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=2).status == 200 else 1)"
# On SIGTERM uvicorn lets the requests in progress finish. Without a limit, one stuck request keeps it waiting
# until the SIGKILL, and the lifespan never closes its clients: 20 s leaves room in Kubernetes' default 30 s.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--timeout-graceful-shutdown", "20"]
