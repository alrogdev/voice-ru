"""Админка voice-ru: вход по логину/паролю, ключи API и статистика.

Работает как тонкий серверный прокси: админский токен и ключи приложений никогда
не попадают в браузер. Сессия — подписанная cookie, пароль проверяется на сервере.

Переменные окружения:
  API_BASE              адрес сервиса, например http://voice.clawtech.ru:8082
  API_ADMIN_TOKEN       GIGAAM_ADMIN_TOKEN сервиса (не отдаётся клиенту)
  ADMIN_USER            логин администратора (по умолчанию admin)
  ADMIN_PASSWORD        пароль (простой вариант)
  ADMIN_PASSWORD_HASH   scrypt-хеш из tools/hash_password.py (предпочтительно)
  SESSION_SECRET        секрет подписи cookie; если не задан — генерируется при старте
"""
from __future__ import annotations

import hashlib
import hmac
import html
import math
import os
import re
import secrets
import threading
import time
from urllib.parse import quote

import httpx
from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse
from starlette.middleware.sessions import SessionMiddleware

API_BASE = os.environ.get("API_BASE", "").rstrip("/")
ADMIN_TOKEN = os.environ.get("API_ADMIN_TOKEN", "")
ADMIN_USER = os.environ.get("ADMIN_USER", "admin")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")
ADMIN_PASSWORD_HASH = os.environ.get("ADMIN_PASSWORD_HASH", "")
SESSION_SECRET = os.environ.get("SESSION_SECRET") or secrets.token_hex(32)
TIMEOUT = 30.0

