# Админка voice-ru

Серверное приложение на платформе Sky: вход по логину и паролю, выдача и отзыв
ключей API, статистика запросов по суткам.

## Почему сервер, а не статическая страница

Админский токен и пароль не должны попадать в браузер: страница ходит в сервис
сама, токен держит в переменных окружения, а сессия администратора — подписанная
cookie. Пароль проверяется на сервере (scrypt), в HTML его нет.

## Переменные окружения

| Переменная | Что |
|---|---|
| `API_BASE` | `http://voice.clawtech.ru:8082` |
| `API_ADMIN_TOKEN` | `GIGAAM_ADMIN_TOKEN` сервиса (приватная переменная платформы) |
| `ADMIN_USER` | логин администратора, по умолчанию `admin` |
| `ADMIN_PASSWORD_HASH` | `scrypt$salt$hash` из `hash_password.py` (предпочтительно) |
| `ADMIN_PASSWORD` | пароль открытым текстом (простой вариант) |
| `SESSION_SECRET` | секрет подписи cookie |

## Развёртывание

```bash
sky app create voice-ru-admin python
sky env set voice-ru-admin \
  API_BASE=http://voice.clawtech.ru:8082 \
  API_ADMIN_TOKEN=<GIGAAM_ADMIN_TOKEN> -p \
  ADMIN_USER=admin \
  SESSION_SECRET=<случайная строка> -p
sky env set voice-ru-admin \
  ADMIN_PASSWORD_HASH="$(python3 admin/hash_password.py 'ваш-пароль')" -p
cd admin && sky app deploy -a voice-ru-admin .
sky app bind voice-ru-admin
```

Порт процесса — `8888` (требование платформы), задан в `Procfile`.
Публичный адрес: `http://voice-ru-admin.apps.app.razgon.ru`.

## Ограничения

* Платформа отдаёт публичные имена только по HTTP; TLS — отдельным CNAME.
* Логин защищает от случайных посетителей, но по HTTP трафик не шифруется:
  держать админку в офисной сети/VPN.
* Ключи приложений показываются один раз (в сервисе хранится sha256).
