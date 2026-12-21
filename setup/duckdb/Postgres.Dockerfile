# Limit JDBC result batches even when the upstream estimate for a narrow row is tiny.
ARG BASE_IMAGE=airbyte/source-postgres:3.8.5@sha256:a36f15281df299b18b905e86f7d8514eed1de66c89c25ed730d4426f89ded125
FROM ${BASE_IMAGE}
ENV AIRBYTE_CONNECTOR_EXTRACT_JDBC_MAX_FETCH_SIZE=65536
