FROM python:3.12-slim

# ffmpeg — склейка видео и MP3; deno — JS-движок, который нужен yt-dlp для YouTube
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
 && rm -rf /var/lib/apt/lists/*
COPY --from=denoland/deno:bin /deno /usr/local/bin/deno

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY bot.py .

ENV LISTEN=0.0.0.0 PYTHONUNBUFFERED=1
# при каждом запуске обновляем yt-dlp: сайты часто меняются
CMD ["sh", "-c", "pip install -q --no-cache-dir -U 'yt-dlp[default]' ; exec python bot.py"]