# Готовый промпт для разработчика/ассистента: подставляется фактический API_BASE.
PROMPT_TEMPLATE = """# Бриф для разработки: API распознавания и диаризации

Готовый текст для разработчика или агента, который пишет приложение-потребитель.
Отдавать вместе с ключом приложения; внутренних деталей (хосты, ACL, админский
токен) здесь нет намеренно.

## Что это

Сервис на своём железе: транскрипция русской речи + диаризация (кто говорил).
Модель GigaAM v3, диаризация sherpa-onnx. Асинхронный API для длинных записей:
встречи, звонки, до 6 часов на файл.

## Адрес и документация

- Базовый адрес: {base} — только HTTPS
- OpenAPI 3.1: {base}/openapi.json
- Swagger UI: {base}/docs
- ReDoc: {base}/redoc

## Авторизация

`Authorization: Bearer <ключ>` — ключ выдаёт администратор сервиса, вид `vr-…`.
Один ключ на приложение. Ключ нельзя зашивать в браузерный или мобильный клиент:
запросы идут с вашего сервера.

## Как устроен вызов

1. `POST /v1/jobs` — multipart:
   - `file` — аудио (wav/mp3/m4a/flac/ogg), до 600 МБ, до 6 часов;
   - `speakers` — необязательно, 1..12;
   - `threshold` — необязательно, 0.10..0.95 (порог кластеризации).

   Ответ `202`: `{"job_id": "...", "status": "queued", "speakers_requested": 4, "threshold": 0.65}`

   Длительность проверяется при приёме (`ffprobe`), поэтому файл длиннее 6 часов
   отбивается сразу с `413`.

2. `GET /v1/jobs/{job_id}` — статус: `queued`, `running` (есть `running_s`),
   `done` (есть `speakers_detected`, `duration`), `failed` (есть `error`).

3. `GET /v1/jobs/{job_id}/result` — результат целиком в JSON:

   ```json
   {"task": "transcribe", "duration": 1451.7, "speakers_detected": 4,
    "text": "…", "segments": [{"start": 2.88, "end": 5.5, "speaker": "SPEAKER_00",
    "text": "…", "words": [{"start": 2.88, "end": 3.08, "text": "…"}]}],
    "turns": [{"start": 2.9, "end": 5.4, "speaker": "SPEAKER_00"}],
    "diarization": {"clusters_found": 26, "threshold": 0.65, "clusters": […]},
    "rtf": 0.2}
   ```

   Пока задача не `done` — `409`.

4. Готовые файлы: `GET /v1/jobs/{job_id}/result.txt`, `.srt`, `.rttm`.

   Важно про `result.json`: маршрута нет, но это **не** `404`. Запрос
   `GET /v1/jobs/{job_id}/result.json` отвечает `400` с телом
   `{"detail": "ext: txt | srt | rttm"}` — JSON целиком отдаёт `/result`
   (без расширения). Если увидели такой `400`, дело не в задаче и не в ключе.

5. `GET /v1/jobs?limit=20` — свои задачи (1..100, отрицательное приводится к 1).
   Возвращаются только задачи этого ключа: на чужую `job_id` придёт `404`.

## Число спикеров

- `speakers` не передан — сервис определяет сам (порог 0.65, отсев кластеров
  короче 15 с, слияние близких центроидов). На реальной встрече из 3 человек
  авто-режим даёт 4 кластера.
- `speakers=N` передан — используется ровно N, авто-эвристики не применяются.
  Если состав встречи известен, передавайте число: точность выше.

Кластеризация живёт внутри одной задачи: голоса не сохраняются, между прогонами
сервис никого не узнаёт. «Спикер 1/2/3» стабильны только внутри одной записи.

## Ограничения

| Что | Значение |
|---|---|
| Размер файла | до 600 МБ |
| Длительность | до 6 часов |
| Хранение результата | 48 часов, потом удаляется вместе с задачей |
| Очередь | одна: несколько длинных записей ждут друг друга |
| Файл без метаданных длительности | принимается: `ffprobe` вернёт 0, длительность определится при декодировании (частая история у webm/ogg). В суточный лимит такая задача до завершения считается как 6 часов (резерв), после — по фактической длительности |
| Синхронный маршрут | приложениям не доступен, только шлюзу LLM |

## Коды ошибок

| Код | Когда |
|---|---|
| `400` | `speakers` не число или вне 1..12 (`speakers вне диапазона 1..12`), `threshold` не число или вне 0.10..0.95, неизвестное расширение артефакта (`ext: txt | srt | rttm`) |
| `401` | нет ключа или ключ неверный/отозван |
| `404` | задачи нет или она принадлежит другому ключу |
| `409` | результат запрошен до завершения задачи |
| `413` | файл больше 600 МБ или длиннее 6 часов |
| `429` | исчерпан суточный лимит ключа (тело содержит текст лимита) |
| `500` | ошибка обработки, подробности в `detail` |

## Пример на Python

```python
import time
import requests

BASE = "{base}"
KEY = "vr-..."
H = {"Authorization": f"Bearer {KEY}"}

with open("meeting.m4a", "rb") as f:
    r = requests.post(f"{BASE}/v1/jobs", headers=H,
                      files={"file": f}, data={"speakers": 3}, timeout=600)
r.raise_for_status()          # 202
job = r.json()["job_id"]

while True:
    s = requests.get(f"{BASE}/v1/jobs/{job}", headers=H, timeout=60).json()
    if s["status"] in ("done", "failed"):
        break
    time.sleep(30)

if s["status"] == "failed":
    raise RuntimeError(s["error"])

result = requests.get(f"{BASE}/v1/jobs/{job}/result", headers=H, timeout=120).json()
print(result["speakers_detected"], result["text"][:200])
srt = requests.get(f"{BASE}/v1/jobs/{job}/result.srt", headers=H, timeout=120).text
```

Опрос статуса раз в 30 секунд достаточен: RTF около 0.2, то есть часовая запись
обрабатывается примерно за 12–15 минут.

## Чего не делать

- Не ходить на `/admin/*` — это админские маршруты, ключ приложения там не работает.
- Не ждать синхронного ответа на длинный файл.
- Не зашивать ключ в клиентское приложение.
- Не рассчитывать на узнавание людей между записями — сервис этого не делает."""

app = FastAPI(title="voice-ru admin", docs_url=None, redoc_url=None)
app.add_middleware(SessionMiddleware, secret_key=SESSION_SECRET, same_site="lax", https_only=True)

@app.middleware("http")
async def _force_https(request: Request, call_next):
    """Публичный вход — https://*.apps.app.razgon.ru. Платформа не редиректит
    с 80 на 443, поэтому это делаем сами; внутренние проверки без
    X-Forwarded-Proto не трогаем, /health отдаётся всегда."""
    if request.headers.get("x-forwarded-proto") == "http" and request.url.path != "/health":
        url = str(request.url).replace("http://", "https://", 1)
        return RedirectResponse(url, status_code=308)
    return await call_next(request)


@app.middleware("http")
async def _security_headers(request: Request, call_next):
    """Никакого кэша (в HTML лежат csrf и свежий токен) и никакого фрейминга."""
    response = await call_next(request)
    response.headers.setdefault("Cache-Control", "no-store")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    response.headers.setdefault("Content-Security-Policy", "frame-ancestors 'none'")
    return response

