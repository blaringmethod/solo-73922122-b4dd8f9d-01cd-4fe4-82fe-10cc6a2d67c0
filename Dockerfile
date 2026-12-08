FROM python:3.11-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUTF8=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# strace is installed in the API image too so `docker compose exec api
# strace ...` works; curl powers the container healthcheck.
RUN apt-get update \
    && apt-get install -y --no-install-recommends strace curl bash \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt /app/requirements.txt
RUN pip install -r /app/requirements.txt

COPY prepress /app/prepress
COPY scripts /app/scripts
COPY docker/entrypoint.sh /usr/local/bin/prepress-entrypoint.sh
RUN chmod +x /usr/local/bin/prepress-entrypoint.sh \
    && mkdir -p /app/data/reports /app/artifacts/strace

EXPOSE 8000

HEALTHCHECK --interval=2s --timeout=3s --start-period=5s --retries=20 \
    CMD curl -fsS http://127.0.0.1:8000/health || exit 1

ENTRYPOINT ["/usr/local/bin/prepress-entrypoint.sh"]
CMD ["uvicorn", "prepress.api:app", "--host", "0.0.0.0", "--port", "8000"]
