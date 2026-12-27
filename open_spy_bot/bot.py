import asyncio
import logging
from collections import deque
from functools import partial
from hashlib import blake2s
from html import escape
from pathlib import Path
from secrets import token_bytes
from time import time

from .message_content import photo_size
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
    def __init__(self, username, telegram, chat_ids, excluded_chat_ids, *, business_trace_until=0):
        self.username = username
        self.telegram = telegram
        self.chat_ids = chat_ids
        self.excluded_chat_ids = excluded_chat_ids
        self.notifications_enabled = chat_ids is None or bool(chat_ids - excluded_chat_ids)
        self.spies = {}
        self.connection_lock = asyncio.Lock()
        self.welcome_photo = None
        self.demo_videos = ()
        self.command_lock = asyncio.Lock()
        self.completed_commands = deque(maxlen=512)
        self.allowed_updates = (*UPDATES, *BUSINESS_UPDATES) if self.notifications_enabled else UPDATES
        self.business_trace_until = business_trace_until
        self.trace_key = token_bytes(16)
        if time() < business_trace_until:
            log.info('Business trace enabled until Unix timestamp %d', business_trace_until)

    @staticmethod
    def private_user(sender, chat):
        return (isinstance(sender, dict) and isinstance(chat, dict)
                and positive_id(sender.get('id')) and sender.get('id') == chat.get('id')
                and chat.get('type') == 'private')

    async def display_welcome(self, chat_id):
        params = dict(chat_id=chat_id, caption=WELCOME_TEXT.format(username=escape(self.username)),
                      parse_mode='HTML', reply_markup=WELCOME_BUTTONS)
        if self.welcome_photo:
            try:
                await self.telegram.call('sendPhoto', photo=self.welcome_photo, **params)
                return
            except TelegramError as exc:
                if not exc.file_unavailable:
                    raise
                self.welcome_photo = None
        files = {'photo': (WELCOME_IMAGE.name, WELCOME_IMAGE.read_bytes(), 'image/png')}
        sent = await self.telegram.call('sendPhoto', files=files, **params)
        if isinstance(sent, dict):
            self.welcome_photo = photo_size(sent.get('photo')).get('file_id')

    async def send_demo(self, chat_id):
        def album(references):
            media = [{'type': 'video', 'media': ref} for ref in references]
            media[0].update(caption=DEMO_TEXT, parse_mode='HTML')
            return media

        if self.demo_videos:
            try:
                await self.telegram.call('sendMediaGroup', chat_id=chat_id, media=album(self.demo_videos))
                return
            except TelegramError as exc:
                if not exc.file_unavailable:
                    raise
                self.demo_videos = ()
        files = {f'video{i}': (name, (ASSETS / name).read_bytes(), 'video/mp4')
                 for i, name in enumerate(DEMO_FILES, start=1)}
        sent = await self.telegram.call('sendMediaGroup', chat_id=chat_id, files=files,
                                        media=album(f'attach://{key}' for key in files))
        if isinstance(sent, list) and len(sent) == len(DEMO_FILES):
            ids = tuple(item['video'].get('file_id') for item in sent
                        if isinstance(item, dict) and isinstance(item.get('video'), dict))
            if len(ids) == len(DEMO_FILES) and all(isinstance(ref, str) and ref for ref in ids):
                self.demo_videos = ids

    async def _show_command(self, update_id, chat_id, query=None):
        # Redelivery has the same update_id. A second tap always has a new one.
        async with self.command_lock:
            if update_id in self.completed_commands:
                return
            if query is None:
                await self.display_welcome(chat_id)
            else:
                try:
                    await self.telegram.call('answerCallbackQuery', callback_query_id=query['id'])
                except TelegramError as exc:
                    if exc.code != 400:
                        raise
                await self.send_demo(chat_id)
            if positive_id(update_id):
                self.completed_commands.append(update_id)

    def _trace_business(self, kind, connection_id, outcome):
        if time() >= self.business_trace_until:
            return
        tag = '-'
        if isinstance(connection_id, str) and connection_id:
            tag = blake2s(connection_id.encode('utf-8', errors='surrogatepass'),
                          key=self.trace_key, digest_size=8).hexdigest()
        log.info('Business trace %s %s %s', tag, kind, outcome)

    async def _spy_for(self, kind, data, connection_id):
        if not self.notifications_enabled:
            return None
        if kind == 'business_connection' and isinstance(data, dict):
            user = data.get('user')
            user_id = user.get('id') if isinstance(user, dict) else None
            connection = data
        else:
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
        kind = next((kind for kind in BUSINESS_UPDATES if kind in update), None)
        if kind is not None:
            event = update[kind]
            id_field = 'id' if kind == 'business_connection' else 'business_connection_id'
            connection_id = event.get(id_field) if isinstance(event, dict) else None
            trace = partial(self._trace_business, kind, connection_id)
            trace('received')
            try:
                spy = await self._spy_for(kind, event, connection_id)
            except TelegramError as exc:
                trace(f'connection_lookup_error_{exc.code}')
                raise
            if spy is None:
                trace('connection_unresolved')
                return
            try:
                await spy.update(update, trace)
            except TelegramError as exc:
                trace(f'delivery_error_{exc.code}')
                if not 400 <= exc.code < 500 or exc.code == 429:
                    raise
                spy.discard_delivery(update.get('update_id'))
                log.warning('%s', exc)
            return

        if 'callback_query' in update:
            query = update['callback_query']
            chat = query.get('message', {}).get('chat', {})
            if query.get('data') == 'demo' and self.private_user(query.get('from', {}), chat):
                await self._show_command(update.get('update_id'), chat['id'], query)
            return

        message = update.get('message', {})
        chat = message.get('chat', {})
        if not self.private_user(message.get('from', {}), chat):
            return
        words = message.get('text', '').split(maxsplit=1)
        command = words[0].split('@', 1)[0] if words else ''
        if command in ('/start', '/старт'):
            await self._show_command(update.get('update_id'), chat['id'])
