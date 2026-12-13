# Base images are pinned by digest; Dependabot (docker ecosystem) proposes updates.
FROM python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7 AS build
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_DEFAULT_TIMEOUT=60 PIP_RETRIES=10
WORKDIR /src
# Build the wheel with the hash-locked build tools only (no build isolation, which would download
# unpinned ones).
COPY requirements/build.txt ./requirements/build.txt
RUN pip install --require-hashes --no-deps -r requirements/build.txt
COPY pyproject.toml README.md LICENSE NOTICE CHANGELOG.md ./
COPY .agents/skills ./.agents/skills
COPY src ./src
COPY algen_agent_runtime_examples ./algen_agent_runtime_examples
RUN python -m build --wheel --no-isolation --outdir /dist .

FROM python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7 AS runtime
# Take the base image's security fixes published since it was built (apt CVE-2026-109518).
RUN apt-get update && apt-get upgrade -y --no-install-recommends && rm -rf /var/lib/apt/lists/*
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_DEFAULT_TIMEOUT=60 PIP_RETRIES=10
RUN groupadd --system algen && useradd --system --gid algen --create-home algen
WORKDIR /app
# Dependencies come from the hash-locked requirements/service.txt (scripts/lock-requirements.sh),
# so a rebuild installs exactly the reviewed versions and a tampered download fails the build.
COPY requirements/pip.txt requirements/service.txt ./requirements/
# The base image's pip lags behind its security fixes (CVE-2025-8869, CVE-2026-8643 and others):
# upgrade it, hash-locked, before it installs anything.
RUN pip install --require-hashes --no-deps -r requirements/pip.txt
RUN pip install --require-hashes --no-deps -r requirements/service.txt
COPY --from=build /dist/ /tmp/dist/
RUN pip install --no-deps /tmp/dist/*.whl && rm -rf /tmp/dist && pip check
USER algen
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=3s --start-period=10s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health/live', timeout=2)" || exit 1
CMD ["algen-agent-runtime"]
