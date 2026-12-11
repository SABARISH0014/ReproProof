ARG BASE_IMAGE=maven:3.10.2-eclipse-temurin-21-noble
FROM ${BASE_IMAGE}
WORKDIR /fixture
COPY fixture/ ./
COPY run.sh ./
ENTRYPOINT ["/bin/sh", "/fixture/run.sh", "maven"]
