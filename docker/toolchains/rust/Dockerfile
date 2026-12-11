ARG BASE_IMAGE=rust:1.100.1-slim-bookworm
FROM ${BASE_IMAGE}
WORKDIR /fixture
COPY fixture/ ./
COPY run.sh ./
ENTRYPOINT ["/bin/sh", "/fixture/run.sh", "rust"]
