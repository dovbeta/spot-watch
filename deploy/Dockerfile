# Ubuntu, а не python:slim (Debian): лише тут є рантайм Intel OpenCL (intel-opencl-icd), через який OpenVINO
# рахує детекцію авто на вбудованій відеокарті Intel. Без /dev/dri у контейнері детектор сам переходить на CPU.
FROM ubuntu:24.04

# ffmpeg — перевірка RTSP-адреси камери перед збереженням (POST /api/cameras/test)
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        python3 python3-venv libglib2.0-0 ffmpeg intel-opencl-icd ocl-icd-libopencl1 \
    && rm -rf /var/lib/apt/lists/*
RUN python3 -m venv /venv
ENV PATH=/venv/bin:$PATH

WORKDIR /app
COPY pyproject.toml ./
COPY src ./src
COPY configs ./configs
RUN pip install --no-cache-dir -e .

ENV PYTHONUNBUFFERED=1 OCCUPANCY_CONFIG=/app/configs/default.yaml DATA_DIR=/data
