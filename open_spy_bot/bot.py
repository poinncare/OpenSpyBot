import asyncio
import logging
from html import escape
from pathlib import Path

from .spy_bot import BUSINESS_UPDATES, SpyBot, positive_id
from .telegram import TelegramError

log = logging.getLogger(__name__)
UPDATES = ('message', 'callback_query')
COMMANDS = ({'command': 'start', 'description': 'Открыть инструкцию по подключению'},)
ASSETS = Path(__file__).with_name('static')
WELCOME_IMAGE = ASSETS / 'welcome.png'
DEMO_FILES = (
    'demo-1-timed-media.mp4',
    'demo-2-edited-message.mp4',
    'demo-3-deleted-message.mp4',
)
WELCOME_TEXT = (
    'Добро пожаловать!\n'
    '🕵️\u200d♂️ <b>Этот бот создан, чтобы помогать вам в переписке.</b>\n\n'
    '<i>Возможности бота:\n'
    '• Моментально пришлёт уведомление, если ваш собеседник изменит или удалит сообщение 🔔\n'
    '• Умеет скачивать файлы с таймером, такие как: фото/видео/голосовые/кружки ⏳ </i>\n\n'
    '<blockquote>❓ Подключить бот:\n'
    '1. Нажмите кнопку "🔌 Подключить"\n'
    '2. Выберите "Автоматизация чатов" и напишите в поле для ввода: <code>@{username}</code></blockquote>'
)
DEMO_TEXT = (
    '<b>Демонстрация работы бота</b>\n\n'
    '<b>Видео 1:</b> Скачивание медиа с таймером\n'
    '<b>Видео 2:</b> Уведомление об изменении сообщения собеседником\n'
    '<b>Видео 3:</b> Уведомление об удалении сообщения собеседником\n\n'
    '<b>Бот работает даже когда вы оффлайн!</b>'
)
WELCOME_BUTTONS = {'inline_keyboard': [
    [{'text': 'Подключить', 'url': 'tg://settings/edit'}],
    [{'text': 'Демонстрация работы бота', 'callback_data': 'demo'}],
    [{'text': 'GitHub', 'url': 'https://github.com/poinncare/OpenSpyBot',
      'icon_custom_emoji_id': '5400266710034949324'}],
]}


class Bot:
    def __init__(self, username, telegram, chat_ids, excluded_chat_ids):
        self.username = username
        self.telegram = telegram
        self.chat_ids = chat_ids
        self.excluded_chat_ids = excluded_chat_ids
        self.notifications_enabled = chat_ids is None or bool(chat_ids - excluded_chat_ids)
        self.spies = {}
        self.connection_lock = asyncio.Lock()
        self.allowed_updates = (*UPDATES, *BUSINESS_UPDATES) if self.notifications_enabled else UPDATES

    @staticmethod
    def private_user(sender, chat):
        return (isinstance(sender, dict) and isinstance(chat, dict)
                and positive_id(sender.get('id')) and sender.get('id') == chat.get('id')
                and chat.get('type') == 'private')

    async def display_welcome(self, chat_id):
        await self.telegram.call(
            'sendPhoto', chat_id=chat_id, caption=WELCOME_TEXT.format(username=escape(self.username)),
            parse_mode='HTML', reply_markup=WELCOME_BUTTONS,
            files={'photo': (WELCOME_IMAGE.name, WELCOME_IMAGE.read_bytes(), 'image/png')},
        )

    async def send_demo(self, chat_id):
        files = {}
        media = []
        for number, name in enumerate(DEMO_FILES, start=1):
            attachment = f'video{number}'
            files[attachment] = (name, (ASSETS / name).read_bytes(), 'video/mp4')
            media.append({'type': 'video', 'media': f'attach://{attachment}'})
        media[0].update(caption=DEMO_TEXT, parse_mode='HTML')
        await self.telegram.call('sendMediaGroup', chat_id=chat_id, files=files, media=media)

    async def _spy_for(self, update):
        if not self.notifications_enabled:
            return None
        data = update.get('business_connection')
        if isinstance(data, dict):
            connection_id = data.get('id')
            user = data.get('user')
            user_id = user.get('id') if isinstance(user, dict) else None
            connection = data
        else:
            kind = next((kind for kind in BUSINESS_UPDATES if kind != 'business_connection' and kind in update), None)
            event = update.get(kind) if kind else None
            connection_id = event.get('business_connection_id') if isinstance(event, dict) else None
            user_id = None
            connection = None
            if not isinstance(connection_id, str) or not connection_id:
                return None
            async with self.connection_lock:
                existing = self.spies.get(connection_id)
                if existing is not None:
                    return existing
                connection = await self.telegram.call('getBusinessConnection',
                                                      business_connection_id=connection_id)
                if not isinstance(connection, dict) or connection.get('id') != connection_id:
                    return None
                user = connection.get('user')
                user_id = user.get('id') if isinstance(user, dict) else None

        if not isinstance(connection_id, str) or not connection_id or not positive_id(user_id):
            return None
        async with self.connection_lock:
            existing = self.spies.get(connection_id)
            if existing is not None:
                return existing if existing.user_id == user_id else None
            spy = SpyBot(user_id, self.chat_ids, self.excluded_chat_ids, self.telegram,
                         connection_data=connection)
            self.spies[connection_id] = spy
            return spy

    async def update(self, update):
        if any(kind in update for kind in BUSINESS_UPDATES):
            spy = await self._spy_for(update)
            if spy is None:
                return
            try:
                await spy.update(update)
            except TelegramError as exc:
                if not 400 <= exc.code < 500 or exc.code == 429:
                    raise
                spy.discard_delivery(update.get('update_id'))
                log.warning('%s', exc)
            return

        if 'callback_query' in update:
            query = update['callback_query']
            chat = query.get('message', {}).get('chat', {})
            if query.get('data') == 'demo' and self.private_user(query.get('from', {}), chat):
                try:
                    await self.telegram.call('answerCallbackQuery', callback_query_id=query['id'])
                except TelegramError as exc:
                    if exc.code != 400:
                        raise
                await self.send_demo(chat['id'])
            return

        message = update.get('message', {})
        chat = message.get('chat', {})
        if not self.private_user(message.get('from', {}), chat):
            return
        words = message.get('text', '').split(maxsplit=1)
        command = words[0].split('@', 1)[0] if words else ''
        if command in ('/start', '/старт'):
            await self.display_welcome(chat['id'])