CSS = """
:root { --bg:#0f1216; --panel:#161b22; --panel2:#12171d; --border:#2a313c; --border2:#20252c;
        --fg:#e6edf3; --muted:#8b949e; --accent:#4493f8; --ok:#3fb950; --err:#f85149;
        color-scheme:dark; }
* { box-sizing:border-box; }
body { margin:0; padding:28px 24px 48px; background:var(--bg); color:var(--fg);
       font:15px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;
       -webkit-font-smoothing:antialiased; }
.wrap { max-width:1180px; margin:0 auto; }
h1 { font-size:20px; margin:0; font-weight:600; letter-spacing:-.01em; }
h2 { font-size:12px; margin:0 0 14px; color:var(--muted); font-weight:600;
     text-transform:uppercase; letter-spacing:.08em; }
a { color:var(--accent); text-decoration:none; }
a:hover { text-decoration:underline; }
.panel { background:var(--panel); border:1px solid var(--border); border-radius:12px;
         padding:18px 20px; margin-bottom:18px; }
.panel-head { display:flex; justify-content:space-between; align-items:center; gap:12px;
              flex-wrap:wrap; margin-bottom:14px; }
.panel-head h2 { margin:0; }
label { display:block; font-size:12px; color:var(--muted); margin-bottom:6px; font-weight:500; }
input, button, select { font:inherit; color:var(--fg); background:#0d1117; border:1px solid var(--border);
                        border-radius:8px; padding:8px 11px; min-width:0; }
input { width:100%; }
input:focus, select:focus { outline:2px solid var(--accent); border-color:var(--accent); }
button { background:#21262d; cursor:pointer; white-space:nowrap; }
button:hover { border-color:#3d4756; }
button.primary { background:#1f6feb; border-color:#1f6feb; color:#fff; font-weight:500; }
button.primary:hover { background:#1a63d4; border-color:#1a63d4; }
button.danger { color:var(--err); background:transparent; padding:5px 10px; font-size:13px;
                border-color:transparent; }
button.danger:hover { background:#3d1418; border-color:#5a1f1f; }
.formgrid { display:grid; grid-template-columns:repeat(4,minmax(0,1fr)) auto; gap:12px; align-items:end; }
.formgrid .submit button { padding:8px 18px; }
.banner { padding:11px 14px; border-radius:8px; margin-bottom:14px; background:#3d1418;
          border:1px solid #5a1f1f; color:#ffb4ab; }
.muted { color:var(--muted); }
.token-box { background:#0d1117; border:1px dashed var(--accent); border-radius:8px; padding:12px;
             margin:12px 0; word-break:break-all; font-family:ui-monospace,Menlo,monospace; }
.topbar { display:flex; justify-content:space-between; align-items:center; gap:16px;
          flex-wrap:wrap; margin-bottom:20px; }
.topbar nav { display:flex; align-items:center; gap:10px; }
.tablewrap { overflow:auto; max-height:70vh; border:1px solid var(--border); border-radius:10px;
             background:var(--panel2); scrollbar-width:thin; scrollbar-color:var(--border) transparent; }
table { width:100%; border-collapse:separate; border-spacing:0; font-size:13.5px; }
thead th { position:sticky; top:0; z-index:1; background:#1b2129; color:var(--muted);
           font-size:11.5px; font-weight:600; text-transform:uppercase; letter-spacing:.06em;
           text-align:center; padding:11px 12px; border-bottom:1px solid var(--border);
           white-space:nowrap; }
thead th .sub { display:block; margin-top:2px; font-size:10px; font-weight:400;
                text-transform:none; letter-spacing:0; color:#a8b1bb; }
tbody td { text-align:center; vertical-align:middle; padding:11px 12px;
           border-bottom:1px solid var(--border2); white-space:nowrap; }
tbody tr:last-child td { border-bottom:0; }
tbody tr:nth-child(even) { background:rgba(255,255,255,.018); }
tbody tr:hover { background:rgba(68,147,248,.07); }
td.num { font-variant-numeric:tabular-nums; }
td.c-name { white-space:normal; overflow-wrap:break-word; min-width:140px; max-width:220px; }
td.c-owner { white-space:normal; overflow-wrap:break-word; min-width:150px; max-width:280px; }
.owner-sm { display:none; }
@media (max-width:1120px) {
  th.c-created, td.c-created, th.c-owner, td.c-owner { display:none; }
  .owner-sm { display:block; font-size:11.5px; color:var(--muted); margin-top:3px;
              overflow-wrap:break-word; font-weight:400; }
  .tablewrap table { font-size:13px; }
  .tablewrap th, .tablewrap td { padding:10px 9px; }
}
td .pill { display:inline-block; }
td.empty { padding:22px; color:var(--muted); }
.bar-cell .bar { margin:0 auto; }
.pill { padding:2px 9px; border-radius:999px; font-size:11px; line-height:1.5;
        border:1px solid var(--border); white-space:nowrap; }
.pill.on { color:var(--ok); border-color:#238636; background:rgba(63,185,80,.08); }
.pill.off { color:var(--muted); border-color:#333b45; background:rgba(139,148,158,.06); }
.stats { display:grid; grid-template-columns:repeat(4,minmax(0,1fr)); gap:12px; margin-bottom:16px; }
.stat { background:var(--panel2); border:1px solid var(--border); border-radius:10px; padding:12px 14px; }
.stat span { display:block; font-size:11px; color:var(--muted); text-transform:uppercase;
             letter-spacing:.06em; margin-bottom:2px; }
.stat b { font-size:22px; font-weight:600; font-variant-numeric:tabular-nums; letter-spacing:-.01em; }
.bar { height:7px; background:#0d1117; border-radius:4px; overflow:hidden; min-width:100px; }
.bar > i { display:block; height:7px; background:var(--accent); border-radius:4px; }
.bar-cell { width:150px; }
.login-wrap { min-height:calc(100vh - 76px); display:flex; align-items:center; justify-content:center; }
.login-box { width:100%; max-width:380px; }
.login-box .panel { padding:22px 24px; }
.login-box h1 { margin-bottom:4px; }
.login-box .hint { color:var(--muted); font-size:13px; margin:0 0 18px; }
.login-box .field { margin-bottom:14px; }
.login-box button.primary { width:100%; padding:9px; margin-top:4px; }
textarea { color:var(--fg); }
@media (max-width:820px) {
  body { padding:20px 14px 36px; }
  .formgrid { grid-template-columns:repeat(2,minmax(0,1fr)); }
  .formgrid .submit { grid-column:1/-1; }
  .formgrid .submit button { width:100%; }
  .stats { grid-template-columns:repeat(2,minmax(0,1fr)); }
  .panel { padding:16px; }
  .tablewrap { margin:0 -17px; border-radius:0; border-left:0; border-right:0; }
  .tablewrap table { font-size:12.5px; }
  .tablewrap th, .tablewrap td { padding:9px 8px; }
}
@media (max-width:520px) {
  .formgrid { grid-template-columns:1fr; }
  h1 { font-size:18px; }
}
"""


