FROM python:3.12-slim


RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg ca-certificates curl \
    && rm -rf /var/lib/apt/lists/*
RUN curl -fsSL https://deb.nodesource.com/setup_24.x | bash - \
    && apt-get install -y --no-install-recommends nodejs \
    && rm -rf /var/lib/apt/lists/* \
    && node --version
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
RUN pip install --no-cache-dir --force-reinstall \
        "$(grep -i '^bgutil-ytdlp-pot-provider' requirements.txt)" \
    && python -c "import yt_dlp_plugins.extractor.getpot_bgutil_http as m; from yt_dlp_plugins.extractor.getpot_bgutil import __version__ as v; print('bgutil http provider:', m.__name__, v)" \
    && node --version

COPY bot.py .

RUN useradd -m -u 1000 botuser \
    && mkdir -p /app/downloads \
    && chown -R botuser:botuser /app
USER botuser

# -u keeps logging unbuffered so `railway logs` shows output in real time
CMD ["python", "-u", "bot.py"]
