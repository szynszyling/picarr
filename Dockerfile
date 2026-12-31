FROM python:3.12-slim-bookworm@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2
RUN apt-get update && apt-get install -y --no-install-recommends \
    libdbus-1-3 libegl1 libgl1 libglib2.0-0 libxkbcommon0 libdiscid0 libchromaprint-tools tzdata \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY picard/requirements.txt /app/picard/requirements.txt
COPY picarr/requirements-search.txt /app/picarr/requirements-search.txt
RUN pip install --no-cache-dir --require-hashes -r /app/picard/requirements.txt -r /app/picarr/requirements-search.txt
COPY picard/picard /app/picard/picard
COPY picard/COPYING.txt picard/AUTHORS.txt /app/picard/
COPY picarr /app/picarr
COPY LICENSE CREDITS.md /app/
ENV PYTHONPATH=/app/picard PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    QT_QPA_PLATFORM=offscreen PICARR_BIND=0.0.0.0 HOME=/config XDG_CACHE_HOME=/config/cache \
    PICARR_DATA=/state PICARR_CONFIG=/config PICARR_ARTWORK=/artwork
USER 1000:1000
EXPOSE 8080
CMD ["python", "-m", "picarr"]
