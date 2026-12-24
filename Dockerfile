# Node 24 satisfies the engines of the locked wallet packages (highest floor: 22.12).
# Both stages use the same Debian release so the copied node binary matches its libraries.
FROM node:24-trixie-slim AS wallet
WORKDIR /build
COPY package.json package-lock.json ./
RUN npm ci --omit=dev --ignore-scripts --no-audit --no-fund

FROM python:3.14-slim-trixie
RUN useradd --uid 10001 --create-home wolfie
WORKDIR /app
COPY --from=wallet /usr/local/bin/node /usr/local/bin/node
COPY --from=wallet /build/node_modules ./node_modules
COPY --chown=wolfie:wolfie package.json ./
COPY --chown=wolfie:wolfie scripts ./scripts
COPY --chown=wolfie:wolfie wolfie ./wolfie
COPY --chown=wolfie:wolfie events ./events
COPY --chown=wolfie:wolfie knowledge ./knowledge
RUN mkdir -p /app/state && chown wolfie:wolfie /app/state
USER wolfie
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
CMD ["python", "-m", "wolfie", "run"]
