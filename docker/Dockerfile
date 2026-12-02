# Один образ на обе службы: asr (порт 8080) и diar (порт 8081).
# Модели диаризации монтируются томом (./models), веса GigaAM кэшируются в /models/hf.
FROM python:3.12-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg libsndfile1 curl ca-certificates \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY asr/requirements.txt /tmp/asr.txt
COPY diar/requirements.txt /tmp/diar.txt
RUN pip install --no-cache-dir -r /tmp/asr.txt -r /tmp/diar.txt

COPY asr/ /app/asr/
COPY diar/ /app/diar/

ENV PYTHONUNBUFFERED=1 \
    OMP_NUM_THREADS=2 \
    GIGAAM_MODEL=gigaam-v3-e2e-ctc \
    GIGAAM_QUANTIZATION=int8 \
    DIAR_MODELS_DIR=/models \
    DIAR_JOBS_DIR=/var/lib/gigaam-diar/jobs

EXPOSE 8080 8081
CMD ["uvicorn", "asr.gigaam_server:app", "--host", "0.0.0.0", "--port", "8080"]
