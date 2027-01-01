FROM python:3.15-slim

# ffmpeg decodes the mp3 files (only needed for non-WAV audio)
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY sipfrank ./sipfrank
COPY audio-examples ./audio
COPY config.example.toml ./config.toml

USER nobody
EXPOSE 5060/udp 10000-10999/udp
ENTRYPOINT ["python", "-m", "sipfrank"]
CMD ["-c", "/app/config.toml"]
