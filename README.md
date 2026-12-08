<p align="center">
  <img src="assets/openspybot-icon.png" alt="Логотип Open Spy Bot" width="180">
</p>

<table align="center">
  <tr>
    <td><img src="open_spy_bot/static/demo-1-timed-media.gif" alt="Скачивание медиа с таймером" width="240"></td>
    <td><img src="open_spy_bot/static/demo-2-edited-message.gif" alt="Уведомление об изменении сообщения собеседником" width="240"></td>
    <td><img src="open_spy_bot/static/demo-3-deleted-message.gif" alt="Уведомление об удалении сообщения собеседником" width="240"></td>
  </tr>
  <tr>
    <td align="center">Видео 1: Скачивание медиа с таймером</td>
    <td align="center">Видео 2: Уведомление об изменении сообщения собеседником</td>
    <td align="center">Видео 3: Уведомление об удалении сообщения собеседником</td>
  </tr>
</table>

<h1 align="center">Open Spy Bot</h1>

![Open Spy Bot in Telegram](assets/github-banner.png)

Telegram-бот присылает уведомления о правках и удалениях обычных текстовых сообщений в личных чатах с согласия собеседника. Код открыт для проверки, бота можно запустить у себя. Буфер сообщений хранится только в памяти до 24 часов. Вдохновлено [@DialogSpyBot](https://t.me/DialogSpyBot).

## Запуск

Python 3.12 или новее.

```sh
python -m pip install -r requirements.txt
cp .env.example .env
python -m open_spy_bot
```

Перед запуском заполните в `.env` токен из BotFather. Бот доступен всем пользователям: каждый открывает его через `/start`, а уведомления получает в свой Telegram-аккаунт. Для HTTPS-вебхука задайте `WEBHOOK_BASE_URL` и случайный `WEBHOOK_SECRET` длиной от 32 символов. Сервер слушает `PORT` (по умолчанию 8000), проверка состояния доступна на `/healthz`. Запускайте один экземпляр.

Включите Secretary Mode в BotFather и подключите бота в разделе **Автоматизация чатов** в Telegram. Выберите нужные личные чаты с согласия собеседников и выключите права действий от имени аккаунта. Отправьте боту `/start`, чтобы увидеть инструкцию по подключению.

`SPY_BOT_CHAT_IDS=all` использует список чатов из настроек Telegram каждого пользователя. Для отдельного списка укажите числовые ID через запятую. Пустое значение отключает уведомления. `TELEGRAM_EXCLUDED_CHAT_IDS` имеет приоритет.

База данных не нужна. Буфер очищается после перезапуска и при отключении от Telegram Business.
