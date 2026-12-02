"""GigaAM-diar: диаризация спикеров + транскрипция на CPU.

Один процесс умеет две вещи:
  1. Синхронный OpenAI-совместимый маршрут — для коротких файлов (так его видит LiteLLM).
  2. Асинхронные задачи — для файлов до нескольких часов: POST /v1/jobs -> GET /v1/jobs/{id}.

Движки:
  * ASR — GigaAM v3 e2e CTC (int8, onnx-asr) + silero VAD;
  * диаризация — sherpa-onnx: pyannote segmentation-3.0 + 3dspeaker campplus + AHC.

Число спикеров: если задано (form-поле speakers), кластеризация идёт по нему;
если нет — по порогу сходства (threshold), затем чистка кластеров.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import secrets
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any

import numpy as np
import onnx_asr
import sherpa_onnx
import soundfile as sf
from fastapi import FastAPI, File, Form, Header, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, PlainTextResponse

# ---------------------------------------------------------------- настройки
MODEL = os.environ.get("GIGAAM_MODEL", "gigaam-v3-e2e-ctc")
QUANT = os.environ.get("GIGAAM_QUANTIZATION", "int8")
TARGET_SR = 16000
API_KEY = os.environ.get("GIGAAM_API_KEY", "")          # legacy-токен: шлюз и эксплуатация
ADMIN_TOKEN = os.environ.get("GIGAAM_ADMIN_TOKEN", "") or API_KEY   # /admin/*: выдача и отзыв ключей

MODELS_DIR = Path(os.environ.get("DIAR_MODELS_DIR", Path(__file__).resolve().parent / "models"))
SEG_MODEL = os.environ.get("DIAR_SEG_MODEL", str(MODELS_DIR / "pyannote-segmentation-3.0" / "model.onnx"))
EMB_MODEL = os.environ.get("DIAR_EMB_MODEL", str(MODELS_DIR / "3dspeaker_campplus_en_voxceleb_16k.onnx"))

DEFAULT_THRESHOLD = float(os.environ.get("DIAR_THRESHOLD", "0.65"))
MIN_CLUSTER_SEC = float(os.environ.get("DIAR_MIN_CLUSTER_SEC", "15.0"))   # 3 с плодило «спикеров» из шума
MERGE_COS = float(os.environ.get("DIAR_MERGE_COS", "0.80"))
MAX_SPEAKERS = int(os.environ.get("DIAR_MAX_SPEAKERS", "12"))
VAD_OVER_S = float(os.environ.get("GIGAAM_VAD_OVER_S", "25"))

MAX_SYNC_SEC = float(os.environ.get("DIAR_MAX_SYNC_SEC", "1200"))     # 20 мин: длиннее — через /v1/jobs
MAX_UPLOAD_MB = float(os.environ.get("DIAR_MAX_UPLOAD_MB", "600"))
JOBS_DIR = Path(os.environ.get("DIAR_JOBS_DIR", Path(__file__).resolve().parent / "jobs"))
KEEP_HOURS = float(os.environ.get("DIAR_KEEP_HOURS", "48"))
STATS_KEEP_DAYS = int(os.environ.get("DIAR_STATS_KEEP_DAYS", "90"))
TZ_OFFSET_HOURS = int(os.environ.get("DIAR_TZ_OFFSET_HOURS", "3"))   # сутки в статистике — по Москве
MAX_HOURS = float(os.environ.get("DIAR_MAX_HOURS", "6"))

# Роль экземпляра: два процесса на двух портах с разными сетевыми границами.
#   sync — только OpenAI-маршрут для LiteLLM (порт 8081, доступ лишь шлюзу);
#   api  — только асинхронные задачи для внешних потребителей (порт 8082, токен + ACL);
#   all  — оба набора (локальная отладка).
ROLE = os.environ.get("DIAR_ROLE", "all").strip().lower()
if ROLE not in {"all", "sync", "api"}:
    raise SystemExit(f"DIAR_ROLE должен быть all|sync|api, получено {ROLE!r}")
SYNC_ENABLED = ROLE in {"all", "sync"}
API_ENABLED = ROLE in {"all", "api"}

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("gigaam-diar")

asr = vad = embedder = None

app = FastAPI(
    title="GigaAM diarization API",
    version="1.1",
    summary="Транскрипция русской речи с разделением спикеров (CPU, ONNX)",
    description=(
        "Два маршрута: короткий синхронный (OpenAI-совместимый) и асинхронные задачи "
        "для длинных записей. Спикеры помечаются `SPEAKER_00…`; число спикеров можно "
        "передать явно (`speakers`) или оставить на авто-определение по порогу."
    ),
    license_info={"name": "MIT", "url": "https://github.com/alrogdev/voice-ru"},
    docs_url="/docs" if API_ENABLED else None,
    redoc_url="/redoc" if API_ENABLED else None,
    openapi_url="/openapi.json" if API_ENABLED else None,
)
CORS_ORIGINS = [o.strip() for o in os.environ.get("DIAR_CORS_ORIGINS", "").split(",") if o.strip()]
if CORS_ORIGINS:                                  # браузерная админка — отдельный origin
    app.add_middleware(
        CORSMiddleware, allow_origins=CORS_ORIGINS,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "X-ASR-Key"],
        max_age=600,
    )

_lock = threading.Lock()                  # одна модель ASR/диаризации на процесс
_stats: dict[str, Any] = {"sync": 0, "jobs": 0, "audio_s": 0.0, "elapsed_s": 0.0}

# ---------------------------------------------------------------- модели
def _load_models() -> None:
    global asr, vad, embedder
    t0 = time.time()
    asr = onnx_asr.load_model(MODEL, quantization=QUANT)
    vad = onnx_asr.load_vad("silero")
    embedder = sherpa_onnx.SpeakerEmbeddingExtractor(
        sherpa_onnx.SpeakerEmbeddingExtractorConfig(model=EMB_MODEL)
    )
    log.info("модели загружены за %.1f с: %s (%s), diar=%s", time.time() - t0, MODEL, QUANT, Path(EMB_MODEL).name)


if not os.environ.get("DIAR_NO_MODELS"):      # DIAR_NO_MODELS=1 — только схема, без весов
    _load_models()


# ---------------------------------------------------------------- аудио
def _to_wav16k(src: Path, dst: Path) -> float:
    """Любой контейнер -> wav 16 кГц моно. Возвращает длительность в секундах."""
    if shutil.which("ffmpeg") is None:
        raise RuntimeError("ffmpeg не установлен")
    proc = subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-i", str(src), "-ac", "1", "-ar", str(TARGET_SR),
         "-c:a", "pcm_s16le", str(dst)],
        capture_output=True, text=True,
    )
    if proc.returncode != 0 or not dst.exists():
        raise RuntimeError(f"ffmpeg: {proc.stderr.strip()[:300]}")
    with sf.SoundFile(str(dst)) as f:
        return len(f) / f.samplerate


def _read_wav(path: Path) -> np.ndarray:
    data, sr = sf.read(str(path), dtype="float32", always_2d=True)
    if sr != TARGET_SR:
        raise RuntimeError(f"ожидался {TARGET_SR} Гц, получен {sr}")
    return data[:, 0]


# ---------------------------------------------------------------- ASR
def _words(tokens: list[str] | None, times: list[float] | None, offset: float = 0.0) -> list[dict]:
    """Токены CTC-BPE -> слова с абсолютными временами (см. gigaam_server.py)."""
    out: list[dict] = []
    cur, start, last, brk = "", None, 0.0, False
    for tok, t in zip(tokens or [], times or []):
        if not tok.strip():
            if cur:
                out.append({"start": round(offset + (start or 0.0), 2), "end": round(offset + last, 2), "text": cur})
                cur, start = "", None
            brk, last = True, t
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


def _transcribe(audio: np.ndarray) -> list[dict]:
    """GigaAM + VAD: сегменты с текстом, временами и словами. Вызывать под _lock."""
    adapter = asr.with_vad(vad)
    if len(audio) / TARGET_SR > VAD_OVER_S:
        result = adapter.with_timestamps().recognize(audio, sample_rate=TARGET_SR)
    else:                                              # покороче — один проход, слова отдельно
        r = asr.with_timestamps().recognize(audio, sample_rate=TARGET_SR)
        words = _words(r.tokens, r.timestamps)
        return [{"start": words[0]["start"] if words else 0.0,
                 "end": words[-1]["end"] if words else round(len(audio) / TARGET_SR, 2),
                 "text": (r.text or "").strip(), "words": words}]
    segments = []
    for s in result:
        segments.append({
            "start": round(s.start, 2), "end": round(s.end, 2),
            "text": (s.text or "").strip(),
            "words": _words(getattr(s, "tokens", None), getattr(s, "timestamps", None), offset=s.start),
        })
    return segments


# ---------------------------------------------------------------- диаризация
def _diar_cfg(speakers: int | None, threshold: float):
    return sherpa_onnx.OfflineSpeakerDiarizationConfig(
        segmentation=sherpa_onnx.OfflineSpeakerSegmentationModelConfig(
            pyannote=sherpa_onnx.OfflineSpeakerSegmentationPyannoteModelConfig(
                model=SEG_MODEL, window_shift_ratio=0.1),
        ),
        embedding=sherpa_onnx.SpeakerEmbeddingExtractorConfig(model=EMB_MODEL),
        clustering=sherpa_onnx.FastClusteringConfig(
            num_clusters=speakers if speakers else -1,
            threshold=threshold,
        ),
        min_duration_on=0.3,
        min_duration_off=0.5,
    )


def _embed(audio: np.ndarray, start: float, end: float) -> np.ndarray | None:
    a = int(start * TARGET_SR)
    b = int(end * TARGET_SR)
    if b - a < int(0.25 * TARGET_SR):
        return None
    st = embedder.create_stream()
    st.accept_waveform(TARGET_SR, audio[a:b])
    st.input_finished()
    if not embedder.is_ready(st):
        return None
    v = np.array(embedder.compute(st), dtype=np.float32)
    n = np.linalg.norm(v)
    return v / n if n else None


def _postprocess(raw: list[tuple[float, float, int]], audio: np.ndarray, speakers: int | None) -> tuple[list[tuple[float, float, int]], list[dict]]:
    """Чистка авто-кластеризации: мелкие кластеры -> ближайший крупный, затем слияние близких центроидов."""
    if not raw:
        return [], []
    durs: dict[int, float] = {}
    for s, e, k in raw:
        durs[k] = durs.get(k, 0.0) + (e - s)

    # 1) кластеры с речью меньше порога — обычно шум/«угу»: переносим в соседний по времени
    small = {k for k, d in durs.items() if d < MIN_CLUSTER_SEC}
    if speakers is None and small and len(small) < len(durs):
        fixed: list[tuple[float, float, int]] = []
        for i, (s, e, k) in enumerate(raw):
            if k in small:
                near = None
                for j in range(1, len(raw)):
                    for cand in (i - j, i + j):
                        if 0 <= cand < len(raw) and raw[cand][2] not in small:
                            near = raw[cand][2]
                            break
                    if near is not None:
                        break
                k = near if near is not None else k
            fixed.append((s, e, k))
        raw = fixed

    # 2) слияние кластеров с близкими центроидами (лечит переразбиение авто-порога)
    if speakers is None and MERGE_COS < 1.0:
        keys = sorted({k for _, _, k in raw})
        cents: dict[int, np.ndarray] = {}
        for k in keys:
            vecs = []
            for s, e, kk in raw:
                if kk != k:
                    continue
                v = _embed(audio, s, e)
                if v is not None:
                    vecs.append(v)
                if len(vecs) >= 12:                # хватает для центроида, не считаем всё
                    break
            if vecs:
                c = np.mean(vecs, axis=0)
                n = np.linalg.norm(c)
                if n:
                    cents[k] = c / n
        parent = {k: k for k in keys}

        def find(x: int) -> int:
            while parent[x] != x:
                x = parent[x]
            return x

        for i, a in enumerate(keys):
            for b in keys[i + 1:]:
                if a in cents and b in cents and float(np.dot(cents[a], cents[b])) > MERGE_COS:
                    ra, rb = find(a), find(b)
                    if ra != rb:
                        parent[rb] = ra
        raw = [(s, e, find(k)) for s, e, k in raw]

    # 3) если кластеров всё равно больше MAX_SPEAKERS — принудительно ограничиваем
    keys = sorted({k for _, _, k in raw})
    info = []
    for k in keys:
        d = sum(e - s for s, e, kk in raw if kk == k)
        n = sum(1 for _, _, kk in raw if kk == k)
        info.append({"cluster": k, "speech_s": round(d, 1), "segments": n})
    if len(keys) > MAX_SPEAKERS:
        ranking = {k: i for i, k in enumerate(sorted(keys, key=lambda x: -sum(e - s for s, e, kk in raw if kk == x)))}
        raw = [(s, e, ranking[k] if ranking[k] < MAX_SPEAKERS else MAX_SPEAKERS - 1) for s, e, k in raw]

    # 4) перенумеровать по первому появлению: SPEAKER_00, SPEAKER_01, ...
    order: dict[int, int] = {}
    out = []
    for s, e, k in raw:
        if k not in order:
            order[k] = len(order)
        out.append((s, e, order[k]))
    return out, info


def _diarize(audio: np.ndarray, speakers: int | None, threshold: float) -> tuple[list[tuple[float, float, int]], dict]:
    cfg = _diar_cfg(speakers, threshold)
    if not cfg.validate():
        raise RuntimeError("конфиг диаризации не прошёл валидацию")
    t0 = time.time()
    sd = sherpa_onnx.OfflineSpeakerDiarization(cfg)
    res = sd.process(audio).sort_by_start_time()
    raw = [(float(r.start), float(r.end), int(r.speaker)) for r in res]
    elapsed = time.time() - t0
    segs, info = _postprocess(raw, audio, speakers)
    return segs, {
        "clusters_found": len({k for _, _, k in raw}),
        "threshold": threshold,
        "speakers_requested": speakers,
        "diar_elapsed_s": round(elapsed, 1),
        "clusters": info,
    }


# ---------------------------------------------------------------- сборка результата
def _assign(segments: list[dict], turns: list[tuple[float, float, int]]) -> list[dict]:
    """Каждому сегменту ASR — спикер по максимальному перекрытию с репликами диаризации."""
    out = []
    for seg in segments:
        best, best_ov = None, 0.0
        for s, e, k in turns:
            ov = min(seg["end"], e) - max(seg["start"], s)
            if ov > best_ov:
                best, best_ov = k, ov
        if best is None:                              # нет перекрытия: берём ближайшую по времени реплику
            mid = (seg["start"] + seg["end"]) / 2
            best = min(turns, key=lambda t: abs((t[0] + t[1]) / 2 - mid))[2] if turns else 0
        seg = {**seg, "speaker": f"SPEAKER_{best:02d}"}
        out.append(seg)
    return out


def _merge(segments: list[dict], gap: float = 1.5) -> list[dict]:
    """Склеить соседние сегменты одного спикера (и близкие по времени) в реплики."""
    merged: list[dict] = []
    for seg in segments:
        if (merged and merged[-1]["speaker"] == seg["speaker"]
                and seg["start"] - merged[-1]["end"] <= gap):
            merged[-1]["end"] = seg["end"]
            merged[-1]["text"] = (merged[-1]["text"] + " " + seg["text"]).strip()
            merged[-1]["words"].extend(seg.get("words") or [])
        else:
            merged.append({**seg, "words": list(seg.get("words") or [])})
    return merged


def _render_text(segments: list[dict]) -> str:
    lines, cur, buf = [], None, []
    for seg in segments:
        if seg["speaker"] != cur:
            if buf:
                lines.append(f"{cur}: {' '.join(buf)}")
            cur, buf = seg["speaker"], [seg["text"]]
        else:
            buf.append(seg["text"])
    if buf:
        lines.append(f"{cur}: {' '.join(buf)}")
    return "\n".join(lines)


def _srt(segments: list[dict]) -> str:
    def ts(t: float) -> str:
        h, m, s = int(t // 3600), int(t % 3600 // 60), t % 60
        return f"{h:02d}:{m:02d}:{s:06.3f}".replace(".", ",")

    return "\n".join(
        f"{i}\n{ts(s['start'])} --> {ts(s['end'])}\n{s['speaker']}: {s['text']}\n"
        for i, s in enumerate(segments, 1)
    )


def _rttm(turns: list[tuple[float, float, int]]) -> str:
    return "".join(
        f"SPEAKER audio 1 {s:.3f} {e - s:.3f} <NA> <NA> SPEAKER_{k:02d} <NA> <NA>\n"
        for s, e, k in turns
    )


def process_file(path: Path, speakers: int | None, threshold: float) -> dict:
    """Полный проход: декод -> диаризация -> ASR -> назначение спикеров.

    Декод идёт без блокировки (ffmpeg), модели — под _lock: один процесс обслуживает
    и синхронный маршрут, и очередь задач.
    """
    t0 = time.time()
    with tempfile.TemporaryDirectory(prefix="diar-") as work:
        wav = Path(work) / "in.wav"
        duration = _to_wav16k(path, wav)
        if duration > MAX_HOURS * 3600:
            raise RuntimeError(f"запись {duration / 3600:.1f} ч длиннее лимита {MAX_HOURS:.0f} ч")
        audio = _read_wav(wav)
    with _lock:
        turns, diar_meta = _diarize(audio, speakers, threshold)
        segments = _merge(_assign(_transcribe(audio), turns))
    elapsed = time.time() - t0
    speakers_detected = sorted({s["speaker"] for s in segments})
    result = {
        "task": "transcribe",
        "duration": round(duration, 2),
        "speakers_detected": len(speakers_detected),
        "speaker_labels": speakers_detected,
        "segments": [{"start": s["start"], "end": s["end"], "speaker": s["speaker"],
                      "text": s["text"], "words": s["words"]} for s in segments],
        "turns": [{"start": s, "end": e, "speaker": f"SPEAKER_{k:02d}"} for s, e, k in turns],
        "text": _render_text(segments),
        "diarization": diar_meta,
        "elapsed_s": round(elapsed, 1),
        "rtf": round(elapsed / duration, 3) if duration else None,
    }
    return result


# ---------------------------------------------------------------- очередь задач
def _db() -> sqlite3.Connection:
    JOBS_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(JOBS_DIR / "jobs.db", timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("""CREATE TABLE IF NOT EXISTS jobs(
        id TEXT PRIMARY KEY, status TEXT, filename TEXT, speakers INTEGER, threshold REAL,
        created REAL, started REAL, finished REAL, duration REAL, speakers_detected INTEGER,
        error TEXT, dir TEXT, key_id TEXT, retry_count INTEGER DEFAULT 0)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS api_keys(
        id TEXT PRIMARY KEY, name TEXT NOT NULL, owner TEXT, token_hash TEXT NOT NULL UNIQUE,
        created REAL NOT NULL, revoked_at REAL, max_jobs_per_day INTEGER,
        max_hours_per_day REAL, note TEXT)""")
    for ddl in ("ALTER TABLE jobs ADD COLUMN key_id TEXT",       # старые базы
                "ALTER TABLE jobs ADD COLUMN retry_count INTEGER DEFAULT 0"):
        try:
            conn.execute(ddl)
        except sqlite3.OperationalError:
            pass
    conn.execute("""CREATE TABLE IF NOT EXISTS api_requests(
        id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, key_id TEXT, route TEXT,
        method TEXT, status INTEGER, duration_ms INTEGER, job_id TEXT)""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_api_requests_ts ON api_requests(ts)")
    return conn


