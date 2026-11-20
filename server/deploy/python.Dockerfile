ARG PYTHON_IMAGE=python:3.10-slim-bookworm
ARG NODE_IMAGE=node:22-bookworm-slim
FROM $NODE_IMAGE AS flyai
WORKDIR /flyai
COPY integrations/flyai/package*.json ./
RUN npm ci --omit=optional --ignore-scripts --no-audit --no-fund

FROM $PYTHON_IMAGE
ARG PIP_INDEX_URL=https://pypi.org/simple
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /opt/travel/backend
RUN apt-get update && apt-get install --no-install-recommends -y fonts-wqy-microhei ca-certificates \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.txt /opt/travel/requirements.txt
RUN --mount=type=cache,target=/root/.cache/pip pip install --index-url "$PIP_INDEX_URL" -r /opt/travel/requirements.txt
COPY --from=flyai /usr/local/bin/node /usr/local/bin/node
COPY --from=flyai /flyai/node_modules/ /opt/travel/integrations/flyai/node_modules/
COPY backend/app/ ./app/
COPY backend/assets/ ./assets/
COPY backend/scripts/knowledge_worker.py ./scripts/knowledge_worker.py
COPY server/deploy/check.py /opt/travel/check.py
USER 10001:10001
CMD ["python","-m","uvicorn","app.main:app","--host","0.0.0.0","--port","8011","--log-level","warning"]
