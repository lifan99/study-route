# Build with an existing clean demo runtime matching this release's Python lock.
# Context contains src/study_route and the production web build in ./web, not owner data.
ARG DEMO_RUNTIME=studyroute-demo:e836229
FROM ${DEMO_RUNTIME}
ARG REVISION
LABEL org.opencontainers.image.revision=${REVISION}
COPY src/study_route /app/current/study_route
COPY web /app/public-web
ENV PYTHONPATH=/app/current STUDYROUTE_WEB_DIR=/app/public-web
USER 10001:10001