def _worker() -> None:
    while True:
        try:
            with _db() as conn:
                row = conn.execute("SELECT * FROM jobs WHERE status='queued' ORDER BY created LIMIT 1").fetchone()
            if not row:
                _job_wakeup.wait(timeout=5)
                _job_wakeup.clear()
                continue
            job_dir = Path(row["dir"])
            src = job_dir / "source"
            with _db() as conn:                        # захват атомарный: второй воркер задачу не возьмёт
                claimed = conn.execute("UPDATE jobs SET status='running', started=? WHERE id=? AND status='queued'",
                                       (time.time(), row["id"])).rowcount
            if not claimed:
                continue
            log.info("задача %s: старт (%s)", row["id"], row["filename"])
            try:
                result = process_file(src, row["speakers"], row["threshold"])
                (job_dir / "result.json").write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
                (job_dir / "result.txt").write_text(result["text"], encoding="utf-8")
                (job_dir / "result.srt").write_text(_srt(result["segments"]), encoding="utf-8")
                (job_dir / "result.rttm").write_text(_rttm([(t["start"], t["end"], int(t["speaker"][-2:])) for t in result["turns"]]), encoding="utf-8")
                with _db() as conn:
                    conn.execute("UPDATE jobs SET status='done', finished=?, duration=?, speakers_detected=? WHERE id=?",
                                 (time.time(), result["duration"], result["speakers_detected"], row["id"]))
                _stats["jobs"] += 1
                _stats["audio_s"] = float(_stats["audio_s"]) + result["duration"]
                _stats["elapsed_s"] = float(_stats["elapsed_s"]) + result["elapsed_s"]
                log.info("задача %s: готово, %.0f с аудио за %.0f с", row["id"], result["duration"], result["elapsed_s"])
            except Exception as exc:                  # noqa: BLE001
                log.exception("задача %s упала", row["id"])
                attempt = int(row["retry_count"] or 0) + 1
                with _db() as conn:                    # не больше двух повторов, иначе задача зациклится
                    if attempt > 2:
                        conn.execute("UPDATE jobs SET status='failed', finished=?, error=?, retry_count=? WHERE id=?",
                                     (time.time(), f"{str(exc)[:480]} (попыток: {attempt})", attempt, row["id"]))
                    else:
                        conn.execute("UPDATE jobs SET status='queued', started=NULL, retry_count=?, error=? WHERE id=?",
                                     (attempt, str(exc)[:500], row["id"]))
                        _job_wakeup.set()
            finally:
                if src.exists():
                    src.unlink()
        except Exception:                             # noqa: BLE001 — воркер не должен умирать
            log.exception("ошибка воркера")
            time.sleep(5)


