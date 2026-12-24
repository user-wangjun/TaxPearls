FROM node:24-bookworm-slim AS feishu
WORKDIR /bot
COPY integrations/feishu/package.json integrations/feishu/package-lock.json ./
RUN npm ci --omit=dev --ignore-scripts --no-audit --no-fund

FROM python:3.13-slim
ARG PIP_INDEX_URL=https://pypi.org/simple

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PLAYWRIGHT_BROWSERS_PATH=/ms-playwright
WORKDIR /app

# 配置软件包源
RUN sed -i 's|^URIs: http://deb.debian.org/|URIs: https://mirrors.aliyun.com/|' \
        /etc/apt/sources.list.d/debian.sources \
    && apt-get update

COPY requirements.txt requirements.lock ./
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install --timeout 120 --retries 10 \
        -i "${PIP_INDEX_URL}" \
        -r requirements.lock \
    && python -m playwright install --with-deps chromium \
    && apt-get update && apt-get install -y --no-install-recommends fonts-noto-cjk \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --uid 10001 --create-home taxpearls \
    && mkdir -p /data && chown taxpearls:taxpearls /data
COPY --from=feishu /usr/local/bin/node /usr/local/bin/node
COPY --from=feishu /bot/node_modules ./integrations/feishu/node_modules
COPY integrations/common/bridge.cjs ./integrations/common/
COPY integrations/feishu/bot.cjs integrations/feishu/binding.cjs integrations/feishu/cards.cjs ./integrations/feishu/
COPY prototype/ocr ./prototype/ocr
COPY src ./src
COPY tests/fixtures/ocr_checks ./tests/fixtures/ocr_checks
COPY tests/fixtures/kg_retrieval/gold_cases.json ./tests/fixtures/kg_retrieval/gold_cases.json
COPY webapp ./webapp
COPY rules ./rules
COPY data/public-policy ./data/public-policy
COPY data/policy-expansion ./data/policy-expansion
COPY ["docs/法规原文", "./docs/法规原文"]
COPY ["docs/国家级税费政策.yaml", "docs/广东省地方政策.yaml", "./docs/"]
COPY ["docs/企业政策适用目录.yaml", "./docs/企业政策适用目录.yaml"]
COPY templates ./templates
COPY logo ./logo
COPY scripts/ops_db.py ./scripts/ops_db.py
ENV TAXPEARLS_HOST=0.0.0.0 TAXPEARLS_PORT=8000 TAXPEARLS_DB=/data/taxpearls.db TAXPEARLS_PDF_BROWSER=chromium
USER taxpearls
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3)"
# Single Web worker owns in-memory jobs and the optional Feishu child process.
CMD ["python", "-m", "webapp"]
