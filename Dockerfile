FROM docker.m.daocloud.io/library/python:3.13-slim AS backend-builder

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends gcc libpq-dev && rm -rf /var/lib/apt/lists/*
RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:${PATH}"
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

FROM docker.m.daocloud.io/library/python:3.13-slim AS backend

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PATH="/opt/venv/bin:${PATH}" TZ=Asia/Shanghai
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends libpq5 curl tzdata && rm -rf /var/lib/apt/lists/*
COPY --from=backend-builder /opt/venv /opt/venv
COPY bp_api bp_api
COPY bp_ingest bp_ingest
COPY bp_etl bp_etl
COPY ddl ddl
COPY scripts scripts

FROM docker.m.daocloud.io/library/node:22-bookworm-slim AS web-build
WORKDIR /app/web
ARG BP_API_BASE=http://api:8000
ARG BP_SITE_URL
ENV BP_API_BASE=${BP_API_BASE} BP_SITE_URL=${BP_SITE_URL} NEXT_TELEMETRY_DISABLED=1
COPY web/package.json web/package-lock.json ./
RUN npm ci --legacy-peer-deps
COPY web/ ./
RUN npm run build

FROM docker.m.daocloud.io/library/node:22-bookworm-slim AS web
ENV NODE_ENV=production NEXT_TELEMETRY_DISABLED=1 HOSTNAME=0.0.0.0 PORT=3000 TZ=Asia/Shanghai
WORKDIR /app/web
COPY --from=web-build /app/web/.next/standalone ./
COPY --from=web-build /app/web/.next/static ./.next/static
COPY --from=web-build /app/web/public ./public
EXPOSE 3000
CMD ["node", "server.js"]