def _cleanup_once() -> None:
    stats_cutoff = time.time() - STATS_KEEP_DAYS * 86400
    with _db() as conn:
        conn.execute("DELETE FROM api_requests WHERE ts < ?", (stats_cutoff,))
    cutoff = time.time() - KEEP_HOURS * 3600
    with _db() as conn:
        for row in conn.execute("SELECT id, dir FROM jobs WHERE finished IS NOT NULL AND finished < ?", (cutoff,)):
            shutil.rmtree(row["dir"], ignore_errors=True)
            conn.execute("DELETE FROM jobs WHERE id=?", (row["id"],))
        known = {r[0] for r in conn.execute("SELECT id FROM jobs")}
    # каталоги без строки в jobs: обрыв выгрузки или ручной сбой — удаляем по возрасту
    for path in JOBS_DIR.iterdir() if JOBS_DIR.exists() else []:
        if path.is_dir() and path.name not in known:
            try:
                if time.time() - path.stat().st_mtime > KEEP_HOURS * 3600:
                    shutil.rmtree(path, ignore_errors=True)
                    log.info("удалён осиротевший каталог задачи %s", path.name)
            except OSError:
                pass


def _cleanup_loop() -> None:
    while True:
        try:
            _cleanup_once()
        except Exception:                             # noqa: BLE001
            log.exception("ошибка чистки задач")
        time.sleep(3600)


