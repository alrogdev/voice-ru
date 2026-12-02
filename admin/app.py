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
import os
import secrets
import time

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
PROMPT_TEMPLATE = """# Сервис распознавания речи voice-ru — краткое руководство

## Что это
Сервис на своём железе: транскрипция русской речи + диаризация (кто говорил),
GigaAM v3 + sherpa-onnx. Асинхронный API для длинных записей: встречи, звонки,
до 6 часов на файл.

## Где взять описание API
- Машиночитаемая спецификация (OpenAPI 3.1): {base}/openapi.json
- Swagger UI: {base}/docs
- ReDoc: {base}/redoc
- Текстовая документация и примеры: github.com/alrogdev/voice-ru, файлы
  `docs/API.md` и `docs/TLS.md`

## Доступ
- Базовый адрес: {base}
- Аутентификация: `Authorization: Bearer <ключ>`; ключ выдаёт администратор
  сервиса, выглядит как `vr-...`. Legacy-токен `GIGAAM_API_KEY` — только для шлюза,
  приложениям его не дают.
- Ключ привязан к приложению: у него есть суточные лимиты (задач и часов аудио).
  Превышение → `429` с текстом лимита.

## Как устроен вызов (асинхронно)
1. `POST {base}/v1/jobs` multipart: `file` (до 600 МБ), необязательные
   `speakers` (число спикеров) и `threshold` (порог кластеризации).
   Ответ `202`: `{{"job_id": "...", "status": "queued"}}`.
2. `GET {base}/v1/jobs/{{job_id}}` — статус: `queued`, `running`, `done`, `failed`;
   в `done` есть число найденных спикеров и длительность.
3. `GET {base}/v1/jobs/{{job_id}}/result.json` (или `.txt`, `.srt`, `.rttm`) —
   готовый результат. Пока задача не `done` — `409`.
4. `GET {base}/v1/jobs` — список своих задач (по ключу), с ограничением.

Число спикеров можно не указывать: сервис определит сам по порогу (по умолчанию
0.65, рабочий диапазон 0.60–0.75). Если число известно — передайте `speakers`, точность
выше.

## Ограничения
- Форматы аудио: wav/mp3/m4a/flac/ogg (что понимает libsndfile/ffmpeg хоста).
- Размер файла: до 600 МБ. Длительность задачи: до 6 часов.
- Готовые файлы и результаты хранятся 48 часов, потом удаляются вместе с задачей.
- Очередь одна: несколько длинных записей подряд ждут друг друга.
- Синхронного маршрута для внешних приложений нет (`sync` открыт только шлюзу).

## Примеры

curl:
```bash
KEY='vr-...'
ID=$(curl -s -X POST {base}/v1/jobs \\
        -H "Authorization: Bearer $KEY" -F file=@meeting.m4a \\
      | jq -r .job_id)
while :; do
  S=$(curl -s {base}/v1/jobs/$ID -H "Authorization: Bearer $KEY" | jq -r .status)
  [ "$S" = done ] && break
  [ "$S" = failed ] && break
  sleep 30
done
curl -s {base}/v1/jobs/$ID/result.srt -H "Authorization: Bearer $KEY" > meeting.srt
```

Python (requests):
```python
import requests, time

BASE = "{base}"
KEY = "vr-..."
H = {{"Authorization": f"Bearer {{KEY}}"}}

with open("meeting.m4a", "rb") as f:
    r = requests.post(f"{{BASE}}/v1/jobs", headers=H,
                      files={{"file": f}}, data={{"speakers": 4}}, timeout=300)
r.raise_for_status()
job = r.json()["job_id"]

while True:
    s = requests.get(f"{{BASE}}/v1/jobs/{{job}}", headers=H).json()
    if s["status"] in ("done", "failed"):
        break
    time.sleep(30)

print(requests.get(f"{{BASE}}/v1/jobs/{{job}}/result.json", headers=H).json())
```

## Коды ошибок
- `401` — нет или неверный ключ; `403` — админский маршрут без админского токена.
- `404` — задача не найдена или принадлежит другому ключу.
- `409` — результат запрошен до завершения задачи.
- `413` — файл больше лимита.
- `429` — исчерпан суточный лимит ключа.
- `500` — ошибка обработки, в теле `detail`.

## Чего не делать
- Не ходить на `/admin/*`: это админские маршруты, ключ приложения там не работает.
- Не рассчитывать на синхронный ответ: длинная запись обрабатывается минутами,
  считайте время по статусу задачи, а не по таймауту запроса.
- Не зашивать ключ в клиентское приложение (браузер/мобильный APK) — только сервер.
"""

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

