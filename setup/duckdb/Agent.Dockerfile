# Build on the same runtime as each cloud runner. OpenHands needs the server
# image and Claude needs the image with its CLI.
ARG BASE_IMAGE=elt-swe:latest
FROM ${BASE_IMAGE}
ARG SWE_REX=0
RUN pip install --no-cache-dir dbt-duckdb==1.10.0 duckdb==1.4.2 \
    && if [ "$SWE_REX" = 1 ]; then pip install --no-cache-dir swe-rex==1.4.0 flake8==7.3.0; fi \
    && python -c 'import duckdb, dbt.adapters.duckdb; assert duckdb.__version__ == "1.4.2"'

# Bake in the exact provider from the solver bundle. Terraform links it into
# each workspace instead of downloading and retaining a copy per attempt.
COPY main.tf /tmp/elt-provider/main.tf
RUN terraform -chdir=/tmp/elt-provider init -backend=false -input=false -no-color \
    && mkdir -p /opt/elt-terraform \
    && mv /tmp/elt-provider/.terraform/providers /opt/elt-terraform/ \
    && printf 'provider_installation {\n filesystem_mirror { path = "/opt/elt-terraform/providers" }\n}\n' > /opt/elt-terraform/terraform.rc \
    && rm -r /tmp/elt-provider
ENV TF_CLI_CONFIG_FILE=/opt/elt-terraform/terraform.rc CHECKPOINT_DISABLE=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 DBT_SEND_ANONYMOUS_USAGE_STATS=false