_job_wakeup = threading.Event()
_quota_lock = threading.Lock()        # проверка квоты и вставка задачи — атомарно

if API_ENABLED:                                       # очередь и чистка — только у экземпляра с /v1/jobs
    with _db() as _conn:                              # задачи, прерванные рестартом, — обратно в очередь
        _conn.execute("UPDATE jobs SET status='queued' WHERE status='running'")
    threading.Thread(target=_worker, name="diar-worker", daemon=True).start()
    threading.Thread(target=_cleanup_loop, name="cleanup", daemon=True).start()


# ---------------------------------------------------------------- журнал запросов и статистика
_HASH_CACHE: dict[str, tuple[str, float]] = {}


def _key_by_token(token: str | None) -> str | None:
    """sha256 токена -> id ключа. Кэш на минуту, чтобы не читать базу на каждый запрос."""
    if not token:
        return None
    digest = hashlib.sha256(token.encode()).hexdigest()
    now = time.time()
    hit = _HASH_CACHE.get(digest)
    if hit and now - hit[1] < 60:
        return hit[0]
    with _db() as conn:
        row = conn.execute("SELECT id FROM api_keys WHERE token_hash=? AND revoked_at IS NULL",
                           (digest,)).fetchone()
    if row is None:
        return None
    _HASH_CACHE[digest] = (row["id"], now)
    return row["id"]


