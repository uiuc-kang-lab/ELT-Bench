# Inherit the tested Airbyte runtime and DuckDB 1.4.2, including its non-root user.
ARG BASE_IMAGE=airbyte/destination-duckdb:0.6.0@sha256:0cc88166429a818a24f01606a57dd4c4fc856bffd40b9f896026738276b351f1
FROM ${BASE_IMAGE}
COPY destination.py /opt/elt-bench/destination.py
ENV AIRBYTE_ENTRYPOINT="python -u /opt/elt-bench/destination.py"
ENTRYPOINT ["python", "-u", "/opt/elt-bench/destination.py"]
