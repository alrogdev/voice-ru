# voice-ru

Распознавание русской речи и диаризация спикеров на своём железе: GigaAM v3 (ONNX, int8)
плюс pyannote-сегментация и 3D-Speaker эмбеддинги в sherpa-onnx. CPU-only, без GPU и без torch.

Два сервиса, один хост:

| Сервис | Порт | Что делает | Кто ходит |
|---|---|---|---|
| `asr/gigaam_server.py` | 8080 | OpenAI-совместимая транскрипция: `POST /v1/audio/transcriptions` | только LiteLLM |
| `diar/gigaam_diar.py`, `DIAR_ROLE=sync` | 8081 | то же плюс спикеры, короткие файлы (≤ 20 мин) | только LiteLLM |
| `diar/gigaam_diar.py`, `DIAR_ROLE=api` | 8082 | асинхронные задачи `/v1/jobs` (до 6 ч) | внешние потребители по токену и ACL |

Один и тот же код (`diar/gigaam_diar.py`) поднимается двумя экземплярами: роль
`sync` не отдаёт `/v1/jobs`, роль `api` не отдаёт транскрипцию. Так границы
задаются на уровне процесса, а не одним ufw-правилом на порт.

## Быстрый старт

```bash
pip install -r diar/requirements.txt
./deploy/models/download.sh ./models
export GIGAAM_API_KEY=change-me
uvicorn diar.gigaam_diar:app --host 0.0.0.0 --port 8081
```

```bash
# короткий файл: спикеров не знаем — определится автоматом
curl -s -X POST localhost:8081/v1/audio/transcriptions \
  -H "Authorization: Bearer change-me" -F file=@call.mp3
# SPEAKER_00: Добрый день.
# SPEAKER_01: Здравствуйте, слушаю вас.

# часовой файл: задача, потом результат
ID=$(curl -s -X POST localhost:8081/v1/jobs -H "Authorization: Bearer change-me" \
     -F file=@meeting.m4a | jq -r .job_id)
curl -s localhost:8081/v1/jobs/$ID/result.srt
```

## Как определяется число спикеров

* `speakers=N` в форме — жёстко N кластеров;
* без параметра — порог сходства AHC (`DIAR_THRESHOLD`, по умолчанию 0.65), затем
  отсев кластеров с речью меньше 3 с, слияние кластеров с близкими центроидами,
  ограничение сверху `DIAR_MAX_SPEAKERS=12`.

На синтетическом корпусе (4 голоса, 8 реплик) авто-режим даёт 4 кластера без
разбиений и склеек; сетка порогов 0.55–0.75 даёт то же самое. На реальных записях
порог стоит откалибровать: см. `tests/`.

## Документация

* [`docs/API.md`](docs/API.md) — маршруты, параметры, коды ошибок.
* [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) — как устроено и почему два процесса.
* [`docs/LITELLM.md`](docs/LITELLM.md) — подключение к LiteLLM и почему через прокси
  проходит только текст.
* [`docs/DEPLOY.md`](docs/DEPLOY.md) — systemd и Docker, ufw, диагностика.

## Ограничения

* Через LiteLLM доступна только текстовая форма (`SPEAKER_00: …`): прокси разбирает
  ответ в `{text, usage}` и падает на лишних полях. Структуру берите напрямую.
* Синхронный маршрут — до 20 мин; длиннее — `/v1/jobs`.
* Перекрывающуюся речь размечаем по доминирующему говорящему: диаризация не
  поддерживает одновременных спикеров в одном сегменте.
* 10+ спикеров в часовой записи — на пределе качества AHC; если число известно,
  передавайте его явно.

## Лицензии

Код этого репозитория — MIT (см. `LICENSE`). Модели: GigaAM v3 — MIT (Sber),
pyannote segmentation-3.0 — MIT (CNRS), 3D-Speaker CAM++ — Apache-2.0 (по
документации проекта 3D-Speaker). Перед коммерческим использованием сверьте
лицензии моделей на их страницах.