@app.middleware("http")
async def _log_request(request, call_next):
    """Пишем в api_requests всё, кроме страниц документации и /health."""
    path = request.url.path
    if path in ("/docs", "/redoc", "/openapi.json", "/health"):
        return await call_next(request)
    key_id = _key_by_token(_token_of(request.headers.get("x-asr-key"), request.headers.get("authorization")))
    t0 = time.time()
    response = await call_next(request)
    route = getattr(request.scope.get("route"), "path", path)

    def _write() -> None:                             # диск не в цикле событий
        with _db() as conn:
            conn.execute(
                "INSERT INTO api_requests(ts, key_id, route, method, status, duration_ms) VALUES(?,?,?,?,?,?)",
                (time.time(), key_id, route, request.method, response.status_code,
                 int((time.time() - t0) * 1000)),
            )

    try:
        await asyncio.to_thread(_write)
    except Exception:                                  # noqa: BLE001 — журнал не должен ломать ответ
        log.exception("не записал статистику запроса")
    return response


def _day(ts_expr: str) -> str:
    """SQL-выражение суток в локальной зоне (по умолчанию Москва)."""
    return f"date({ts_expr}, 'unixepoch', '{TZ_OFFSET_HOURS:+d} hours')"


# ---------------------------------------------------------------- HTTP
def _token_of(key: str | None, authorization: str | None) -> str | None:
    """Ключ либо в X-ASR-Key (прямой доступ), либо в заголовке с Bearer (через шлюз)."""
    if key:
        return key
    if authorization:
        scheme, _, value = authorization.partition(" ")
        if scheme.lower() == "bearer":
            return value.strip()
    return None


def _auth(key: str | None, authorization: str | None = None) -> dict:
    """Определить вызывающего: admin | legacy | key:<id>.

    Порядок: админский токен (он же выдаёт ключи), legacy-токен шлюза, затем
    персональный ключ из реестра по sha256. Пустой токен пропускаем только если
    не настроено ни одного — режим локальной отладки.
    """
    token = _token_of(key, authorization)
    if not token:
        if not API_KEY and not ADMIN_TOKEN:
            return {"ctx": "open", "key_id": None, "limits": {}}
        raise HTTPException(status_code=401, detail="нужен ключ")
    if ADMIN_TOKEN and secrets.compare_digest(token, ADMIN_TOKEN):
        return {"ctx": "admin", "key_id": None, "limits": {}}
    if API_KEY and secrets.compare_digest(token, API_KEY):
        return {"ctx": "legacy", "key_id": None, "limits": {}}
    digest = hashlib.sha256(token.encode()).hexdigest()
    with _db() as conn:
        row = conn.execute(
            "SELECT id, max_jobs_per_day, max_hours_per_day FROM api_keys "
            "WHERE token_hash = ? AND revoked_at IS NULL", (digest,),
        ).fetchone()
    if row is None:
        raise HTTPException(status_code=401, detail="неверный ключ")
    return {"ctx": "key", "key_id": row["id"],
            "limits": {"jobs": row["max_jobs_per_day"], "hours": row["max_hours_per_day"]}}


def _save_upload(file: UploadFile, dst: Path) -> None:
    """Потоковая запись: не держим файл в памяти (часовые записи бывают сотни МБ)."""
    limit = int(MAX_UPLOAD_MB * 1024 * 1024)
    size = 0
    with dst.open("wb") as out:
        while chunk := file.file.read(4 * 1024 * 1024):
            size += len(chunk)
            if size > limit:
                out.close()
                dst.unlink(missing_ok=True)
                raise HTTPException(status_code=413, detail=f"файл больше {MAX_UPLOAD_MB:.0f} МБ")
            out.write(chunk)


def _keys_count() -> dict:
    with _db() as conn:
        row = conn.execute("SELECT count(*) AS total, "
                           "sum(CASE WHEN revoked_at IS NULL THEN 1 ELSE 0 END) AS active FROM api_keys").fetchone()
    return {"total": row["total"], "active": row["active"] or 0}


@app.get("/health")
def health() -> dict:
    with _db() as conn:
        counts = {r["status"]: r["count"] for r in conn.execute("SELECT status, count(*) AS count FROM jobs GROUP BY status")}
    return {"status": "ok", "role": ROLE, "sync_enabled": SYNC_ENABLED, "api_enabled": API_ENABLED,
            "model": MODEL, "quantization": QUANT,
            "sync_requests": _stats["sync"], "jobs_done": _stats["jobs"],
            "audio_s_total": round(float(_stats["audio_s"]), 1),
            "rtf_avg": round(float(_stats["elapsed_s"]) / float(_stats["audio_s"]), 3) if _stats["audio_s"] else None,
            "jobs": counts, "api_keys": _keys_count(), "threshold": DEFAULT_THRESHOLD,
            "min_cluster_s": MIN_CLUSTER_SEC, "merge_cos": MERGE_COS, "max_speakers": MAX_SPEAKERS}


def _parse_threshold(value: str | None) -> float:
    """Порог кластеризации: 0.10..0.95, по умолчанию DEFAULT_THRESHOLD."""
    if value in (None, ""):
        return DEFAULT_THRESHOLD
    try:
        thr = float(str(value))
    except ValueError:
        raise HTTPException(status_code=400, detail="threshold должен быть числом") from None
    if not 0.10 <= thr <= 0.95:
        raise HTTPException(status_code=400, detail="threshold вне диапазона 0.10..0.95")
    return thr


