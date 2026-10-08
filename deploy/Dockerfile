FROM python:3.11-slim

# ffmpeg — перевірка RTSP-адреси камери перед збереженням (POST /api/cameras/test)
RUN apt-get update && apt-get install -y --no-install-recommends libglib2.0-0 ffmpeg \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml ./
COPY src ./src
COPY configs ./configs
RUN pip install --no-cache-dir -e .

ENV PYTHONUNBUFFERED=1 OCCUPANCY_CONFIG=/app/configs/default.yaml DATA_DIR=/data
