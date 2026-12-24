# API

Авторизация: заголовок `Authorization: Bearer <ключ>` или `X-ASR-Key: <ключ>`.
Если `GIGAAM_API_KEY` пуст, проверка выключена.

## ASR (внутри 8080, наружу `https://voice.clawtech.ru:8445`) — `asr/gigaam_server.py`

### `GET /health`
Счётчики и версия модели. Ключ не проверяет.

### `POST /transcribe` (родной маршрут)
multipart: `file`, `timestamps` (bool), `vad` (bool).

```json
{"text": "…", "segments": [{"start": 0.0, "end": 6.37, "text": "…", "words": [{"start": 0.0, "end": 0.44, "text": "Добрый"}]}],
 "words": [...], "duration_s": 35.4, "elapsed_s": 2.09, "rtfx": 16.97}
```

### `POST /v1/audio/transcriptions` (OpenAI-совместимый)
multipart: `file`, `model` (игнорируется), `language` (эхо в ответе),
`response_format` = `json` | `text` | `verbose_json`.

* `json` → `{"text": "..."}`
* `text` → plain text
* `verbose_json` → `{task, language, duration, text, segments[], words[]}`

У v4 e2e-головы в `words[].text` может попадать пунктуация («Коллеги.»), числа
нормализуются цифрами («3 задачи», «1 по документации»).

Порог VAD `GIGAAM_VAD_OVER_S` (25 с): длиннее — автоматически режется silero VAD.
Лимит файла 200 МБ, больше — `413`.

## Диаризация — `diar/gigaam_diar.py`, две роли

Один код, два процесса: `DIAR_ROLE=sync` (8081 → https :8444, только `/v1/audio/transcriptions`)
и `DIAR_ROLE=api` (8082 → https :8443, только `/v1/jobs*`). Запрос не своей роли — `404`.
`GET /health` есть у обоих и показывает `role`, `sync_enabled`, `api_enabled`.

### Синхронная роль (:8444, доступ — только шлюзу)

### `POST /v1/audio/transcriptions`
multipart: `file`, `response_format`, `speakers` (int, необязательно),
`threshold` (float, необязательно), `language`, `model` (игнорируется).

| response_format | Ответ |
|---|---|
| `json` (по умолчанию) | `{"text": "SPEAKER_00: …\nSPEAKER_01: …"}` |
| `text` | plain text с префиксами спикеров |
| `verbose_json` | `{task, language, duration, text, speakers_detected, segments[{start,end,speaker,text,words}], diarization}` |

Поле `diarization` содержит диагностику: `clusters_found`, `threshold`,
`speakers_requested`, `diar_elapsed_s`, `clusters[{cluster, speech_s, segments}]`.
Ограничения: длительность ≤ `DIAR_MAX_SYNC_SEC` (20 мин), иначе `413` с подсказкой
использовать `/v1/jobs`; размер ≤ `DIAR_MAX_UPLOAD_MB` (600 МБ).

### Асинхронная роль (:8443, внешний доступ по токену и ACL)

**Ключ нужен на всех маршрутах, включая чтение.** `GET /v1/jobs`, `/v1/jobs/{id}`,
`/v1/jobs/{id}/result*` без токена отвечают `401`. Персональный ключ приложения
видит только свои задачи: чужая задача — `404` (существование не подтверждаем).
Админский токен и legacy-токен шлюза видят все задачи.

`GET /v1/jobs?limit=N` — не больше 100 записей, `limit<1` приводится к 1.

### `POST /v1/jobs`
multipart: `file`, `speakers`, `threshold`.

`speakers` не передан — число определяется автоматически (порог кластеризации 0.65,
отсев кластеров короче 15 с, слияние близких центроидов). Передан `speakers=N` —
используется ровно N, авто-эвристики не применяются. Если состав встречи известен,
передавайте число: точность выше.

```json
{"job_id": "4ab5e4f1d6344bf9", "status": "queued", "speakers_requested": 10, "threshold": 0.65}
```

### `GET /v1/jobs?limit=20`
Список последних задач: `id, status, filename, speakers, duration, speakers_detected, created, finished, error`.

### `GET /v1/jobs/{id}`
Статус: `queued` | `running` | `done` | `failed`; для `running` есть `running_s`.

### `GET /v1/jobs/{id}/result`
Полный результат (как `verbose_json`, но с `turns[]`, `elapsed_s`, `rtf`).
Пока статус не `done` — `409`.

### `GET /v1/jobs/{id}/result.{txt|srt|rttm}`
Готовые артефакты: текст с префиксами, субтитры SRT, разметка RTTM.

### `GET /health`
Счётчики, число задач по статусам, текущие настройки порогов.

## Готовый промпт для разработчика

В админке есть страница `/prompt`: самодостаточный текст — адреса, авторизация,
шаги вызова, лимиты, коды ошибок, примеры на curl и Python, ссылки на
`/openapi.json`, `/docs`, `/redoc`. Его отдают разработчику или ассистенту
вместе с ключом приложения: описывать API словами не нужно.

