FROM caddy:2.11.9 AS caddy
# Copy only the executable bytes so Caddy can run with --cap-drop ALL.
RUN install -m 0755 /usr/bin/caddy /tmp/caddy

FROM python:3.12-slim

WORKDIR /app
RUN groupadd -r caddymcp && useradd -r -g caddymcp caddymcp
COPY --from=caddy /tmp/caddy /usr/local/bin/caddy
COPY requirements-container.txt ./
RUN pip install --no-cache-dir --require-hashes --only-binary=:all: -r requirements-container.txt
COPY pyproject.toml README.md LICENSE ./
COPY caddy_mcp ./caddy_mcp
RUN pip install --no-cache-dir --no-build-isolation --no-deps . && pip check
USER caddymcp
CMD ["caddy-mcp"]