def _parse_speakers(speakers: str | None) -> int | None:
    if speakers in (None, "", "0"):
        return None
    try:
        n = int(str(speakers))
    except ValueError:
        raise HTTPException(status_code=400, detail="speakers должен быть целым числом") from None
    if not 1 <= n <= MAX_SPEAKERS:
        raise HTTPException(status_code=400, detail=f"speakers вне диапазона 1..{MAX_SPEAKERS}")
    return n


async def openai_transcriptions(
    file: UploadFile = File(...),
    model: str = Form(""),
    language: str = Form(""),
    response_format: str = Form("json"),
    speakers: str = Form(""),
    threshold: str = Form(""),
    x_asr_key: str | None = Header(default=None),
    authorization: str | None = Header(default=None),
):
    """OpenAI-совместимый маршрут для коротких файлов. Через LiteLLM доходит только `text`."""
    ctx = _auth(x_asr_key, authorization)
    n_spk = _parse_speakers(speakers)
    thr = _parse_threshold(threshold)
    with tempfile.TemporaryDirectory(prefix="diar-sync-") as work:
        src = Path(work) / "upload"
        _save_upload(file, src)
        # предварительная проверка длительности: синхронный маршрут — только короткие файлы
        probe = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                                "-of", "csv=p=0", str(src)], capture_output=True, text=True)
        try:
            dur = float((probe.stdout or "0").strip() or 0)
        except ValueError:
            dur = 0.0
        if dur <= 0:
            raise HTTPException(status_code=400, detail="не удалось определить длительность файла — перекодируйте его")
        if dur > MAX_SYNC_SEC:
            raise HTTPException(
                status_code=413,
                detail=f"файл {dur/60:.0f} мин длиннее лимита синхронного маршрута "
                       f"({MAX_SYNC_SEC/60:.0f} мин): используйте POST /v1/jobs",
            )
        result = process_file(src, n_spk, thr)
    _stats["sync"] = int(_stats["sync"]) + 1
    if response_format == "text":
        return PlainTextResponse(result["text"])
    if response_format == "verbose_json":
        return JSONResponse({"task": "transcribe", "language": language or "ru",
                             "duration": result["duration"], "text": result["text"],
                             "speakers_detected": result["speakers_detected"],
                             "segments": result["segments"],
                             "diarization": result["diarization"]})
    return JSONResponse({"text": result["text"]})


_DONE_HOURS_SQL = "coalesce(sum(CASE WHEN status='done' THEN duration END),0)"


def _probe_duration(path: Path) -> float:
    """Длительность файла по ffprobe; 0.0 — если метаданных нет."""
    try:
        probe = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                                "-of", "csv=p=0", str(path)],
                               capture_output=True, text=True, timeout=60)
        return float((probe.stdout or "0").strip() or 0)
    except (ValueError, subprocess.SubprocessError, OSError):
        return 0.0


def _enforce_quota(ctx: dict, extra_s: float = 0.0) -> None:
    """Суточные лимиты персонального ключа: число задач и часы аудио за 24 ч.

    Считаем все задачи за сутки, включая queued/running: иначе лимит обходится
    параллельными POST, пока предыдущие ещё не посчитаны как done.
    """
    key_id = ctx.get("key_id")
    limits = ctx.get("limits") or {}
    if not key_id or not limits:
        return
    since = time.time() - 86400
    with _db() as conn:
        jobs_24h = conn.execute("SELECT count(*) FROM jobs WHERE key_id=? AND created>?",
                                (key_id, since)).fetchone()[0]
        hours_24h = conn.execute(
            "SELECT coalesce(sum(CASE WHEN duration IS NULL THEN ? ELSE duration END),0) "
            "FROM jobs WHERE key_id=? AND created>?", (MAX_HOURS * 3600, key_id, since)).fetchone()[0]
    if limits.get("jobs") is not None and jobs_24h >= int(limits["jobs"]):
        raise HTTPException(status_code=429, detail=f"лимит ключа: {limits['jobs']} задач в сутки")
    if limits.get("hours") is not None and (hours_24h + extra_s) > float(limits["hours"]) * 3600:
        raise HTTPException(status_code=429, detail=f"лимит ключа: {limits['hours']} часов аудио в сутки")


async def create_job(
    file: UploadFile = File(...),
    speakers: str = Form(""),
    threshold: str = Form(""),
    meta: str = Form(""),
    x_asr_key: str | None = Header(default=None),
    authorization: str | None = Header(default=None),
):
    """Асинхронная задача для длинных файлов: вернёт job_id, результат — GET /v1/jobs/{id}."""
    ctx = _auth(x_asr_key, authorization)
    n_spk = _parse_speakers(speakers)
    thr = _parse_threshold(threshold)
    job_id = uuid.uuid4().hex[:16]
    job_dir = JOBS_DIR / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    try:
        _save_upload(file, job_dir / "source")
        dur = _probe_duration(job_dir / "source")
        if dur > MAX_HOURS * 3600:
            raise HTTPException(status_code=413, detail=f"файл длиннее {MAX_HOURS:.0f} ч")
        with _quota_lock:                             # проверка и резерв — атомарно для процесса
            _enforce_quota(ctx, extra_s=dur or MAX_HOURS * 3600)
            with _db() as conn:
                conn.execute("INSERT INTO jobs(id, status, filename, speakers, threshold, created, dir, key_id, duration) "
                             "VALUES(?,?,?,?,?,?,?,?,?)",
                             (job_id, "queued", file.filename, n_spk, thr, time.time(), str(job_dir),
                              ctx["key_id"], dur or None))
    except HTTPException:
        shutil.rmtree(job_dir, ignore_errors=True)
        raise
    except Exception:                                 # обрыв выгрузки: каталог не оставляем
        shutil.rmtree(job_dir, ignore_errors=True)
        raise
    _job_wakeup.set()
    log.info("задача %s: принята (%s, %.1f МБ)", job_id, file.filename, (job_dir / "source").stat().st_size / 1e6)
    return {"job_id": job_id, "status": "queued", "speakers_requested": n_spk, "threshold": thr}


