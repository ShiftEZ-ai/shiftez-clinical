ARG BASE_IMAGE
FROM ${BASE_IMAGE} AS system-core

WORKDIR /opt/ci
COPY requirements/ci-toolchain.lock.json ./requirements/
COPY ci_toolchain_inputs.py ./
RUN DEBIAN_FRONTEND=noninteractive python3 -I ci_toolchain_inputs.py apt-core \
    && python3 -I -m pip uninstall --yes pip setuptools

FROM system-core AS build-core
COPY requirements/ ./requirements/
COPY package.json package-lock.json hosted_ci.py ./
RUN set -eu; \
    export RUNNER_TEMP=/opt/ci/runtime GITHUB_PATH=/tmp/ci-runtime-path; \
    python3 -I hosted_ci.py runtime --tool python; \
    python3 -I hosted_ci.py runtime --tool node; \
    { read -r python_bin; read -r node_bin; } < "$GITHUB_PATH"; \
    mv "$(dirname "$python_bin")" /opt/ci/python; \
    mv "$(dirname "$node_bin")" /opt/ci/node; \
    rm -rf "$GITHUB_PATH" "$RUNNER_TEMP" ./hosted_ci.py

ENV PIP_DISABLE_PIP_VERSION_CHECK=1
RUN /opt/ci/python/bin/python3 -I -m venv --without-pip /opt/ci/venv \
    && /opt/ci/python/bin/python3 -I -m pip --python /opt/ci/venv \
       install --no-cache-dir --require-hashes --only-binary=:all: \
       -r requirements/build.lock -r requirements/test.lock -r requirements/postgres.lock \
       -r requirements/policy.lock -r requirements/hosted-lint.lock \
    && /opt/ci/python/bin/python3 -I -m pip --python /opt/ci/venv check \
    && PATH="/opt/ci/node/bin:$PATH" npm ci --ignore-scripts \
    && /opt/ci/python/bin/python3 -I -m pip uninstall --yes pip setuptools

FROM system-core AS core
COPY --from=build-core /opt/ci/python /opt/ci/python
COPY --from=build-core /opt/ci/node/bin/node /opt/ci/node/bin/node
COPY --from=build-core /opt/ci/venv /opt/ci/venv
COPY --from=build-core /opt/ci/node_modules /opt/ci/node_modules

ENV PATH="/opt/ci/venv/bin:/opt/ci/node/bin:${PATH}"

FROM system-core AS system
RUN DEBIAN_FRONTEND=noninteractive python3 -I ci_toolchain_inputs.py apt-browser

FROM build-core AS build
ENV PLAYWRIGHT_BROWSERS_PATH=/opt/ci/chromium
RUN /opt/ci/venv/bin/python -I ci_toolchain_inputs.py browser

FROM system AS browser
COPY --from=build-core /opt/ci/python /opt/ci/python
COPY --from=build-core /opt/ci/node/bin/node /opt/ci/node/bin/node
COPY --from=build-core /opt/ci/venv /opt/ci/venv
COPY --from=build-core /opt/ci/node_modules /opt/ci/node_modules
COPY --from=build /opt/ci/chromium /opt/ci/chromium

ENV PATH="/opt/ci/venv/bin:/opt/ci/node/bin:${PATH}" \
    PLAYWRIGHT_BROWSERS_PATH=/opt/ci/chromium
