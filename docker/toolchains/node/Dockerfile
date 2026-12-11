ARG BASE_IMAGE=node:26.15.0-bookworm-slim
FROM ${BASE_IMAGE}
WORKDIR /fixture
COPY fixture/ ./
COPY run.sh ./
ENTRYPOINT ["/bin/sh", "/fixture/run.sh", "node"]
