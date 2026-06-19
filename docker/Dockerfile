FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1

# ffmpeg for TTS transcoding to MP3 (Gemini/Piper outputs)
# libsndfile1 is used by some audio libraries; piper-tts ships in pip
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ffmpeg \
        libsndfile1 \
        curl \
        ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY docker/healthcheck.sh /usr/local/bin/otto-healthcheck
RUN chmod +x /usr/local/bin/otto-healthcheck
COPY server/pyproject.toml /app/pyproject.toml
COPY server/otto_voice /app/otto_voice
RUN pip install --no-cache-dir .

# Optional dev/runtime extras for backends
RUN pip install --no-cache-dir \
        "openwakeword>=0.6" \
        "onnxruntime>=1.17" \
        "pychromecast>=14.0" \
        "google-genai>=0.5" \
        "elevenlabs>=1.5" \
    || true

# openWakeWord needs its shared feature models (melspectrogram +
# speech-embedding, plus the VAD) to run ANY wake-word model. They are
# NOT shipped in the pip wheel — they're fetched at runtime via
# download_models(). Bake them into the image so the wake engine can load
# offline at startup instead of failing with NO_SUCHFILE on
# resources/models/melspectrogram.onnx.
RUN python -c "import openwakeword.utils as u; u.download_models()"

VOLUME ["/config", "/logs", "/models"]

# 8765 ingest WS · 8766 control API · 8767 media · 8768 control web console
EXPOSE 8765 8766 8767 8768

HEALTHCHECK --interval=15s --timeout=5s --start-period=30s --retries=3 \
    CMD ["/usr/local/bin/otto-healthcheck"]

ENTRYPOINT ["otto-voice"]
