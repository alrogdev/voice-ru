# API

Авторизация: заголовок `Authorization: Bearer <ключ>` или `X-ASR-Key: <ключ>`.
Если `GIGAAM_API_KEY` пуст, проверка выключена.

## ASR (порт 8080) — `asr/gigaam_server.py`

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

Порог VAD `GIGAAM_VAD_OVER_S` (25 с): длиннее — автоматически режется silero VAD.
Лимит файла 200 МБ, больше — `413`.

## Диаризация — `diar/gigaam_diar.py`, две роли

Один код, два процесса: `DIAR_ROLE=sync` (порт 8081, только `/v1/audio/transcriptions`)
и `DIAR_ROLE=api` (порт 8082, только `/v1/jobs*`). Запрос не своей роли — `404`.
`GET /health` есть у обоих и показывает `role`, `sync_enabled`, `api_enabled`.

### Синхронная роль (порт 8081, доступ — только шлюзу)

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

### Асинхронная роль (порт 8082, внешний доступ по токену и ACL)

### `POST /v1/jobs`
multipart: `file`, `speakers`, `threshold`.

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

## Примеры

```bash
# короткий файл, спикеров не знаем
curl -s -X POST http://host:8081/v1/audio/transcriptions \
  -H "Authorization: Bearer $KEY" -F file=@call.mp3 -F response_format=json

# короткий файл, известно, что трое
curl -s -X POST http://host:8081/v1/audio/transcriptions \
  -H "Authorization: Bearer $KEY" -F file=@call.mp3 -F speakers=3 -F response_format=verbose_json

# четырёхчасовая встреча
ID=$(curl -s -X POST http://host:8081/v1/jobs -H "Authorization: Bearer $KEY" \
        -F file=@meeting.m4a | jq -r .job_id)
while :; do
  S=$(curl -s http://host:8081/v1/jobs/$ID | jq -r .status)
  [ "$S" = done ] && break; [ "$S" = failed ] && break; sleep 30
done
curl -s http://host:8081/v1/jobs/$ID/result.srt > meeting.srt
```

## Коды ошибок

| Код | Когда |
|---|---|
| 400 | `speakers` не число или вне 1..`DIAR_MAX_SPEAKERS` |
| 401 | неверный ключ |
| 404 | задача не найдена |
| 409 | результата ещё нет (задача не `done`) |
| 413 | файл больше лимита или длиннее лимита синхронного маршрута |
| 415 | не удалось декодировать аудио (ASR) |
