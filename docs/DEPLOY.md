# Развёртывание

## Требования

* Linux, 8 vCPU, ≥7 ГБ RAM, ≥3 ГБ диска (веса + временные файлы); GPU не нужен.
* `ffmpeg` (декод m4a/aac), `libsndfile`, Python 3.12.
* Сеть до huggingface.co при первом старте (веса GigaAM v4 ~250 МБ) или заранее прогретый кэш.

## Вариант 1: systemd (эталонный)

```bash
# 1. пользователь и каталоги
useradd -r -s /usr/sbin/nologin gigaam || true
install -d -o gigaam -g gigaam /srv/gigaam /srv/gigaam-diar /var/lib/gigaam-diar/jobs

# 2. код (из этого репозитория)
install -o gigaam -g gigaam -m 644 asr/gigaam_server.py  /srv/gigaam/
install -o gigaam -g gigaam -m 644 diar/gigaam_diar.py   /srv/gigaam-diar/

# 3. окружения
python3 -m venv /srv/gigaam/venv      && /srv/gigaam/venv/bin/pip install -r asr/requirements.txt
python3 -m venv /srv/gigaam-diar/venv && /srv/gigaam-diar/venv/bin/pip install -r diar/requirements.txt
# если в системе нет python3-venv: curl -sS https://bootstrap.pypa.io/get-pip.py | /srv/.../venv/bin/python

# 4. секреты
install -o gigaam -g gigaam -m 600 deploy/env.example /srv/gigaam/.env
$EDITOR /srv/gigaam/.env          # задать GIGAAM_API_KEY

# 5. модели диаризации
sudo -u gigaam ./deploy/models/download.sh /srv/gigaam-diar/models

# 6. юниты
install -m 644 deploy/gigaam.service deploy/gigaam-diar.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now gigaam gigaam-diar
systemctl show gigaam-diar -p MemoryMax -p CPUQuota   # 3.0G / 500%
curl -s 127.0.0.1:8080/health && curl -s 127.0.0.1:8081/health
curl -s https://voice.clawtech.ru:8443/health   # через TLS-терминатор
```

### Обязательные переменные

| Переменная | Зачем |
|---|---|
| `GIGAAM_API_KEY` | без него сервис открыт всем; в юните стоит `GIGAAM_REQUIRE_KEY=1` — с пустым ключом процесс не стартует |
| `GIGAAM_MAX_SECONDS` | лимит длительности (по умолчанию 1800 с), длиннее — `413` ещё до инференса |
| `GIGAAM_MAX_BYTES` | лимит размера файла (200 МБ) |
| `GIGAAM_ADMIN_TOKEN` | админские маршруты диаризации |

## Сеть и ufw

Процессы слушают **только `127.0.0.1`**: `8080` — ASR, `8081` — диаризация для
шлюза, `8082` — API длинных записей. Наружу открыт Caddy с сертификатом
Let's Encrypt (см. `docs/TLS.md`): `8445` → ASR, `8444` → sync, `8443` → api.

```bash
apt-get install -y caddy
cp deploy/Caddyfile /etc/caddy/Caddyfile && systemctl restart caddy   # выпустит сертификат

ufw allow 80/tcp                # только ACME http-01
# шлюз: транскрипция и синхронная диаризация
ufw allow from <gateway-ip> to any port 8445 proto tcp
ufw allow from <gateway-ip> to any port 8444 proto tcp
# API длинных записей: подсети потребителей + доверенные хосты
ufw allow from 203.0.113.0/24 to any port 8443 proto tcp
ufw allow from <trusted-host-ip> to any port 8443 proto tcp
```

Экземпляры поднимаются двумя юнитами с разными ролями:

```bash
systemctl enable --now gigaam-diar gigaam-diar-api      # 8081 sync, 8082 api
curl -s localhost:8081/health                           # "role":"sync"
curl -s localhost:8082/health                           # "role":"api"
```

Проверка с постороннего адреса должна давать таймаут (`000`), а не `401`:
`401` означает, что пакет дошёл и его отсёк только токен.

## Вариант 2: Docker

```bash
cp docker/compose.yml . && cp deploy/env.example .env
./deploy/models/download.sh ./models
docker compose -f compose.yml up -d --build
```

**Важно:** публикация портов (`ports:`) в Docker вставляет правила в iptables в
обход ufw — порт окажется доступен всем, даже если ufw его не разрешает.
В `compose.yml` поэтому порты публикуются только на `127.0.0.1`. Если сервис
должен быть доступен снаружи, публикуйте на конкретный адрес или используйте
`ufw-docker`.

## Обновление

```bash
systemctl stop gigaam-diar
install -m 644 diar/gigaam_diar.py /srv/gigaam-diar/
systemctl start gigaam-diar && curl -s localhost:8081/health
```

Незавершённые задачи при рестарте возвращаются в очередь автоматически.
Откат: вернуть предыдущую копию файла и перезапустить юнит.

## Диагностика

| Симптом | Причина |
|---|---|
| `413` на синхронном маршруте | файл длиннее `DIAR_MAX_SYNC_SEC` — используйте `/v1/jobs` |
| `409` на `/result` | задача ещё не `done` |
| лишний спикер в отчёте | порог `DIAR_THRESHOLD` низковат: поднять на 0.05 |
| двое слиты в одного | порог высок: понизить или передать `speakers=N` |
| `RuntimeError: ffmpeg` | не установлен ffmpeg или формат не декодируется |
| пустой текст | в записи нет речи: VAD молчание отбрасывает (это не ошибка) |

## Ресурсы на длинных записях

Часовая запись: ~9 мин диаризации + ~4 мин ASR (при RTFx 16). Четырёхчасовая —
~50 мин суммарно, пик RAM ≈ 1 ГБ на массив 16 кГц float32 плюс модели.
Обрабатывается одна задача за раз; синхронные запросы в это время стоят в очереди
за мьютексом моделей — для коротких сообщений держите отдельный процесс `asr`.