## Примеры

```bash
# короткий файл, спикеров не знаем (синхронная роль, только шлюзу)
curl -s -X POST https://voice.clawtech.ru:8444/v1/audio/transcriptions \
  -H "Authorization: Bearer $KEY" -F file=@call.mp3 -F response_format=json

# короткий файл, известно, что трое
curl -s -X POST https://voice.clawtech.ru:8444/v1/audio/transcriptions \
  -H "Authorization: Bearer $KEY" -F file=@call.mp3 -F speakers=3 -F response_format=verbose_json

# четырёхчасовая встреча
ID=$(curl -s -X POST http://host:8081/v1/jobs -H "Authorization: Bearer $KEY" \
        -F file=@meeting.m4a | jq -r .job_id)
while :; do
  S=$(curl -s https://voice.clawtech.ru:8443/v1/jobs/$ID | jq -r .status)
  [ "$S" = done ] && break; [ "$S" = failed ] && break; sleep 30
done
curl -s https://voice.clawtech.ru:8443/v1/jobs/$ID/result.srt > meeting.srt
```

## Лимиты и валидация

| Что | Значение |
|---|---|
| `GET /v1/jobs?limit` | 1..100, отрицательный приводится к 1 |
| `POST /v1/jobs` длительность | до 6 часов; длительность мерим `ffprobe` до постановки |
| `POST /v1/jobs` размер | до 600 МБ |
| `threshold` | 0.10..0.95, иначе `400` |
| `speakers` | 1..12, иначе `400` |
| суточная квота ключа | считается по всем статусам, включая очередь; превышение — `429` |

Задача, упавшая дважды, помечается `failed` и больше не перезапускается: счётчик
`retry_count` защищает от бесконечного цикла после OOM.

## Коды ошибок

| Код | Когда |
|---|---|
| 400 | `speakers` не число или вне 1..`DIAR_MAX_SPEAKERS` |
| 401 | неверный ключ |
| 404 | задача не найдена |
| 409 | результата ещё нет (задача не `done`) |
| 413 | файл больше лимита или длиннее лимита синхронного маршрута |
| 415 | не удалось декодировать аудио (ASR) |

## Ключи и статистика (`/admin/*`, только роль api)

Три вида токенов:

| Токен | Что даёт |
|---|---|
| `GIGAAM_ADMIN_TOKEN` | админские маршруты `/admin/*`; он же годится для `/v1/*` |
| персональный ключ (`vr-…`) | только `/v1/*` от имени приложения; виден в статистике |
| `GIGAAM_API_KEY` (legacy) | и то и другое; остаётся для шлюза и эксплуатации |

Персональные ключи хранятся как `sha256` — токен показывается один раз при выдаче.

### `POST /admin/keys`
```json
{"name": "app-razgon", "owner": "owner@example.com", "max_jobs_per_day": 5, "max_hours_per_day": 8}
```
`201` → `{"id": "…", "name": "app-razgon", "token": "vr-…"}`. Лимиты необязательны;
при превышении `/v1/jobs` отвечает `429`.

### `GET /admin/keys`
Список без токенов: `id, name, owner, created, revoked_at, max_jobs_per_day,
max_hours_per_day, note, jobs_24h, hours_24h, active`.

### `POST /admin/keys/{id}/revoke`
Отзыв: дальнейшие запросы с этим ключом получают `401`.

### `GET /admin/stats?days=14`
```json
{"tz_offset_hours": 3,
 "days": [{"date": "2026-12-02", "requests": 3, "errors": 1, "jobs": 7, "audio_h": 0.21}],
 "by_key": [{"id": "…", "name": "app-razgon", "requests": 2, "jobs": 1, "audio_h": 0.0}],
 "totals": {"requests": 3, "errors": 1, "jobs": 7, "audio_h": 0.21}}
```
Сутки считаются в поясе `DIAR_TZ_OFFSET_HOURS` (по умолчанию Москва). Журнал
`api_requests` хранится `DIAR_STATS_KEEP_DAYS` суток (90), `/health` и `/docs`
не считаются.

### Админка с логином и паролем
`admin/` — отдельное серверное приложение (FastAPI), написанное для публикации на
хостинге приложений провайдера Разгон (`<имя>.apps.app.razgon.ru`). Вход по
логину/паролю, сессия —
подписанная cookie (`Secure`), HTTP перенаправляется на HTTPS кодом `308`. Токен `GIGAAM_ADMIN_TOKEN` и ключи приложений в браузер не
попадают: страница ходит в сервис сама, с сервера.

Порт процесса — `8888` (требование Sky), переменные `API_BASE`,
`API_ADMIN_TOKEN`, `ADMIN_USER`, `ADMIN_PASSWORD_HASH`, `SESSION_SECRET`.
CORS сервису не нужен: запросы серверные.