def _verify(password: str) -> bool:
    if ADMIN_PASSWORD_HASH:
        try:
            _, salt_hex, hash_hex = ADMIN_PASSWORD_HASH.split("$")
            digest = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt_hex),
                                    n=2 ** 14, r=8, p=1, dklen=len(bytes.fromhex(hash_hex)))
            return hmac.compare_digest(digest.hex(), hash_hex)
        except Exception:                              # noqa: BLE001 — битый хеш = отказ
            return False
    if ADMIN_PASSWORD:
        return hmac.compare_digest(password.encode(), ADMIN_PASSWORD.encode())
    return False


def _csrf_ok(request: Request, value: str) -> bool:
    """Сравнение байтами: hmac.compare_digest для str падает на не-ASCII."""
    expected = request.session.get("csrf", "")
    return bool(value) and hmac.compare_digest(value.encode(), expected.encode())


def _page(body: str, title: str = "voice-ru · админка", status: int = 200) -> HTMLResponse:
    return HTMLResponse(
        f"<!doctype html><html lang=ru><head><meta charset=utf-8>"
        f"<meta name=viewport content='width=device-width,initial-scale=1'>"
        f"<title>{html.escape(title)}</title><style>{CSS}</style></head>"
        f"<body><div class=wrap>{body}</div></body></html>",
        status_code=status,
    )


def _login_page(err: str = "", status: int = 200) -> HTMLResponse:
    banner = f"<div class='banner'>{html.escape(err)}</div>" if err else ""
    return _page(f"""
      <div class=login-wrap><div class=login-box>
        <h1>voice-ru</h1>
        <p class=hint>Ключи API и статистика сервиса распознавания речи</p>
        <div class=panel>
          {banner}
          <form method=post action=/login>
            <div class=field><label for=l-user>Логин</label>
              <input id=l-user name=username autocomplete=username value="{html.escape(ADMIN_USER)}"></div>
            <div class=field><label for=l-pass>Пароль</label>
              <input id=l-pass type=password name=password autocomplete=current-password autofocus></div>
            <button class=primary type=submit>Войти</button>
          </form>
        </div>
      </div></div>""", status=status)


