"""HTTP-служба распознавания речи GigaAM v4 (INT8 ONNX, ru+en).

Запуск: uvicorn gigaam_server:app --host <адрес> --port 8080
Проверка: curl -s localhost:8080/health
Файл назван с подчёркиванием намеренно: uvicorn импортирует его как модуль, дефис в имени недопустим.

Два маршрута распознавания:
  POST /transcribe                — родной: multipart + заголовок X-ASR-Key, опции timestamps/vad.
  POST /v1/audio/transcriptions   — OpenAI-совместимый: им ходит любой OpenAI-клиент,
                                    включая прокси LiteLLM (но см. docs/LITELLM.md: через прокси
                                    проходит только поле text).
Ключ принимается и как X-ASR-Key, и как Authorization: Bearer.
Длинные записи на OpenAI-маршруте автоматически идут через VAD: клиент шлюза не может передать
опцию vad, а модель принимает не больше 20-30 с за один инференс.
"""
from __future__ import annotations

import asyncio
import io
import logging
import os
import shutil
import secrets
import subprocess
import tempfile
import threading
import time
from pathlib import Path

import numpy as np
import onnx_asr
import soundfile as sf
from fastapi import FastAPI, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse

MODEL = os.environ.get("GIGAAM_MODEL", "gigaam-v4-e2e-ctc")
QUANT = os.environ.get("GIGAAM_QUANTIZATION", "int8")
API_KEY = os.environ.get("GIGAAM_API_KEY", "")          # пусто = без проверки (только для локалхоста)
MAX_BYTES = int(os.environ.get("GIGAAM_MAX_BYTES", str(200 * 1024 * 1024)))
MAX_SECONDS = float(os.environ.get("GIGAAM_MAX_SECONDS", "1800"))   # длиннее — 413, не декодируем
FFMPEG_TIMEOUT = float(os.environ.get("GIGAAM_FFMPEG_TIMEOUT", "120"))
REQUIRE_KEY = os.environ.get("GIGAAM_REQUIRE_KEY", "").strip().lower() in {"1", "true", "yes"}

if REQUIRE_KEY and not API_KEY:
    raise RuntimeError("GIGAAM_REQUIRE_KEY=1, но GIGAAM_API_KEY пуст — сервис не поднимаем")
VAD_OVER_S = float(os.environ.get("GIGAAM_VAD_OVER_S", "25"))   # с этой длительности включаем VAD сами
TARGET_SR = 16000

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("gigaam")
if not API_KEY:
    log.warning("GIGAAM_API_KEY пуст: проверка ключа выключена, эндпоинт открыт")

app = FastAPI(title="GigaAM v4 ASR", version="1.2")
_lock = threading.Lock()                                # модель одна: считаем по одному запросу
_stats: dict[str, object] = {"requests": 0, "audio_s": 0.0, "elapsed_s": 0.0, "rtfx": None}


def _load_model():
    t0 = time.time()
    m = onnx_asr.load_model(MODEL, quantization=QUANT)
    log.info("модель %s (%s) загружена за %.1f с", MODEL, QUANT, time.time() - t0)
    return m


model = _load_model()

_vad_model = None                                       # имя переменной не должно совпадать с именем функции


def _get_vad():
    """Silero VAD для длинных записей: модель принимает не больше 20-30 с за раз."""
    global _vad_model
    if _vad_model is None:
        t0 = time.time()
        _vad_model = onnx_asr.load_vad("silero")
        log.info("VAD silero загружен за %.1f с", time.time() - t0)
    return _vad_model


def _decode_ffmpeg(raw: bytes, first_error: Exception) -> tuple[np.ndarray, float]:
    """Контейнеры, которых нет у libsndfile (m4a/aac — формат голосовых заметок iOS), гонит ffmpeg."""
    if shutil.which("ffmpeg") is None:
        raise RuntimeError(f"{first_error}; ffmpeg не установлен, перекодировать нечем") from first_error
    with tempfile.TemporaryDirectory(prefix="gigaam-in-") as work:
        src, dst = Path(work) / "in.bin", Path(work) / "out.wav"
        src.write_bytes(raw)
        proc = subprocess.run(
            ["ffmpeg", "-y", "-loglevel", "error", "-i", str(src),
             "-ac", "1", "-ar", str(TARGET_SR), "-f", "wav", str(dst)],
            capture_output=True, text=True, timeout=FFMPEG_TIMEOUT)
        if proc.returncode != 0 or not dst.exists():
            raise RuntimeError(f"{first_error}; ffmpeg: {proc.stderr.strip()[:200]}") from first_error
        return sf.read(str(dst), dtype="float32", always_2d=True)


