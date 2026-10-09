# Ubuntu, а не python:slim (Debian): лише тут є рантайм Intel OpenCL (intel-opencl-icd), через який OpenVINO
# рахує детекцію авто на вбудованій відеокарті Intel. Без /dev/dri у контейнері детектор сам переходить на CPU.
FROM ubuntu:24.04

# ffmpeg — перевірка RTSP-адреси камери перед збереженням (POST /api/cameras/test);
# libcairo2 і шрифт DejaVu — план двору в PNG для Telegram-бота (cairosvg; без шрифту не буде підписів місць)
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        python3 python3-venv libglib2.0-0 ffmpeg intel-opencl-icd ocl-icd-libopencl1 libcairo2 fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*
RUN python3 -m venv /venv
ENV PATH=/venv/bin:$PATH

WORKDIR /app
# Залежності — окремим шаром до коду: Docker кешує його, і деплой без змін у pyproject.toml не качає їх заново
# (OpenVINO, OpenCV, ONNX Runtime — сотні МБ і кілька хвилин на сервері).
COPY pyproject.toml ./
RUN python -c "import tomllib; print('\n'.join(tomllib.load(open('pyproject.toml', 'rb'))['project']['dependencies']))" \
        > /tmp/requirements.txt \
    && pip install --no-cache-dir -r /tmp/requirements.txt
COPY src ./src
COPY configs ./configs
RUN pip install --no-cache-dir --no-deps -e .

ENV PYTHONUNBUFFERED=1 OCCUPANCY_CONFIG=/app/configs/default.yaml DATA_DIR=/data