def _need_auth(request: Request) -> RedirectResponse | None:
    return None if request.session.get("u") else RedirectResponse("/login", status_code=303)


def _redirect_error(message) -> RedirectResponse:
    """Текст ошибки — в query через URL-кодирование; HTML-экранирование делает шаблон."""
    return RedirectResponse(f"/?err={quote(str(message), safe='')}", status_code=303)


# --- защита входа от перебора: 5 неудач за 10 минут — пауза на 10 минут (на процесс)
LOGIN_LIMIT = 5
LOGIN_WINDOW = 600.0
LOGIN_PAUSE = 600.0
_login_fails: dict[str, list[float]] = {}
_login_lock = threading.Lock()


def _client_ip(request: Request) -> str:
    return (request.client.host if request.client else "") or "unknown"


def _login_wait(ip: str) -> float:
    """Сколько секунд ещё нельзя пробовать (0 — можно)."""
    now = time.monotonic()
    with _login_lock:
        fails = [t for t in _login_fails.get(ip, []) if now - t < LOGIN_WINDOW]
        if fails:
            _login_fails[ip] = fails
        else:
            _login_fails.pop(ip, None)
        if len(fails) >= LOGIN_LIMIT:
            return max(0.0, LOGIN_PAUSE - (now - fails[-1]))
    return 0.0


def _login_note(ip: str, ok: bool) -> None:
    now = time.monotonic()
    with _login_lock:
        if ok:
            _login_fails.pop(ip, None)
        else:
            _login_fails.setdefault(ip, []).append(now)


async def _api(method: str, path: str, **kwargs) -> tuple[int, dict | list | None]:
    if not API_BASE or not ADMIN_TOKEN:
        raise RuntimeError("не заданы API_BASE/API_ADMIN_TOKEN")
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        res = await client.request(method, API_BASE + path,
                                   headers={"Authorization": f"Bearer {ADMIN_TOKEN}"},
                                   **kwargs)
    try:
        return res.status_code, res.json()
    except Exception:                                  # noqa: BLE001
        return res.status_code, None


def _fmt_date(ts, tz_hours: int = 3) -> str:
    try:
        value = float(ts or 0)
    except (TypeError, ValueError):
        return "—"
    if not value:
        return "—"
    return time.strftime("%d.%m.%y %H:%M", time.gmtime(value + tz_hours * 3600))


def _fmt_day(value) -> str:
    """2026-12-02 → 02.12.2026: сервис отдаёт сутки в ISO."""
    text = str(value or "")
    try:
        year, month, day = text.split("-")
        text = f"{day}.{month}.{year}"
    except ValueError:
        pass
    return html.escape(text)


SOFT_BREAK = "<wbr>"


def _soft_email(value) -> str:
    """Экранирует и разрешает перенос после @: длинный адрес не рвётся посередине слова."""
    return html.escape(str(value or "—")).replace("@", "@" + SOFT_BREAK)


def _float(value) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    return number if math.isfinite(number) else 0.0


def _num(value, digits: int = 2) -> str:
    """Число из API без NaN/inf и без хвоста 0.30000000000000004."""
    number = _float(value)
    text = f"{number:.{digits}f}".rstrip("0").rstrip(".")
    return text or "0"


def _limit(value) -> str:
    """NULL — без лимита, 0 — блокировка ключа; показывать 0 как ∞ нельзя."""
    return "∞" if value is None else _num(value)


@app.get("/health")
def health() -> PlainTextResponse:
    """Живость процесса и состояние настройки (без секретов). Код всегда 200:
    платформа проверяет юнит, а «не настроен пароль» — не отказ процесса."""
    state = {
        "api": bool(API_BASE), "token": bool(ADMIN_TOKEN),
        "password": bool(ADMIN_PASSWORD or ADMIN_PASSWORD_HASH),
    }
    text = "ok" if all(state.values()) else "not configured: " + ",".join(k for k, v in state.items() if not v)
    return PlainTextResponse(text)


@app.get("/login")
def login_form(request: Request):
    if request.session.get("u"):
        return RedirectResponse("/", status_code=303)
    return _login_page()


