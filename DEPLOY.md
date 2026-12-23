# Деплой shubnikov.me

Сайт обновляется сам: push в `master` → GitHub Actions прогоняет проверки и тесты →
собирает образ `steveshuba/my-site-app:latest` → Portainer перезапускает сайт.
Если проверки или тесты не прошли, образ не собирается и сайт остаётся прежним.

## 1. Один раз на сервере, до деплоя

**Секретный ключ.** Без `DJANGO_SECRET_KEY` (32+ символа) сайт теперь не запустится — так и задумано:
ключ из кода виден всем. Проверьте, что он задан в `.env` сервера / переменных стека в Portainer.
Новый ключ: `python -c "import secrets; print(secrets.token_urlsafe(50))"`.
Если ключ поменять, все выйдут из аккаунтов, а API-ключ PrinceAI придётся ввести в админке заново.

**nginx** (`nginx.conf` на сервере, он не в git). В каждый блок `location / { ... }` добавить:

```nginx
        proxy_read_timeout 300s;   # ответ PrinceAI может идти дольше 60 секунд
        proxy_send_timeout 300s;
        proxy_buffering    off;    # текст ответа появляется сразу, а не в конце
```

и в каждый `server { ... }` строку `server_tokens off;` (не показывать версию nginx).
Применить: `docker exec webserver nginx -t && docker exec webserver nginx -s reload`.

**Версия PostgreSQL.** В `docker-compose.yml` стоит `postgres:latest`: при обновлении образа новая основная
версия не откроет старые данные. Узнать версию на сервере и закрепить её (например `postgres:17`):

```sh
docker exec website-db psql -U admin -d my_website_db -c "SHOW server_version;"
```

**Пароль базы данных** сейчас `secret`. База не открыта в интернет, но пароль лучше сменить
(пароль без кавычек, например из `secrets.token_urlsafe(24)`):

```sh
docker exec -it website-db psql -U admin -d my_website_db -c "ALTER USER admin WITH PASSWORD 'НОВЫЙ_ПАРОЛЬ';"
```

затем `DJANGO_DB_PASSWORD=НОВЫЙ_ПАРОЛЬ` в `.env` сервера и перезапуск стека.

## 2. Выкатить

1. Слить ветку `AI` в `master` (конфликтов нет; миграции после слияния полные) и сделать push.
2. Во вкладке Actions на GitHub дождаться зелёных `test` и `build-and-push`.
3. В логах контейнера `website-app` должны быть `Applying ... OK` и `Using worker: gthread`.

## 3. Проверить после деплоя

- https://shubnikov.me, https://shop.shubnikov.me и https://admin.shubnikov.me открываются.
- Вход в админку работает. После 10 неверных паролей с одного IP вход закрывается на 15 минут —
  если закрыли себя, просто подождите.
- Админка → PrinceAI settings: провайдер **NVIDIA**, ввести ключ `nvapi-…`, сохранить —
  админка сама проверит ключ.
- Чат https://shubnikov.me/ai/ отвечает, в режиме Thinking ответ не обрывается.

## 4. Бот рассылки удалён

Команды `bot_sender` и `authBot` (рассылка с личного аккаунта) удалены из проекта. Чтобы старый вход
не остался работать:

- Telegram → Настройки → Устройства: завершить сеанс, который создал юзербот.
- @BotFather: отозвать токен бота рассылки (`/revoke`) или удалить бота.
- Portainer: удалить переменные `TELEGRAM_USERBOT_TOKEN`, `TELEGRAM_USERBOT_API_ID`, `TELEGRAM_USERBOT_API_HASH`.

## 5. Ключи, которые попадали в переписку

Ключи, которые когда-либо вставлялись в чаты (Groq, OpenRouter, Gemini и другие), лучше
отозвать в кабинете сервиса и выпустить новые, а новые вводить только в админке.
