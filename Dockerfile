FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app
RUN useradd --create-home --uid 10001 newsbot \
    && mkdir /data && chown newsbot:newsbot /data

COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install --no-cache-dir .

COPY config ./config

ENV DATA_DIR=/data \
    CONFIG_DIR=/app/config \
    ENVIRONMENT=production

USER newsbot
VOLUME /data
CMD ["python", "-m", "newsbot", "run"]