def _decode(raw: bytes) -> tuple[np.ndarray, float]:
    """Любой формат, который читает libsndfile (wav/mp3/ogg/flac) -> моно float32 16 кГц.

    m4a/aac (голосовые заметки iOS) libsndfile не читает — такие файлы отдаём ffmpeg.
    """
    try:
        data, sr = sf.read(io.BytesIO(raw), dtype="float32", always_2d=True)
    except Exception as exc:  # noqa: BLE001 — причину показываем целиком в ответе
        data, sr = _decode_ffmpeg(raw, exc)
    mono = data.mean(axis=1)
    if sr != TARGET_SR:
        n = int(len(mono) * TARGET_SR / sr)
        mono = np.interp(np.linspace(0, len(mono) - 1, n), np.arange(len(mono)), mono).astype(np.float32)
    return mono, len(mono) / TARGET_SR


def _words(tokens: list[str] | None, times: list[float] | None, offset: float = 0.0) -> list[dict]:
    """Токены CTC-BPE -> слова с временами.

    В GigaAM (v3 и v4 CTC) пробел — отдельный токен `▁`, а не префикс следующего,
    поэтому границу слова задаёт именно он (и токены, начинающиеся с пробела, тоже
    считаем границей).

    offset нужен для сегментов VAD: там времена токенов отсчитываются от начала
    сегмента, а наружу мы отдаём абсолютное время записи.
    """
    out: list[dict] = []
    cur, start, last, brk = "", None, 0.0, False
    for tok, t in zip(tokens or [], times or []):
        if not tok.strip():                              # токен-пробел = конец слова
            if cur:
                out.append({"start": round(offset + (start or 0.0), 2), "end": round(offset + last, 2), "text": cur})
                cur, start = "", None
            brk = True
            last = t
            continue
        if cur and (brk or tok.startswith(" ")):
            out.append({"start": round(offset + (start or 0.0), 2), "end": round(offset + last, 2), "text": cur})
            cur, start = "", None
        brk = False
        if cur == "":
            start = t
        cur += tok.strip()
        last = t
    if cur:
        out.append({"start": round(offset + (start or 0.0), 2), "end": round(offset + last, 2), "text": cur})
    return out


def _check(key: str | None, authorization: str | None = None) -> None:
    """Ключ либо в X-ASR-Key (прямой доступ), либо в заголовке с Bearer (через шлюз)."""
    if not API_KEY:
        return
    token = key
    if not token and authorization:
        scheme, _, value = authorization.partition(" ")
        if scheme.lower() == "bearer":
            token = value.strip()
    if not token or not secrets.compare_digest(token, API_KEY):
        raise HTTPException(status_code=401, detail="неверный ключ")


