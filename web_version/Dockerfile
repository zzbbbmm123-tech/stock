FROM python:3.12-slim

WORKDIR /app

# Ensure system CA certificates are up to date for HTTPS requests
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates && rm -rf /var/lib/apt/lists/*

COPY . /app

# Create writable data directory for SQLite cache & uploaded Excel files
RUN mkdir -p /app/data_cache && chmod -R 777 /app/data_cache

ENV PYTHONUNBUFFERED=1
ENV HOST=0.0.0.0
ENV PORT=7860
ENV DATA_DIR=/app/data_cache

EXPOSE 7860

CMD ["python3", "web_app.py"]
