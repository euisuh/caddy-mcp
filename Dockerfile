FROM caddy:2.11.4 AS caddy
FROM python:3.12-slim

WORKDIR /app
RUN groupadd -r caddymcp && useradd -r -g caddymcp caddymcp
COPY --from=caddy /usr/bin/caddy /usr/local/bin/caddy
COPY requirements-container.txt ./
RUN pip install --no-cache-dir --require-hashes --only-binary=:all: -r requirements-container.txt
COPY pyproject.toml README.md LICENSE ./
COPY caddy_mcp ./caddy_mcp
RUN pip install --no-cache-dir --no-build-isolation --no-deps . && pip check
USER caddymcp
CMD ["caddy-mcp"]
