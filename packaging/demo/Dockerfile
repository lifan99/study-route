FROM node:22-bookworm-slim@sha256:bb1bfa8eeb0ecbb463fc52f1b689d147b73f53cc57ab6cf0d22eb27504e27070 AS frontend
WORKDIR /build
COPY web/package.json web/package-lock.json ./
RUN npm ci --no-audit --no-fund --ignore-scripts
COPY web/index.html web/tsconfig.json web/vite.config.ts ./
COPY web/scripts/build-notices.mjs web/scripts/remark-math.LICENSE ./scripts/
COPY web/src ./src
RUN npm run build

FROM python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64 AS python
WORKDIR /build
COPY pyproject.toml requirements-dev.lock ./
COPY src/study_route ./src/study_route
RUN python -m venv /opt/venv \
    && /opt/venv/bin/python -m pip install --disable-pip-version-check --no-cache-dir \
       --no-compile --constraint requirements-dev.lock . \
    && /opt/venv/bin/python -m pip check

FROM python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64
WORKDIR /app
COPY LICENSE NOTICE ./
COPY --from=python /opt/venv /opt/venv
COPY --from=frontend /build/dist /app/web
ENV PATH="/opt/venv/bin:${PATH}" PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    HOME=/tmp STUDYROUTE_WEB_DIR=/app/web STUDYROUTE_SHARED_DEMO=1 STUDYROUTE_LOCAL_FOLDERS=0
USER 10001:10001
EXPOSE 8787
HEALTHCHECK --interval=15s --timeout=5s --start-period=15s --retries=3 \
    CMD ["python", "-c", "import json,sys,urllib.request as u; s=json.load(u.urlopen('http://127.0.0.1:8787/api/status',timeout=2)); sys.exit(not(s['shared_demo'] and not s['local_folders_enabled'] and u.urlopen('http://127.0.0.1:8787/',timeout=2).status==200))"]
CMD ["uvicorn", "study_route.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8787", "--no-proxy-headers", "--no-access-log"]
