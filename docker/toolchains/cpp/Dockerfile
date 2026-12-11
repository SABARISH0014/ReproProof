ARG BASE_IMAGE=gcc:14.4.0-trixie
ARG PYTHON_IMAGE=python:3.12.16-slim
FROM ${PYTHON_IMAGE} AS python_runtime
FROM ${BASE_IMAGE}
COPY --from=python_runtime /usr/local/ /opt/python/
ENV PATH="/opt/python/bin:${PATH}" LD_LIBRARY_PATH="/opt/python/lib"
WORKDIR /fixture
COPY fixture/ ./
COPY run.sh ./
ENTRYPOINT ["/bin/sh", "/fixture/run.sh", "cpp"]