@app.post("/login")
def login(request: Request, username: str = Form(""), password: str = Form("")):
    ip = _client_ip(request)
    wait = _login_wait(ip)
    if wait:
        return _login_page(
            f"Слишком много неудачных попыток. Повторите через {max(1, round(wait / 60))} мин.",
            status=429)
    user = username.strip()
    if hmac.compare_digest(user.encode(), ADMIN_USER.encode()) and _verify(password):
        _login_note(ip, True)
        request.session["u"] = user
        request.session["csrf"] = secrets.token_hex(16)
        return RedirectResponse("/", status_code=303)
    _login_note(ip, False)
    return _login_page("Неверный логин или пароль")


@app.post("/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/login", status_code=303)


@app.get("/", response_class=HTMLResponse)
async def dashboard(request: Request, days: int = 14, err: str = ""):
    if redir := _need_auth(request):
        return redir
    csrf = request.session.setdefault("csrf", secrets.token_hex(16))
    days = max(1, min(days, 90))
    try:
        keys_status, keys = await _api("GET", "/admin/keys")
        stats_status, stats = await _api("GET", f"/admin/stats?days={days}")
    except Exception as exc:                           # noqa: BLE001
        reason = str(exc).strip() or type(exc).__name__
        return _page(f"<div class='banner'>Сервис недоступен: {html.escape(reason)}</div>")

    problems = []
    if keys_status != 200 or not isinstance(keys, list):
        problems.append(f"ключи: HTTP {keys_status}")
        keys = []
    if stats_status != 200 or not isinstance(stats, dict):
        problems.append(f"статистика: HTTP {stats_status}")
        stats = {}
    tz = max(-12, min(14, int(_float(stats.get("tz_offset_hours", 3)))))

    rows = ""
    for k in keys:
        key_id = html.escape(str(k.get("id") or ""), quote=True)
        revoke = ""
        if k.get("active") and key_id:
            revoke = (f"<form method=post action='/keys/{key_id}/revoke' style='margin:0'>"
                      f"<input type=hidden name=csrf value='{csrf}'>"
                      f"<button class=danger>Отозвать</button></form>")
        name = html.escape(str(k.get("name") or "—"))
        state = ("<span class='pill on'>активен</span>" if k.get("active")
                 else "<span class='pill off'>отозван</span>")
        rows += (f"<tr><td class=c-name>{name}"
                 f"<span class=owner-sm>{_soft_email(k.get('owner'))}</span></td>"
                 f"<td class='c-owner muted'>{_soft_email(k.get('owner'))}</td>"
                 f"<td class=num>{_num(k.get('jobs_24h'), 0)}</td>"
                 f"<td class=num>{_num(k.get('hours_24h'))}</td>"
                 f"<td class=num>{_limit(k.get('max_jobs_per_day'))}</td>"
                 f"<td class=num>{_limit(k.get('max_hours_per_day'))}</td>"
                 f"<td class='c-created muted'>{_fmt_date(k.get('created'), tz)}</td>"
                 f"<td>{state}</td><td>{revoke}</td></tr>")
    if not rows:
        rows = "<tr><td colspan=9 class=empty>Ключей пока нет</td></tr>"
    active_n = sum(1 for k in keys if k.get("active"))

    day_raw = stats.get("days")
    day_list = [d for d in day_raw if isinstance(d, dict)] if isinstance(day_raw, list) else []
    max_req = max((_float(d.get("requests")) for d in day_list), default=0.0) or 1.0
    days_rows = "".join(
        f"<tr><td>{_fmt_day(d.get('date'))}</td>"
        f"<td class=num>{_num(d.get('requests'), 0)}</td>"
        f"<td class=num>{_num(d.get('errors'), 0)}</td>"
        f"<td class=num>{_num(d.get('jobs'), 0)}</td>"
        f"<td class=num>{_num(d.get('audio_h'))}</td>"
        f"<td class=bar-cell><div class=bar role=img aria-label='"
        f"{_num(d.get('requests'), 0)} запросов'><i style='width:"
        f"{round(100 * _float(d.get('requests')) / max_req)}%'></i></div></td></tr>"
        for d in day_list
    ) or "<tr><td colspan=6 class=empty>За период запросов не было</td></tr>"

    by_key_raw = stats.get("by_key")
    by_key = [k for k in by_key_raw if isinstance(k, dict)] if isinstance(by_key_raw, list) else []
    key_rows = "".join(
        f"<tr><td class=c-name>{html.escape(str(k.get('name') or '—'))}</td>"
        f"<td class=num>{_num(k.get('requests'), 0)}</td>"
        f"<td class=num>{_num(k.get('jobs'), 0)}</td>"
        f"<td class=num>{_num(k.get('audio_h'))}</td></tr>"
        for k in by_key
    ) or "<tr><td colspan=4 class=empty>—</td></tr>"
    totals_raw = stats.get("totals")
    totals = totals_raw if isinstance(totals_raw, dict) else {}
    total_errors = int(_float(totals.get("errors", sum(_float(d.get("errors")) for d in day_list))))
    notes = [html.escape(err)] if err else []
    if problems:
        notes.append("ответ сервиса неполный: " + html.escape(", ".join(problems)))
    banner = f"<div class='banner'>{'<br>'.join(notes)}</div>" if notes else ""

    return _page(f"""
      <div class=topbar><h1>Ключи и статистика</h1>
        <nav><a href='/prompt'>Промпт для разработчика</a>
        <form method=post action=/logout style='margin:0'><button>Выйти</button></form></nav></div>
      {banner}
      <div class=panel>
        <div class=panel-head><h2>Новый ключ</h2></div>
        <form method=post action=/keys>
          <input type=hidden name=csrf value='{csrf}'>
          <div class=formgrid>
            <div><label for=f-name>Приложение</label><input id=f-name name=name required placeholder=app-razgon></div>
            <div><label for=f-owner>Владелец</label><input id=f-owner name=owner placeholder=owner@example.com></div>
            <div><label for=f-jobs>Задач в сутки</label><input id=f-jobs name=max_jobs_per_day type=number min=1 step=1 placeholder='∞'></div>
            <div><label for=f-hours>Часов аудио в сутки</label><input id=f-hours name=max_hours_per_day type=number min=0.5 step=0.5 placeholder='∞'></div>
            <div class=submit><button class=primary>Выдать</button></div>
          </div>
        </form>
      </div>
      <div class=panel>
        <div class=panel-head><h2>Ключи</h2>
          <span class=muted>{len(keys)} всего · активно {active_n}</span></div>
        <div class=tablewrap tabindex=0 role=region aria-label='Таблица ключей'>
          <table><thead><tr><th>Приложение</th><th class=c-owner>Владелец</th>
          <th>Задач<span class=sub>за 24 ч</span></th><th>Часов<span class=sub>за 24 ч</span></th>
          <th>Лимит задач<span class=sub>в сутки</span></th>
          <th>Лимит часов<span class=sub>в сутки</span></th>
          <th class=c-created>Создан</th><th>Статус</th><th aria-label=Действия></th></tr></thead>
          <tbody>{rows}</tbody></table>
        </div>
      </div>
      <div class=panel>
        <div class=panel-head><h2>Запросы по суткам</h2>
          <form method=get action=/ style='margin:0'>
            <select name=days onchange="this.form.submit()" aria-label=Период>
              {''.join(f"<option value={d} {'selected' if d == days else ''}>{d} дней</option>" for d in sorted({7, 14, 30, 90, days}))}
            </select>
          </form>
        </div>
        <div class=stats>
          <div class=stat><span>Запросы</span><b>{_num(totals.get('requests'), 0)}</b></div>
          <div class=stat><span>Ошибки</span><b>{total_errors}</b></div>
          <div class=stat><span>Задачи</span><b>{_num(totals.get('jobs'), 0)}</b></div>
          <div class=stat><span>Часы аудио</span><b>{_num(totals.get('audio_h'))}</b></div>
        </div>
        <div class=tablewrap tabindex=0 role=region aria-label='Запросы по суткам'>
          <table><thead><tr><th>Дата</th><th>Запросы</th><th>Ошибки</th>
          <th>Задачи</th><th>Часы</th><th>Динамика</th></tr></thead><tbody>{days_rows}</tbody></table>
        </div>
      </div>
      <div class=panel>
        <div class=panel-head><h2>По ключам</h2></div>
        <div class=tablewrap tabindex=0 role=region aria-label='Статистика по ключам'>
          <table><thead><tr><th>Ключ</th><th>Запросы</th><th>Задачи</th>
          <th>Часы</th></tr></thead><tbody>{key_rows}</tbody></table>
        </div>
      </div>""")


