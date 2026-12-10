# syntax=docker/dockerfile:1.7
# Multi-stage build: dependencies are installed in a throwaway stage and only the
# virtualenv (the package ships its own migrations) and the demo code reach the
# runtime image, which runs as a fixed non-root user with no shell login.

ARG PYTHON_IMAGE=python:3.12-slim-bookworm

FROM ${PYTHON_IMAGE} AS build
ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /build
RUN python -m venv /opt/venv
COPY pyproject.toml README.md LICENSE NOTICE ./
COPY src ./src
RUN /opt/venv/bin/pip install .

# Test image: the same interpreter plus dev tools, as CI installs them. Used as the
# mutation gate's optional runner_image (a scratch copy of the commit under test is
# mounted at /work, and its src comes first on PYTHONPATH, ahead of the installed copy):
#   docker build --target test -t failclosed-test:local .
FROM build AS test
RUN /opt/venv/bin/pip install ".[dev,anthropic]"
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONDONTWRITEBYTECODE=1
WORKDIR /work

FROM ${PYTHON_IMAGE} AS runtime
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
RUN groupadd --system --gid 10001 app \
 && useradd --system --uid 10001 --gid app --home-dir /app --no-create-home --shell /usr/sbin/nologin app \
 && mkdir -p /app /keys /pub \
 && chown app:app /keys /pub
WORKDIR /app
COPY --from=build /opt/venv /opt/venv
COPY demo ./demo
USER 10001:10001
EXPOSE 8080 8765
CMD ["python", "-m", "demo.serve_mcp"]