def _recognize(raw: bytes, vad: bool, timestamps: bool) -> dict:
    """Общее ядро: байты файла -> результат распознавания (без HTTP-обвязки)."""
    if not raw:
        raise HTTPException(status_code=400, detail="пустой файл")
    if len(raw) > MAX_BYTES:
        raise HTTPException(status_code=413, detail=f"файл больше {MAX_BYTES} байт")
    try:
        mono, duration = _decode(raw)
    except Exception:                                    # noqa: BLE001
        log.exception("не удалось декодировать аудио (%d байт)", len(raw))
        raise HTTPException(status_code=415,
                            detail="не удалось декодировать аудио: формат не поддерживается") from None
    if duration > MAX_SECONDS:                           # защита от «часов в 200 МБ»
        raise HTTPException(status_code=413,
                            detail=f"аудио {duration/60:.0f} мин длиннее лимита {MAX_SECONDS/60:.0f} мин")

    if not vad and duration > VAD_OVER_S:
        vad = True                                       # длинное аудио без VAD не пройдёт одним инференсом
        log.info("аудио %.1f с > %.0f с — включаю VAD автоматически", duration, VAD_OVER_S)

    t0 = time.time()
    with _lock:                                          # сериализуем доступ к модели
        adapter = model
        if vad:
            adapter = adapter.with_vad(_get_vad())
        if timestamps:
            adapter = adapter.with_timestamps()
        result = adapter.recognize(mono, sample_rate=TARGET_SR)

        if vad:                                          # итератор сегментов (VAD+таймстемпы тоже сюда)
            segments: list[dict] = []
            seg_words: list[dict] = []
            for s in result:
                seg = {"start": round(s.start, 2), "end": round(s.end, 2), "text": s.text}
                if timestamps:                           # времена токенов внутри сегмента — от его начала
                    words_in_seg = _words(getattr(s, "tokens", None), getattr(s, "timestamps", None), offset=s.start)
                    if words_in_seg:
                        seg["words"] = words_in_seg
                        seg_words.extend(words_in_seg)
                segments.append(seg)
            payload: dict = {"text": " ".join(s["text"] for s in segments).strip(),
                             "segments": segments}
            if timestamps:
                payload["words"] = seg_words          # плоский список для verbose_json
        elif timestamps:                                 # TimestampedResult: text + tokens + timestamps
            words = _words(result.tokens, result.timestamps)
            payload = {"text": result.text, "words": words}
            if words:                                    # один проход = один сегмент: держим контракт segments
                payload["segments"] = [{"start": words[0]["start"], "end": words[-1]["end"],
                                        "text": result.text.strip(), "words": words}]
        else:
            payload = {"text": result}
    elapsed = time.time() - t0

    _stats["requests"] = int(_stats["requests"]) + 1
    _stats["audio_s"] = float(_stats["audio_s"]) + duration
    _stats["elapsed_s"] = float(_stats["elapsed_s"]) + elapsed
    rtfx = round(duration / elapsed, 2) if elapsed else None
    _stats["rtfx"] = rtfx
    log.info("распознано %.1f с за %.2f с (RTFx %.2f)%s", duration, elapsed, rtfx or 0,
             ", VAD" if vad else "")
    payload.update({"duration_s": round(duration, 2), "elapsed_s": round(elapsed, 2), "rtfx": rtfx})
    return payload


@app.get("/health")
def health():
    return {
        "status": "ok",
        "model": MODEL,
        "quantization": QUANT,
        "requests": _stats["requests"],
        "audio_s_total": round(float(_stats["audio_s"]), 2),
        "elapsed_s_total": round(float(_stats["elapsed_s"]), 2),
        "rtfx_last": _stats["rtfx"],
    }


async def _read_limited(request: Request, file: UploadFile) -> bytes:
    """Не тянем тело целиком, если размер известен и уже превышает лимит."""
    length = (request.headers.get("content-length") or "").strip()
    if length.isdigit() and int(length) > MAX_BYTES + 1024 * 1024:
        raise HTTPException(status_code=413, detail=f"файл больше {MAX_BYTES} байт")
    raw = await file.read()
    if len(raw) > MAX_BYTES:
        raise HTTPException(status_code=413, detail=f"файл больше {MAX_BYTES} байт")
    return raw


@app.post("/transcribe")
async def transcribe(
    request: Request,
    file: UploadFile = File(...),
    timestamps: bool = Form(False),
    vad: bool = Form(False),
    x_asr_key: str | None = Header(default=None),
    authorization: str | None = Header(default=None),
):
    """Родной маршрут: те же возможности, что были, плюс приём ключа как Bearer."""
    _check(x_asr_key, authorization)
    raw = await _read_limited(request, file)
    return JSONResponse(await asyncio.to_thread(_recognize, raw, vad, timestamps))


@app.post("/v1/audio/transcriptions")
async def openai_transcriptions(
    request: Request,
    file: UploadFile = File(...),
    model_name: str = Form("", alias="model"),
    language: str = Form(""),                            # принимаем и игнорируем: язык у модели один
    response_format: str = Form("json"),
    prompt: str = Form(""),                              # подсказка-словарь: у GigaAM не используется
    x_asr_key: str | None = Header(default=None),
    authorization: str | None = Header(default=None),
):
    """OpenAI-совместимый маршрут — им ходит LiteLLM. Отдаём {"text": ...} (json/verbose_json)."""
    _check(x_asr_key, authorization)
    if response_format not in ("json", "text", "verbose_json"):
        raise HTTPException(status_code=400,
                            detail="response_format: json | text | verbose_json")
    raw = await _read_limited(request, file)
    result = await asyncio.to_thread(_recognize, raw, False, response_format == "verbose_json")
    if response_format == "text":
        from fastapi.responses import PlainTextResponse
        return PlainTextResponse(result["text"])
    if response_format == "verbose_json":
        return JSONResponse({"task": "transcribe", "language": language or "ru",
                             "duration": result["duration_s"], "text": result["text"],
                             "segments": result.get("segments") or [],
                             "words": result.get("words") or []})
    return JSONResponse({"text": result["text"]})