@app.get("/prompt", response_class=HTMLResponse)
def prompt_page(request: Request):
    """Готовый промпт для разработчика или ассистента: адреса, авторизация, шаги, лимиты."""
    if redir := _need_auth(request):
        return redir
    base = API_BASE or "https://voice.clawtech.ru:8443"
    text = PROMPT_TEMPLATE.replace("{base}", base)
    body = f"""
      <div class=topbar><h1>Промпт для разработчика</h1>
        <nav><a href='/'>← к ключам</a>
        <button type=button onclick="copyPrompt(this)">Скопировать</button></nav></div>
      <div class=panel>
        <p class=muted style='margin-top:0'>Отдайте этот текст разработчику или ассистенту вместе с ключом
        приложения. Машиночитаемая спецификация —
        <a href='{base}/openapi.json' target=_blank>{base}/openapi.json</a>,
        интерактивная документация — <a href='{base}/docs' target=_blank>{base}/docs</a>.</p>
        <textarea id=promptText readonly style="width:100%;height:58vh;font-family:ui-monospace,Menlo,monospace;
          background:#0d1117;border:1px solid var(--border);border-radius:10px;padding:14px;
          color:var(--fg);white-space:pre;font-size:12.5px;line-height:1.5">{html.escape(text)}</textarea>
      </div>
      <script>
        function copyPrompt(btn) {{
          const el = document.getElementById('promptText');
          el.focus(); el.select();
          navigator.clipboard.writeText(el.value).then(() => {{
            btn.textContent = 'Скопировано';
            setTimeout(() => {{ btn.textContent = 'Скопировать'; }}, 1500);
          }});
        }}
      </script>"""
    return _page(body)