CSS = """
:root { --bg:#0f1216; --panel:#161b22; --border:#2a313c; --fg:#e6edf3; --muted:#8b949e;
        --accent:#4493f8; --ok:#3fb950; --err:#f85149; }
* { box-sizing:border-box; }
body { margin:0; padding:24px; background:var(--bg); color:var(--fg);
       font:14px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif; }
h1 { font-size:18px; margin:0 0 16px; font-weight:600; }
h2 { font-size:14px; margin:0 0 12px; color:var(--muted); font-weight:500;
     text-transform:uppercase; letter-spacing:.04em; }
.panel { background:var(--panel); border:1px solid var(--border); border-radius:10px; padding:16px; margin-bottom:16px; }
label { display:block; font-size:12px; color:var(--muted); margin-bottom:4px; }
input, button, select { font:inherit; color:var(--fg); background:#0d1117; border:1px solid var(--border);
                        border-radius:6px; padding:7px 10px; }
input { width:100%; }
button { background:#21262d; cursor:pointer; }
button.primary { background:var(--accent); border-color:var(--accent); color:#fff; }
button.danger { color:var(--err); }
.row { display:flex; gap:12px; flex-wrap:wrap; align-items:flex-end; }
.row > div { flex:1 1 160px; }
table { width:100%; border-collapse:collapse; font-size:13px; }
th, td { text-align:left; padding:7px 8px; border-bottom:1px solid var(--border); }
th { color:var(--muted); font-size:12px; font-weight:500; text-transform:uppercase; }
td.num { text-align:right; font-variant-numeric:tabular-nums; }
.pill { padding:1px 8px; border-radius:999px; font-size:11px; border:1px solid var(--border); }
.pill.on { color:var(--ok); border-color:#238636; }
.pill.off { color:var(--err); border-color:#5a1f1f; }
.banner { padding:10px 12px; border-radius:8px; margin-bottom:12px; background:#3d1418;
          border:1px solid #5a1f1f; color:#ffb4ab; }
.muted { color:var(--muted); }
.token-box { background:#0d1117; border:1px dashed var(--accent); border-radius:8px; padding:12px;
             margin:12px 0; word-break:break-all; font-family:ui-monospace,Menlo,monospace; }
.topbar { display:flex; justify-content:space-between; align-items:center; margin-bottom:16px; }
.bar { height:8px; background:#0d1117; border-radius:4px; overflow:hidden; }
.bar > i { display:block; height:8px; background:var(--accent); }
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
        return hmac.compare_digest(password, ADMIN_PASSWORD)
    return False


def _page(body: str, title: str = "voice-ru · админка") -> HTMLResponse:
    return HTMLResponse(
        f"<!doctype html><html lang=ru><head><meta charset=utf-8>"
        f"<meta name=viewport content='width=device-width,initial-scale=1'>"
        f"<title>{html.escape(title)}</title><style>{CSS}</style></head><body>{body}</body></html>"
    )


def _login_page(err: str = "") -> HTMLResponse:
    banner = f"<div class='banner'>{html.escape(err)}</div>" if err else ""
    return _page(f"""
      <h1>voice-ru · вход</h1>
      {banner}
      <div class='panel' style='max-width:420px'>
        <form method=post action=/login>
          <label>Логин</label><input name=username autocomplete=username value="admin">
          <div style='height:10px'></div>
          <label>Пароль</label><input type=password name=password autocomplete=current-password>
          <div style='height:14px'></div>
          <button class=primary type=submit>Войти</button>
        </form>
      </div>""")


def _need_auth(request: Request) -> RedirectResponse | None:
    return None if request.session.get("u") else RedirectResponse("/login", status_code=303)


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


def _fmt_date(ts: float | None) -> str:
    if not ts:
        return "—"
    return time.strftime("%d.%m.%y %H:%M", time.gmtime(ts + 3 * 3600))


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
    if hmac.compare_digest(username.strip(), ADMIN_USER) and _verify(password):
        request.session["u"] = username.strip()
        request.session["csrf"] = secrets.token_hex(16)
        return RedirectResponse("/", status_code=303)
    return _login_page("Неверный логин или пароль")


@app.post("/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/login", status_code=303)


@app.get("/", response_class=HTMLResponse)
async def dashboard(request: Request, days: int = 14, err: str = "", ok: str = ""):
    if redir := _need_auth(request):
        return redir
    csrf = request.session.setdefault("csrf", secrets.token_hex(16))
    days = max(1, min(days, 90))
    try:
        _, keys = await _api("GET", "/admin/keys")
        _, stats = await _api("GET", f"/admin/stats?days={days}")
    except Exception as exc:                           # noqa: BLE001
        return _page(f"<div class='banner'>Сервис недоступен: {html.escape(str(exc))}</div>")

    keys = keys if isinstance(keys, list) else []
    stats = stats if isinstance(stats, dict) else {}
    rows = ""
    for k in keys:
        revoke = ""
        if k.get("active"):
            revoke = (f"<form method=post action='/keys/{k['id']}/revoke' style='margin:0'>"
                      f"<input type=hidden name=csrf value='{csrf}'>"
                      f"<button class=danger>Отозвать</button></form>")
        rows += (f"<tr><td>{html.escape(k['name'])}</td>"
                 f"<td class=muted>{html.escape(k.get('owner') or '—')}</td>"
                 f"<td class=num>{k.get('jobs_24h', 0)}</td>"
                 f"<td class=num>{k.get('hours_24h', 0)}</td>"
                 f"<td class='num muted'>{k.get('max_jobs_per_day') or '∞'} / {k.get('max_hours_per_day') or '∞'}</td>"
                 f"<td class=muted>{_fmt_date(k.get('created'))}</td>"
                 f"<td><span class='pill {'on' if k.get('active') else 'off'}'>"
                 f"{'активен' if k.get('active') else 'отозван'}</span></td>"
                 f"<td>{revoke}</td></tr>")
    if not rows:
        rows = "<tr><td colspan=8 class=muted>Ключей пока нет</td></tr>"

    days_rows, max_req = "", 1
    for d in stats.get("days", []):
        max_req = max(max_req, d["requests"])
    for d in stats.get("days", []):
        width = round(100 * d["requests"] / max_req)
        days_rows += (f"<tr><td>{d['date']}</td><td class=num>{d['requests']}</td>"
                      f"<td class=num>{d['errors']}</td><td class=num>{d['jobs']}</td>"
                      f"<td class=num>{d['audio_h']}</td>"
                      f"<td style='width:120px'><div class=bar><i style='width:{width}%'></i></div></td></tr>")
    if not days_rows:
        days_rows = "<tr><td colspan=6 class=muted>За период запросов не было</td></tr>"

    key_rows = "".join(
        f"<tr><td>{html.escape(k['name'])}</td><td class=num>{k['requests']}</td>"
        f"<td class=num>{k['jobs']}</td><td class=num>{k['audio_h']}</td></tr>"
        for k in stats.get("by_key", [])
    ) or "<tr><td colspan=4 class=muted>—</td></tr>"
    totals = stats.get("totals", {})
    banner = f"<div class='banner'>{html.escape(err)}</div>" if err else ""

    return _page(f"""
      <div class=topbar><h1>voice-ru · ключи и статистика</h1>
        <div><a href='/prompt' style='color:var(--accent);margin-right:16px'>Промпт для разработчика</a>
        <form method=post action=/logout style='margin:0;display:inline'><button>Выйти</button></form></div></div>
      {banner}
      <div class=panel><h2>Новый ключ</h2>
        <form method=post action=/keys>
          <input type=hidden name=csrf value='{csrf}'>
          <div class=row>
            <div><label>Приложение</label><input name=name required placeholder=app-razgon></div>
            <div><label>Владелец</label><input name=owner placeholder=owner@example.com></div>
            <div><label>Задач в сутки</label><input name=max_jobs_per_day type=number min=1 placeholder='∞'></div>
            <div><label>Часов аудио в сутки</label><input name=max_hours_per_day type=number min=0.5 step=0.5 placeholder='∞'></div>
            <div style='flex:0 0 auto'><button class=primary>Выдать</button></div>
          </div>
        </form>
      </div>
      <div class=panel><h2>Ключи</h2>
        <table><thead><tr><th>Приложение</th><th>Владелец</th><th class=num>Задач/24ч</th>
        <th class=num>Часов/24ч</th><th class=num>Лимиты</th><th>Создан</th><th>Статус</th><th></th></tr></thead>
        <tbody>{rows}</tbody></table>
      </div>
      <div class=panel><h2>Запросы по суткам</h2>
        <form method=get action=/ style='margin-bottom:12px'>
          <select name=days onchange="this.form.submit()">
            {''.join(f"<option value={d} {'selected' if d == days else ''}>{d} дней</option>" for d in (7, 14, 30, 90))}
          </select>
        </form>
        <table><thead><tr><th>Дата</th><th class=num>Запросы</th><th class=num>Ошибки</th>
        <th class=num>Задачи</th><th class=num>Часы</th><th></th></tr></thead><tbody>{days_rows}</tbody></table>
        <p class=muted>всего: {totals.get('requests', 0)} запросов, {totals.get('jobs', 0)} задач,
        {totals.get('audio_h', 0)} ч</p>
      </div>
      <div class=panel><h2>По ключам</h2>
        <table><thead><tr><th>Ключ</th><th class=num>Запросы</th><th class=num>Задачи</th>
        <th class=num>Часы</th></tr></thead><tbody>{key_rows}</tbody></table>
      </div>""")


@app.get("/prompt", response_class=HTMLResponse)
def prompt_page(request: Request):
    """Готовый промпт для разработчика или ассистента: адреса, авторизация, шаги, лимиты."""
    if redir := _need_auth(request):
        return redir
    base = API_BASE or "https://voice.clawtech.ru:8443"
    text = PROMPT_TEMPLATE.format(base=base)
    body = f"""
      <div class=topbar><h1>Промпт для разработчика</h1>
        <div><a href='/' style='color:var(--accent);margin-right:16px'>← к ключам</a>
        <button type=button onclick="copyPrompt(this)">Скопировать</button></div></div>
      <div class=panel>
        <p class=muted>Отдайте этот текст разработчику или ассистенту вместе с ключом
        приложения. Машиночитаемая спецификация —
        <a href='{base}/openapi.json' target=_blank style='color:var(--accent)'>{base}/openapi.json</a>,
        интерактивная документация — <a href='{base}/docs' target=_blank style='color:var(--accent)'>{base}/docs</a>.</p>
        <textarea id=promptText readonly style="width:100%;height:58vh;font-family:ui-monospace,Menlo,monospace;
          background:#0d1117;border:1px solid var(--border);border-radius:8px;padding:12px;
          color:var(--fg);white-space:pre;font-size:12.5px">{html.escape(text)}</textarea>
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
    if not hmac.compare_digest(csrf, request.session.get("csrf", "")):
        return RedirectResponse("/?err=CSRF", status_code=303)
    payload: dict = {"name": name.strip(), "owner": owner.strip() or None}
    if max_jobs_per_day.strip():
        payload["max_jobs_per_day"] = int(max_jobs_per_day)
    if max_hours_per_day.strip():
        payload["max_hours_per_day"] = float(max_hours_per_day)
    status, data = await _api("POST", "/admin/keys", json=payload)
    if status != 201 or not isinstance(data, dict):
        detail = (data or {}).get("detail") if isinstance(data, dict) else None
        return RedirectResponse(f"/?err={html.escape(str(detail or status))}", status_code=303)
    return _page(f"""
      <h1>Ключ создан</h1>
      <div class=panel>
        <p>Скопируйте токен сейчас — второй раз он не покажется.</p>
        <div class=token-box>{html.escape(data['token'])}</div>
        <p class=muted>Приложение: {html.escape(str(data.get('name')))} · id {html.escape(str(data.get('id')))}</p>
        <p><a href='/' style='color:var(--accent)'>← вернуться к списку</a></p>
      </div>""")


@app.post("/keys/{key_id}/revoke")
async def revoke_key(request: Request, key_id: str, csrf: str = Form("")):
    if redir := _need_auth(request):
        return redir
    if not hmac.compare_digest(csrf, request.session.get("csrf", "")):
        return RedirectResponse("/?err=CSRF", status_code=303)
    status, _ = await _api("POST", f"/admin/keys/{key_id}/revoke")
    return RedirectResponse("/" if status == 200 else "/?err=revoke", status_code=303)
