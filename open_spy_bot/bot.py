import logging
from html import escape
from pathlib import Path

from .spy_bot import BUSINESS_UPDATES, SpyBot
from .telegram import TelegramError

log = logging.getLogger(__name__)
UPDATES = ('message', 'callback_query')
COMMANDS = ({'command': 'start', 'description': 'Открыть инструкцию по подключению'},)
ASSETS = Path(__file__).with_name('static')
WELCOME_IMAGE = ASSETS / 'welcome.png'
DEMO_FILES = (
    'demo-1-setup-placeholder.mp4',
    'demo-2-edited-message.mp4',
    'demo-3-deleted-message.mp4',
)
WELCOME_TEXT = (
    '<b>Добро пожаловать!</b>\n'
    '🕵️\u200d♂️ Этот бот создан, чтобы помогать вам в переписке.\n\n'
    '<b>Возможности бота:</b>\n'
    '• Моментально пришлёт уведомление, если ваш собеседник изменит или удалит сообщение 🔔\n\n'
    '❓ <b>Подключить бот:</b>\n'
    '1. Нажмите кнопку "<b>🔌 Подключить</b>"\n'
    '2. Выберите "<b>Автоматизация чатов</b>" и напишите в поле для ввода: <b>@{username}</b>\n\n'
    'Чтобы снова открыть это сообщение, отправьте <code>/старт</code>.'
)
DEMO_TEXT = (
    '<b>Демонстрация работы бота</b>\n\n'
    '<b>Видео 1:</b> Скачивание медиа с таймером\n'
    '<b>Видео 2:</b> Уведомление об изменении сообщения собеседником\n'
    '<b>Видео 3:</b> Уведомление об удалении сообщения собеседником\n\n'
    '<i>Бот работает даже когда вы оффлайн!</i>'
)
WELCOME_BUTTONS = {'inline_keyboard': [
    [{'text': 'Подключить', 'url': 'tg://settings/edit'}],
    [{'text': 'Демонстрация работы бота', 'callback_data': 'demo'}],
]}


class Bot:
    def __init__(self, owner_id, username, telegram, chat_ids, excluded_chat_ids):
        self.owner = owner_id
        self.username = username
        self.telegram = telegram
        self.spy = None
        if chat_ids is None or chat_ids - excluded_chat_ids:
            self.spy = SpyBot(owner_id, chat_ids, excluded_chat_ids, telegram)
        self.allowed_updates = (*UPDATES, *BUSINESS_UPDATES) if self.spy else UPDATES

    def owned(self, sender, chat):
        return sender.get('id') == self.owner and chat.get('id') == self.owner and chat.get('type') == 'private'

    async def display_welcome(self):
        await self.telegram.call(
            'sendPhoto', chat_id=self.owner, caption=WELCOME_TEXT.format(username=escape(self.username)),
            parse_mode='HTML', reply_markup=WELCOME_BUTTONS,
            files={'photo': (WELCOME_IMAGE.name, WELCOME_IMAGE.read_bytes(), 'image/png')},
        )

    async def send_demo(self):
        files = {}
        media = []
        for number, name in enumerate(DEMO_FILES, start=1):
            attachment = f'video{number}'
            files[attachment] = (name, (ASSETS / name).read_bytes(), 'video/mp4')
            media.append({'type': 'video', 'media': f'attach://{attachment}'})
        media[0].update(caption=DEMO_TEXT, parse_mode='HTML')
        await self.telegram.call('sendMediaGroup', chat_id=self.owner, files=files, media=media)

    async def update(self, update):
        if self.spy and any(kind in update for kind in BUSINESS_UPDATES):
            try:
                await self.spy.update(update)
            except TelegramError as exc:
                if not 400 <= exc.code < 500 or exc.code == 429:
                    raise
                self.spy.discard_delivery(update.get('update_id'))
                log.warning('%s', exc)
            return

        if 'callback_query' in update:
            query = update['callback_query']
            if (query.get('data') == 'demo'
                    and self.owned(query.get('from', {}), query.get('message', {}).get('chat', {}))):
                try:
                    await self.telegram.call('answerCallbackQuery', callback_query_id=query['id'])
                except TelegramError as exc:
                    if exc.code != 400:
                        raise
                await self.send_demo()
            return

        message = update.get('message', {})
        if not self.owned(message.get('from', {}), message.get('chat', {})):
            return
        words = message.get('text', '').split(maxsplit=1)
        command = words[0].split('@', 1)[0] if words else ''
        if command in ('/start', '/старт'):
            await self.display_welcome()
