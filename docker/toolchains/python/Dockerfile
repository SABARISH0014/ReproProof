ARG BASE_IMAGE=python:3.12.16-slim
FROM ${BASE_IMAGE}
WORKDIR /fixture
COPY fixture/ ./
COPY run.sh ./
ENTRYPOINT ["/bin/sh", "/fixture/run.sh", "python"]
