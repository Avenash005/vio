FROM python:3.12.10-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    VIOLET_ENV=production \
    VIOLET_HOST=0.0.0.0 \
    VIOLET_CONFIG_DIR=/app/config \
    VIOLET_WORKSPACE_DIR=/violet/workspace \
    VIOLET_LOG_DIR=/violet/logs \
    VIOLET_DB_PATH=/violet/data/violet_orchestrator.db

WORKDIR /app

# git is required by the existing local repository/worktree integrations.
RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --system --gid 10001 violet \
    && useradd --system --uid 10001 --gid violet --home-dir /nonexistent --shell /usr/sbin/nologin violet \
    && mkdir -p /violet/data /violet/workspace /violet/logs \
    && chown -R violet:violet /violet

COPY backend/requirements.lock.txt /tmp/requirements.lock.txt
 # The shared lock includes the repository's test tools. Keep the runtime
 # image limited to application dependencies after the hash-checked install.
RUN python -m pip install --no-cache-dir --require-hashes -r /tmp/requirements.lock.txt \
    && python -m pip uninstall --yes pytest pytest-asyncio colorama iniconfig packaging pluggy pygments \
    && rm /tmp/requirements.lock.txt

COPY --chown=root:root backend/app /app/backend/app
COPY --chown=root:root config /app/config

USER 10001:10001
EXPOSE 8000
STOPSIGNAL SIGTERM
CMD ["python", "-m", "uvicorn", "app.main:app", "--app-dir", "/app/backend", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
