FROM python:3.12-slim

WORKDIR /app

# System deps for lxml, playwright
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc libxml2-dev libxslt1-dev \
    && rm -rf /var/lib/apt/lists/*

# Python deps
COPY pyproject.toml .
RUN pip install --no-cache-dir -e ".[dev]" 2>/dev/null || pip install --no-cache-dir .

# App code
COPY src/ src/
COPY config/ config/
COPY tests/ tests/

# Playwright (optional — only needed for JS-rendered sources)
RUN playwright install chromium --with-deps 2>/dev/null || true

# Default: run the API server
EXPOSE 8000
CMD ["events", "serve", "--host", "0.0.0.0"]