def _job(job_id: str, ctx: dict | None = None) -> sqlite3.Row:
    with _db() as conn:
        row = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    # чужую задачу не подтверждаем существованием: 404, а не 403
    if row is None or (ctx is not None and ctx.get("ctx") == "key" and row["key_id"] != ctx.get("key_id")):
        raise HTTPException(status_code=404, detail="задача не найдена")
    return row


def _job_scope(ctx: dict) -> tuple[str, tuple]:
    """Фильтр выборки: персональный ключ видит только свои задачи, админ и legacy — все."""
    if ctx.get("ctx") == "key":
        return "WHERE key_id=? ", (ctx["key_id"],)
    return "", ()


def list_jobs(
    limit: int = 20,
    x_asr_key: str | None = Header(default=None),
    authorization: str | None = Header(default=None),
) -> list[dict]:
    """Последние задачи: свои для ключа приложения, все для админского токена."""
    ctx = _auth(x_asr_key, authorization)
    limit = max(1, min(int(limit), 100))
    where, params = _job_scope(ctx)
    with _db() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT id, status, filename, speakers, duration, speakers_detected, created, finished, error "
            f"FROM jobs {where}ORDER BY created DESC LIMIT ?", params + (limit,))]


def job_status(
    job_id: str,
    x_asr_key: str | None = Header(default=None),
    authorization: str | None = Header(default=None),
) -> dict:
    ctx = _auth(x_asr_key, authorization)
    row = dict(_job(job_id, ctx))
    row.pop("dir", None)
    if row["status"] == "running" and row["started"]:
        row["running_s"] = round(time.time() - row["started"], 1)
    return row


def job_result(
    job_id: str,
    x_asr_key: str | None = Header(default=None),
    authorization: str | None = Header(default=None),
) -> JSONResponse:
    ctx = _auth(x_asr_key, authorization)
    row = _job(job_id, ctx)
    path = Path(row["dir"]) / "result.json"
    if row["status"] != "done" or not path.exists():
        raise HTTPException(status_code=409, detail=f"результата ещё нет, статус: {row['status']}")
    return JSONResponse(json.loads(path.read_text(encoding="utf-8")))


def job_artifact(
    job_id: str,
    ext: str,
    x_asr_key: str | None = Header(default=None),
    authorization: str | None = Header(default=None),
) -> PlainTextResponse:
    ctx = _auth(x_asr_key, authorization)
    row = _job(job_id, ctx)
    if ext not in {"txt", "srt", "rttm"}:
        raise HTTPException(status_code=400, detail="ext: txt | srt | rttm")
    path = Path(row["dir"]) / f"result.{ext}"
    if row["status"] != "done" or not path.exists():
        raise HTTPException(status_code=409, detail=f"результата ещё нет, статус: {row['status']}")
    return PlainTextResponse(path.read_text(encoding="utf-8"))


# ---------------------------------------------------------------- реестр API-ключей (только роль api)
def _admin(ctx: dict) -> None:
    if ctx.get("ctx") != "admin":
        raise HTTPException(status_code=403, detail="нужен админский токен")


def admin_stats(
    days: int = 14,
    x_asr_key: str | None = Header(default=None),
    authorization: str | None = Header(default=None),
) -> dict:
    """Статистика по суткам: запросы, задачи, часы аудио, ошибки — всего и по ключам."""
    _admin(_auth(x_asr_key, authorization))
    days = max(1, min(int(days), STATS_KEEP_DAYS))
    since = time.time() - days * 86400
    day_req, day_job = _day("ts"), _day("created")
    with _db() as conn:
        req = {r["d"]: dict(r) for r in conn.execute(
            f"SELECT {day_req} AS d, count(*) AS requests, "
            f"sum(CASE WHEN status>=400 THEN 1 ELSE 0 END) AS errors "
            f"FROM api_requests WHERE ts>=? GROUP BY d ORDER BY d", (since,))}
        jobs = {r["d"]: dict(r) for r in conn.execute(
            f"SELECT {day_job} AS d, count(*) AS jobs, "
            f"coalesce(sum(CASE WHEN status='done' THEN duration END),0) AS audio_s "
            f"FROM jobs WHERE created>=? GROUP BY d ORDER BY d", (since,))}
        by_key = [dict(r) for r in conn.execute(
            "SELECT k.id, k.name, "
            "  (SELECT count(*) FROM api_requests r WHERE r.key_id=k.id AND r.ts>=?) AS requests, "
            "  (SELECT count(*) FROM jobs j WHERE j.key_id=k.id AND j.created>=?) AS jobs, "
            "  (SELECT coalesce(sum(j.duration),0) FROM jobs j "
            "     WHERE j.key_id=k.id AND j.created>=? AND j.status='done') AS audio_s "
            "FROM api_keys k ORDER BY requests DESC", (since, since, since))]
    dates = sorted(set(req) | set(jobs))
    out_days = []
    for d in dates:
        r, j = req.get(d, {}), jobs.get(d, {})
        out_days.append({
            "date": d,
            "requests": r.get("requests", 0),
            "errors": r.get("errors", 0),
            "jobs": j.get("jobs", 0),
            "audio_h": round((j.get("audio_s") or 0) / 3600, 2),
        })
    for row in by_key:
        row["audio_h"] = round((row.get("audio_s") or 0) / 3600, 2)
        row.pop("audio_s", None)
    return {
        "tz_offset_hours": TZ_OFFSET_HOURS,
        "days": out_days,
        "by_key": by_key,
        "totals": {
            "requests": sum(d["requests"] for d in out_days),
            "errors": sum(d["errors"] for d in out_days),
            "jobs": sum(d["jobs"] for d in out_days),
            "audio_h": round(sum(d["audio_h"] for d in out_days), 2),
        },
    }


