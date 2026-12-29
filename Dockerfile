FROM node:22-alpine AS frontend-build
WORKDIR /web
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci
COPY frontend/ ./
RUN npm run build

FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends \
    tesseract-ocr tesseract-ocr-eng tesseract-ocr-hin tesseract-ocr-mar \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.txt ./requirements.txt
RUN python -m pip install --no-cache-dir -r requirements.txt
COPY vyapaar_guard/ ./vyapaar_guard/
COPY data/ ./data/
COPY --from=frontend-build /web/dist/ ./frontend/dist/
EXPOSE 10000
CMD ["sh", "-c", "uvicorn vyapaar_guard.api:app --host 0.0.0.0 --port ${PORT:-10000}"]
