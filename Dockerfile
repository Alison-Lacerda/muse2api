FROM python:3.12-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends chromium fonts-wqy-zenhei ca-certificates gosu \
 && rm -rf /var/lib/apt/lists/*

RUN useradd --create-home --uid 1000 muse
WORKDIR /app

COPY pyproject.toml README.md ./
COPY src ./src
COPY prompts ./prompts
RUN pip install --no-cache-dir .

COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
RUN chmod +x /usr/local/bin/docker-entrypoint.sh

ENV MUSE2API_HOST=0.0.0.0 \
    MUSE2API_DATA_DIR=/app/data \
    MUSE2API_CHROMIUM_PATH=/usr/bin/chromium \
    MUSE2API_NO_SANDBOX=1

RUN mkdir -p /app/data && chown -R muse:muse /app

EXPOSE 18610
ENTRYPOINT ["/usr/local/bin/docker-entrypoint.sh"]
CMD ["muse2api"]
