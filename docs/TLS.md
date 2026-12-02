# TLS на voice-хосте

Снаружи сервис доступен только по HTTPS. Плейнтекст-порты `8080`/`8081`/`8082`
больше не слушают внешние интерфейсы: процессы uvicorn привязаны к `127.0.0.1`,
а вход — через Caddy.

| Публичный адрес | Куда | Кто ходит |
|---|---|---|
| `https://voice.clawtech.ru:8445` | `127.0.0.1:8080` — ASR | только шлюз LiteLLM |
| `https://voice.clawtech.ru:8444` | `127.0.0.1:8081` — синхронная диаризация | только шлюз LiteLLM |
| `https://voice.clawtech.ru:8443` | `127.0.0.1:8082` — API задач, `/admin/*`, `/docs` | офис, VPN, подсеть платформы админки, agent/bot-clawtech |
| `http://voice.clawtech.ru:80` | только ACME http-01 | Let's Encrypt |

## Сертификат

* Caddy выпускает и продлевает сертификат сам (`Let's Encrypt`, `CN=voice.clawtech.ru`),
  хранит его в `/var/lib/caddy/.local/share/caddy/certificates/`.
* Используется **HTTP-01**: `voice.clawtech.ru` указывает на этот хост, порт 80
  открыт в ufw исключительно для валидации.
* DNS-01 через панель `dns.razgon.ru` не годится: правки зоны не публикуются на
  NS (проверено 02.12.2026; подробности — во внутренней вики, страница
  `finding-razgon-dns-commit-not-published`).

Проверка срока и цепочки:

```bash
echo | openssl s_client -connect voice.clawtech.ru:8443 \
  -servername voice.clawtech.ru 2>/dev/null | openssl x509 -noout -subject -dates
```

## Устройство

`deploy/Caddyfile` — три сайта на одном имени, каждый проксирует свой loopback-порт.
Юниты systemd держат `--host 127.0.0.1` (у ASR — `GIGAAM_HOST=127.0.0.1`),
поэтому обойти Caddy снаружи нельзя: ufw пускает только `8443`/`8444`/`8445`,
и каждая из этих дыр открыта узкому списку адресов.

## Обновление сертификата

Caddy продлевает за 30 дней до истечения, отдельного cron не нужно. Если сервис
переехал и валидация сломалась — смотреть `journalctl -u caddy | grep -i acme`:
типовая ошибка `Timeout during connect (likely firewall problem)` означает, что
закрыт порт 80 (он нужен только на время валидации, но открытым должен быть всегда).

## Что нужно помнить при смене адресов

1. `api_base` в LiteLLM указывает на `https://…:8445/v1` и `…:8444/v1`.
2. `API_BASE` админки — `https://…:8443`.
3. Клиенты, которые раньше ходили на `http://…:8082`, теперь идут на `https://…:8443`;
   путь и токен те же.
