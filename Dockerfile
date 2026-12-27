FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8765

# 安装 FFmpeg、HEIC 原生解码库、中文字体与健康检查工具
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    libheif1 \
    fonts-noto-cjk \
    fontconfig \
    curl \
    && fc-cache -fv \
    && rm -rf /var/lib/apt/lists/*

# 创建非 root 运行账号，加固容器安全边界
RUN useradd -m -u 10001 -s /bin/sh studio

WORKDIR /app

COPY requirements.txt /app/
RUN pip install --no-cache-dir -r requirements.txt

COPY run.py /app/
COPY app /app/app

RUN mkdir -p /app/data/projects /app/data/voice_samples /app/data/avatars \
    && chown -R studio:studio /app

USER studio

EXPOSE 8765

VOLUME ["/app/data"]

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD curl -fsS "http://127.0.0.1:${PORT:-8765}/api/settings" >/dev/null || exit 1

CMD ["sh", "-c", "python run.py --host 0.0.0.0 --port ${PORT:-8765}"]