@app.post("/keys")
async def create_key(
    request: Request,
    csrf: str = Form(""),
    name: str = Form(""),
    owner: str = Form(""),
    max_jobs_per_day: str = Form(""),
    max_hours_per_day: str = Form(""),
):
    if redir := _need_auth(request):
        return redir
    if not _csrf_ok(request, csrf):
        return _redirect_error("CSRF")
    payload: dict = {"name": name.strip(), "owner": owner.strip() or None}
    jobs_raw = max_jobs_per_day.strip()
    hours_raw = max_hours_per_day.strip()
    try:
        if jobs_raw:
            jobs = int(jobs_raw)
            if jobs < 1:
                raise ValueError
            payload["max_jobs_per_day"] = jobs
        if hours_raw:
            hours = float(hours_raw.replace(",", "."))
            if not math.isfinite(hours) or hours <= 0:
                raise ValueError
            payload["max_hours_per_day"] = hours
    except ValueError:
        return _redirect_error("лимит должен быть положительным числом")
    status, data = await _api("POST", "/admin/keys", json=payload)
    if status != 201 or not isinstance(data, dict):
        detail = data.get("detail") if isinstance(data, dict) else None
        return _redirect_error(detail or f"HTTP {status}")
    token = data.get("token")
    if not token:
        return _page(f"""
          <h1>Ключ создан, но токен не пришёл</h1>
          <div class=panel>
            <p>Сервис принял заявку, но не вернул токен. Ключ уже существует:
            id <b>{html.escape(str(data.get('id') or '—'))}</b>. Отзовите его в списке
            и выдайте новый — иначе в реестре останется ключ, которым никто не пользуется.</p>
            <p><a href='/'>← вернуться к списку</a></p>
          </div>""")
    # Redirect-after-post: F5 на странице токена не создаёт второй ключ.
    request.session["created"] = {"token": token, "id": data.get("id"), "name": data.get("name")}
    return RedirectResponse("/keys/created", status_code=303)


@app.get("/keys/created", response_class=HTMLResponse)
def created_key(request: Request):
    if redir := _need_auth(request):
        return redir
    data = request.session.pop("created", None)
    if not isinstance(data, dict) or not data.get("token"):
        return RedirectResponse("/", status_code=303)
    return _page(f"""
      <h1>Ключ создан</h1>
      <div class=panel>
        <p>Скопируйте токен сейчас — второй раз он не покажется.</p>
        <div class=token-box>{html.escape(str(data['token']))}</div>
        <p class=muted>Приложение: {html.escape(str(data.get('name') or '—'))} · id {html.escape(str(data.get('id') or '—'))}</p>
        <p><a href='/'>← вернуться к списку</a></p>
      </div>""")


@app.post("/keys/{key_id}/revoke")
async def revoke_key(request: Request, key_id: str, csrf: str = Form("")):
    if redir := _need_auth(request):
        return redir
    if not _csrf_ok(request, csrf):
        return _redirect_error("CSRF")
    if not re.fullmatch(r"[0-9a-f]{6,32}", key_id):
        return _redirect_error("неверный id ключа")
    status, _ = await _api("POST", f"/admin/keys/{quote(key_id, safe='')}/revoke")
    return RedirectResponse("/" if status == 200 else f"/?err={quote(f'отзыв: HTTP {status}', safe='')}",
                            status_code=303)
