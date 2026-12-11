ARG BASE_IMAGE=golang:1.27.5-bookworm
FROM ${BASE_IMAGE}
WORKDIR /fixture
COPY fixture/ ./
COPY run.sh ./
ENTRYPOINT ["/bin/sh", "/fixture/run.sh", "go"]
