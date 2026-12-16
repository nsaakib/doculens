FROM node:22-bookworm-slim AS web
WORKDIR /build
COPY package.json package-lock.json ./
RUN npm ci
COPY index.html vite.config.js ./
COPY web ./web
RUN npm run build

FROM python:3.12-slim-bookworm
WORKDIR /app
RUN apt-get update && apt-get install --no-install-recommends -y tesseract-ocr tesseract-ocr-eng \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --system --create-home doculens \
    && mkdir /data && chown doculens /data
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
# Bake the semantic-search model into the image so cold starts need no download.
ENV FASTEMBED_CACHE_PATH=/opt/models HF_HUB_DISABLE_TELEMETRY=1
RUN python -c "from fastembed import TextEmbedding; TextEmbedding('BAAI/bge-small-en-v1.5', cache_dir='/opt/models')" \
    && chmod -R a+rX /opt/models
COPY doculens ./doculens
COPY --from=web /build/dist ./dist
ENV DOCULENS_DATA=/data PYTHONUNBUFFERED=1
USER doculens
EXPOSE 8000
CMD ["python", "-m", "doculens", "--host", "0.0.0.0"]