def _key_row(row: sqlite3.Row) -> dict:
    since = time.time() - 86400
    with _db() as conn:
        jobs_24h = conn.execute("SELECT count(*) FROM jobs WHERE key_id=? AND created>?",
                                (row["id"], since)).fetchone()[0]
        hours_24h = conn.execute(
            f"SELECT {_DONE_HOURS_SQL} FROM jobs WHERE key_id=? AND created>?", (row["id"], since)).fetchone()[0]
    return {"id": row["id"], "name": row["name"], "owner": row["owner"],
            "created": row["created"], "revoked_at": row["revoked_at"],
            "max_jobs_per_day": row["max_jobs_per_day"], "max_hours_per_day": row["max_hours_per_day"],
            "note": row["note"], "jobs_24h": jobs_24h, "hours_24h": round(hours_24h / 3600, 2),
            "active": row["revoked_at"] is None}


async def admin_create_key(
    payload: dict,
    x_asr_key: str | None = Header(default=None),
    authorization: str | None = Header(default=None),
) -> JSONResponse:
    """Выдать ключ. Токен показывается один раз, в базе лежит только sha256."""
    _admin(_auth(x_asr_key, authorization))
    name = (payload.get("name") or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="нужно поле name")
    token = "vr-" + secrets.token_urlsafe(32)
    key_id = uuid.uuid4().hex[:12]
    with _db() as conn:
        conn.execute(
            "INSERT INTO api_keys(id, name, owner, token_hash, created, max_jobs_per_day, max_hours_per_day, note) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (key_id, name, payload.get("owner"), hashlib.sha256(token.encode()).hexdigest(),
             time.time(), payload.get("max_jobs_per_day"), payload.get("max_hours_per_day"),
             payload.get("note")),
        )
    log.info("ключ %s выдан: %s", key_id, name)
    return JSONResponse(status_code=201, content={"id": key_id, "name": name, "token": token})


def admin_list_keys(
    x_asr_key: str | None = Header(default=None),
    authorization: str | None = Header(default=None),
) -> list[dict]:
    """Список ключей с расходом за сутки. Токены не отдаются."""
    _admin(_auth(x_asr_key, authorization))
    with _db() as conn:
        rows = conn.execute("SELECT * FROM api_keys ORDER BY created DESC").fetchall()
    return [_key_row(r) for r in rows]


def admin_revoke_key(
    key_id: str,
    x_asr_key: str | None = Header(default=None),
    authorization: str | None = Header(default=None),
) -> dict:
    """Отозвать ключ: дальнейшие запросы получат 401."""
    _admin(_auth(x_asr_key, authorization))
    with _db() as conn:
        cur = conn.execute("UPDATE api_keys SET revoked_at=? WHERE id=? AND revoked_at IS NULL",
                           (time.time(), key_id))
    if cur.rowcount == 0:
        raise HTTPException(status_code=404, detail="ключ не найден или уже отозван")
    _HASH_CACHE.clear()                               # отзыв действует сразу, а не через минуту
    log.info("ключ %s отозван", key_id)
    return {"id": key_id, "status": "revoked"}


# ---------------------------------------------------------------- регистрация маршрутов по роли
# Экземпляр sync не отдаёт /v1/jobs (404), экземпляр api не отдаёт транскрипцию:
# границы задаются на уровне процесса, а не одним ufw-правилом на порт.
if SYNC_ENABLED:
    app.add_api_route(
        "/v1/audio/transcriptions", openai_transcriptions, methods=["POST"], tags=["transcription"],
        summary="Транскрипция со спикерами (синхронно)",
        description=("Короткие записи (до 20 минут). `response_format=json` — текст с префиксами "
                     "`SPEAKER_00:`; `verbose_json` — сегменты с `speaker`, `start`, `end`, `words`; "
                     "`text` — плоский текст."),
    )
if API_ENABLED:
    app.add_api_route(
        "/v1/jobs", create_job, methods=["POST"], tags=["jobs"],
        summary="Поставить задачу на длинную запись",
        description=("Файл до 600 МБ и до 6 часов. Возвращает `job_id`; результат забирается "
                     "маршрутами `/v1/jobs/{job_id}*`. Необязательные поля формы: `speakers` (1..12), "
                     "`threshold` (0.1..0.95)."),
        status_code=202,
    )
    app.add_api_route(
        "/v1/jobs", list_jobs, methods=["GET"], tags=["jobs"],
        summary="Последние задачи", description="До 100 записей, свежие первыми.",
    )
    app.add_api_route(
        "/v1/jobs/{job_id}", job_status, methods=["GET"], tags=["jobs"],
        summary="Статус задачи",
        description="`queued` | `running` (есть `running_s`) | `done` | `failed` (есть `error`).",
    )
    app.add_api_route(
        "/v1/jobs/{job_id}/result", job_result, methods=["GET"], tags=["jobs"],
        summary="Результат задачи целиком",
        description="Сегменты со спикером и словами, реплики, диагностика диаризации, RTF.",
    )
    app.add_api_route(
        "/v1/jobs/{job_id}/result.{ext}", job_artifact, methods=["GET"], tags=["jobs"],
        summary="Артефакт результата", description="`ext` = `txt` (текст с префиксами), `srt`, `rttm`.",
    )
    app.add_api_route(
        "/admin/keys", admin_create_key, methods=["POST"], tags=["admin"], status_code=201,
        summary="Выдать API-ключ",
        description="Создаёт ключ с именем и необязательными суточными лимитами. "
                    "Токен возвращается один раз; в базе хранится только sha256.",
    )
    app.add_api_route(
        "/admin/keys", admin_list_keys, methods=["GET"], tags=["admin"],
        summary="Список ключей", description="Без токенов; с расходом за последние 24 часа.",
    )
    app.add_api_route(
        "/admin/keys/{key_id}/revoke", admin_revoke_key, methods=["POST"], tags=["admin"],
        summary="Отозвать ключ", description="После отзыва запросы с этим ключом получают 401.",
    )
    app.add_api_route(
        "/admin/stats", admin_stats, methods=["GET"], tags=["admin"],
        summary="Статистика по суткам",
        description="Запросы, ошибки, число задач и часы аудио за N суток (по умолчанию 14), "
                    "всего и по ключам. Сутки считаются в часовом поясе из DIAR_TZ_OFFSET_HOURS.",
    )
