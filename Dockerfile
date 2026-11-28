# Dockerfile for WhereIsTur
# ---------------------------------------------------
FROM python:3.13-slim AS base

# Install any OS‑level dependencies needed by Python packages
RUN apt-get update && apt-get install -y --no-install-recommends \
        gcc \
        libgomp1 \
    && rm -rf /var/lib/apt/lists/*

# Set a working directory inside the container
WORKDIR /app

# Install Python dependencies first (caches layer if requirements.txt unchanged)
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy the rest of the source code
COPY . .

# Environment variables matching config.py defaults
ENV HOST=0.0.0.0
ENV PORT=8080
ENV TUR_SECRET=tur-live-2026
ENV APPLE_MAPKIT_TOKEN=""
ENV PYTHONUNBUFFERED=1

# Expose the Flask/Aiohttp port
EXPOSE 8080

# Command to run the server
CMD ["python", "-m", "server.app"]
# ---------------------------------------------------