FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8765

# 安装中文字体与基础工具（ASS 字幕烧录与片头卡片依赖中文字体）
RUN apt-get update && apt-get install -y --no-install-recommends \
    fonts-noto-cjk \
    fontconfig \
    && fc-cache -fv \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt /app/
RUN pip install --no-cache-dir -r requirements.txt

COPY run.py /app/
COPY app /app/app

RUN mkdir -p /app/data/projects /app/data/voice_samples

EXPOSE 8765

VOLUME ["/app/data"]

CMD ["sh", "-c", "python run.py --host 0.0.0.0 --port ${PORT:-8765}"]
