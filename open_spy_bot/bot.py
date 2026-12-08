import asyncio
import logging
import re
from collections import OrderedDict, deque
from dataclasses import dataclass
from html import escape
from time import monotonic

from .telegram import Telegram, TelegramError

log = logging.getLogger(__name__)
MESSAGE_EVENTS = ('business_message', 'edited_business_message', 'deleted_business_messages')
UPDATES = ('message', 'callback_query', 'business_connection', *MESSAGE_EVENTS)
RETENTION = 24 * 60 * 60
BUFFER_LIMIT = 2000
QUOTE_LIMIT = 3800
USERNAME = re.compile(r'[A-Za-z0-9_]{1,32}')
PRIVACY = (
    'При согласии бот сможет присылать владельцу подключённого аккаунта уведомления о правках '
    'и удалениях ваших обычных текстовых сообщений в личном чате с ним. '
    'В уведомлениях может быть текст сообщения. Буфер хранится в памяти до 24 часов. '
    'Уже доставленные уведомления остаются в Telegram. Отозвать согласие можно командой /stop.'
)


@dataclass(frozen=True)
class CachedText:
    text: str
    username: str
    update_id: int
    received_at: float


def positive_id(value):
    return type(value) is int and value > 0


def quote(text):
    return f'<blockquote>{escape(text)}</blockquote>'


def quotes(text):
    start = width = 0
    for index, char in enumerate(text):
        char_width = 2 if ord(char) > 0xFFFF else 1
        if width + char_width > QUOTE_LIMIT:
            yield quote(text[start:index])
            start, width = index, 0
        width += char_width
    yield quote(text[start:])


def notifications(current, previous=None, *, deleted=False):
    author = f'@{current.username} ' if current.username else ''
    if deleted:
        heading = f'{author}удалил сообщение' if author else 'Сообщение удалено'
        return [f'{heading}\n{part}' for part in quotes(current.text)]

    heading = f'{author}изменил сообщение' if author else 'Сообщение изменено'
    if previous and len((previous.text + current.text).encode('utf-16-le')) // 2 <= QUOTE_LIMIT:
        return [f'{heading}\nБыло\n{quote(previous.text)}\nСтало\n{quote(current.text)}']
    old = [f'{heading}\nБыло\n{part}' for part in quotes(previous.text)] if previous else []
    return old + [f'{heading}\nСтало\n{part}' for part in quotes(current.text)]


