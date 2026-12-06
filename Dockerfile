FROM python:3.12-slim

WORKDIR /app

# System deps for lxml and Playwright
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc libxml2-dev libxslt1-dev \
    && rm -rf /var/lib/apt/lists/*

# Copy package metadata and source before installing so setuptools discovers src/events
COPY pyproject.toml ./
COPY src/ src/
COPY config/ config/
RUN pip install --no-cache-dir .

ENV EVENTS_CONFIG_DIR=/app/config/sources \
    EVENTS_COUNTRY_DIR=/app/config/countries \
    PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright

# Playwright Chromium (set INSTALL_PLAYWRIGHT=0 to skip for API-only builds)
ARG INSTALL_PLAYWRIGHT=1
RUN mkdir -p /opt/ms-playwright \
    && if [ "$INSTALL_PLAYWRIGHT" = "1" ]; then playwright install chromium --with-deps && chmod -R a+rX /opt/ms-playwright; fi

# Run as non-root user
RUN useradd --create-home --shell /usr/sbin/nologin appuser \
    && chown -R appuser:appuser /app
USER appuser

# Default: run the API server
EXPOSE 8000
CMD ["events", "serve", "--host", "0.0.0.0"]
