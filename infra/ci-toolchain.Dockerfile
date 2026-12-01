ARG BASE_IMAGE
FROM ${BASE_IMAGE}

WORKDIR /opt/ci
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates git procps sudo unzip \
    && rm -rf /var/lib/apt/lists/*

COPY requirements/ ./requirements/
COPY package.json package-lock.json hosted_ci.py ./
RUN set -eu; \
    export RUNNER_TEMP=/opt/ci/runtime GITHUB_PATH=/tmp/ci-runtime-path; \
    python3 -I hosted_ci.py runtime --tool python; \
    python3 -I hosted_ci.py runtime --tool node; \
    { read -r python_bin; read -r node_bin; } < "$GITHUB_PATH"; \
    ln -s "$python_bin/.." /opt/ci/python; \
    ln -s "$node_bin/.." /opt/ci/node; \
    rm -rf "$GITHUB_PATH" "$RUNNER_TEMP/runtime-archives" ./hosted_ci.py

ENV PATH="/opt/ci/venv/bin:/opt/ci/node/bin:${PATH}" \
    PLAYWRIGHT_BROWSERS_PATH=/opt/ci/chromium \
    PIP_DISABLE_PIP_VERSION_CHECK=1
RUN /opt/ci/python/bin/python3 -m venv /opt/ci/venv \
    && python -m pip install --no-cache-dir --require-hashes --only-binary=:all: \
       -r requirements/build.lock -r requirements/test.lock -r requirements/postgres.lock \
       -r requirements/policy.lock -r requirements/hosted-lint.lock \
    && npm ci --ignore-scripts \
    && python -m playwright install --with-deps --no-shell chromium \
    && rm -rf /root/.npm /var/lib/apt/lists/*