class Bot:
    def __init__(self, owner_id: int, username: str, telegram: Telegram):
        self.owner_id = owner_id
        self.username = username
        self.telegram = telegram
        self.consents = {}
        self.connection = None
        self.last_connection_update = None
        self.messages = OrderedDict()
        self.pending = OrderedDict()
        self.processed = deque(maxlen=512)
        self.lock = asyncio.Lock()

    def expire(self, now):
        while self.messages and next(iter(self.messages.values())).received_at + RETENTION <= now:
            self.messages.popitem(last=False)
        while self.pending and next(iter(self.pending.values()))[0] + RETENTION <= now:
            self.pending.popitem(last=False)

    async def expire_periodically(self):
        while True:
            await asyncio.sleep(30)
            async with self.lock:
                self.expire(monotonic())

    async def update(self, update):
        update_id = update.get('update_id')
        if not positive_id(update_id):
            return
        async with self.lock:
            now = monotonic()
            self.expire(now)
            if update_id in self.processed:
                return
            try:
                await self.dispatch(update, update_id, now)
            except TelegramError as exc:
                if exc.retryable:
                    raise
                self.pending.pop(update_id, None)
                log.warning('%s', exc)
            self.processed.append(update_id)

    async def dispatch(self, update, update_id, now):
        if 'message' in update:
            await self.on_message(update['message'])
            return
        if 'callback_query' in update:
            await self.on_callback(update['callback_query'], update_id, now)
            return
        if 'business_connection' in update:
            connection = self.owner_connection(update['business_connection'])
            last = self.last_connection_update
            if connection is not None and (not last or update_id > last[0] or now - last[1] >= RETENTION):
                if self.connection != connection or not connection[1]:
                    self.messages.clear()
                    self.pending.clear()
                self.connection = connection
                self.last_connection_update = (update_id, now)
            return

        if update_id not in self.pending:
            kind = next((kind for kind in MESSAGE_EVENTS if kind in update), None)
            chat_id, parts = await self.record(kind, update.get(kind), update_id, now)
            if not parts:
                return
            self.pending[update_id] = (now, chat_id, deque(parts))
            if len(self.pending) > 20:
                self.pending.popitem(last=False)

        _, _, parts = self.pending[update_id]
        while parts:
            await self.telegram.call(
                'sendMessage', chat_id=self.owner_id, text=parts[0], parse_mode='HTML',
                protect_content=True, link_preview_options={'is_disabled': True},
            )
            parts.popleft()
        del self.pending[update_id]

    async def on_message(self, message):
        chat = message.get('chat', {})
        peer = chat.get('id')
        if chat.get('type') != 'private' or not positive_id(peer) or message.get('from', {}).get('id') != peer:
            return
        words = message.get('text', '').split(maxsplit=1)
        command = words[0].split('@', 1)[0] if words else ''
        if peer != self.owner_id and command == '/stop':
            self.consents.pop(peer, None)
            self.messages = OrderedDict((key, text) for key, text in self.messages.items() if key[0] != peer)
            self.pending = OrderedDict((key, delivery) for key, delivery in self.pending.items() if delivery[1] != peer)
            await self.telegram.call('sendMessage', chat_id=peer, text='Согласие отозвано. Буфер вашего чата удалён.')
        elif command in ('/start', '/старт', '/help', '/privacy'):
            if peer == self.owner_id and command != '/privacy':
                await self.telegram.call(
                    'sendMessage', chat_id=peer, text=(
                        'Open Spy Bot сообщает о правках и удалениях обычного текста.\n\n'
                        'В настройках Telegram откройте «Автоматизация чатов», подключите этого бота '
                        'и выберите нужные личные чаты. Оставьте все права действий выключенными.\n\n'
                        'Дайте собеседнику ссылку для подтверждения согласия. После перезапуска '
                        'сервиса согласие нужно подтвердить заново.\n\n'
                        f'https://t.me/{self.username}?start=consent'
                    ), link_preview_options={'is_disabled': True},
                )
            else:
                params = {'chat_id': peer, 'text': PRIVACY}
                if peer != self.owner_id and words[1:] == ['consent'] and command == '/start':
                    params['reply_markup'] = {'inline_keyboard': [[
                        {'text': 'Даю согласие', 'callback_data': 'consent'},
                    ]]}
                await self.telegram.call('sendMessage', **params)

    async def on_callback(self, query, update_id, now):
        chat = query.get('message', {}).get('chat', {})
        peer = chat.get('id')
        if (query.get('data') != 'consent' or chat.get('type') != 'private' or not positive_id(peer)
                or peer == self.owner_id or query.get('from', {}).get('id') != peer):
            return
        if peer not in self.consents and len(self.consents) >= BUFFER_LIMIT:
            text = 'Лимит подключений достигнут.'
        else:
            self.consents.setdefault(peer, (update_id, now))
            text = 'Согласие принято. Отозвать можно через /stop.'
        await self.telegram.call('answerCallbackQuery', callback_query_id=query['id'], text=text)

    def owner_connection(self, data):
        connection_id = data.get('id')
        if data.get('user', {}).get('id') != self.owner_id or not isinstance(connection_id, str) or not connection_id:
            return None
        rights = data.get('rights', {})
        allowed = (data.get('is_enabled') is True and isinstance(rights, dict)
                   and all(value is False for value in rights.values()))
        return connection_id, allowed

    async def record(self, kind, message, update_id, now):
        if not isinstance(message, dict):
            return None, []
        chat = message.get('chat', {})
        peer = chat.get('id')
        connection_id = message.get('business_connection_id')
        if (chat.get('type') != 'private' or not positive_id(peer) or not isinstance(connection_id, str)
                or not connection_id or peer not in self.consents):
            return None, []
        consent_id, granted_at = self.consents[peer]
        if update_id <= consent_id and now - granted_at < RETENTION:
            return None, []
        last = self.last_connection_update
        if last and update_id <= last[0] and now - last[1] < RETENTION:
            return None, []

        if self.connection is None or self.connection[0] != connection_id:
            if kind == 'deleted_business_messages':
                return None, []
            data = await self.telegram.call('getBusinessConnection', business_connection_id=connection_id)
            connection = self.owner_connection(data)
            if connection is None or connection[0] != connection_id:
                return None, []
            self.messages.clear()
            self.pending.clear()
            self.connection = connection
        if not self.connection[1]:
            return None, []

        if kind == 'deleted_business_messages':
            parts = []
            for message_id in filter(positive_id, message.get('message_ids', [])):
                key = (peer, message_id)
                previous = self.messages.get(key)
                if previous and previous.update_id < update_id:
                    del self.messages[key]
                    parts.extend(notifications(previous, deleted=True))
            return peer, parts

        message_id = message.get('message_id')
        if not positive_id(message_id):
            return None, []
        key = (peer, message_id)
        previous = self.messages.get(key)
        if previous and previous.update_id >= update_id:
            return None, []
        sender = message.get('from', {})
        text = message.get('text')
        reply = message.get('reply_to_message', {})
        if (sender.get('id') != peer or sender.get('is_bot') is not False or message.get('has_protected_content')
                or reply.get('has_protected_content') or not isinstance(text, str) or not text.strip()
                or len(text) > 4096):
            self.messages.pop(key, None)
            return None, []

        username = sender.get('username')
        username = username if isinstance(username, str) and USERNAME.fullmatch(username) else ''
        current = CachedText(text, username, update_id, now)
        self.messages[key] = current
        self.messages.move_to_end(key)
        if len(self.messages) > BUFFER_LIMIT:
            self.messages.popitem(last=False)
        if kind == 'edited_business_message' and (previous is None or previous.text != text):
            return peer, notifications(current, previous)
        return None, []
