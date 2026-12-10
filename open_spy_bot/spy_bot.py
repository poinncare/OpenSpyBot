import asyncio
from collections import OrderedDict, deque
from dataclasses import dataclass
from html import escape
from itertools import groupby
from time import monotonic

from .message_content import MessageContent, message_content, username_from
from .telegram import Media, TelegramError

_EVENT_TYPES = ('business_message', 'edited_business_message', 'deleted_business_messages')
BUSINESS_UPDATES = ('business_connection', *_EVENT_TYPES)
_RETENTION = 24 * 60 * 60
_CACHE_LIMIT = 2000
_PENDING_LIMIT = 20
_QUOTE_LIMIT = 4000  # Leave room for the heading and labels in Telegram's text limit.
_MAX_DELETION_QUOTES = 99  # Telegram allows 100 entities, including the bold heading.
_CAPTION_LIMIT = 1024
_UNAVAILABLE = 'Вложение недоступно в Telegram.'
_TRY_REPLY = 'Ответьте на исходное сообщение, чтобы попробовать сохранить вложение.'


@dataclass(frozen=True)
class CachedMessage:
    content: MessageContent
    update_id: int
    saved_at: float


@dataclass(frozen=True)
class Notification:
    text: str
    media: Media | None = None
    fallback: str = ''
    temporary: bool = False


@dataclass(frozen=True)
class Change:
    kind: str
    content: MessageContent
    previous_text: str | None = None

    def heading(self):
        name = self.content.username
        if self.kind == 'temporary':
            return f'@{name} отправил временное сообщение:' if name else 'Временное сообщение:'
        edited = self.kind == 'edited'
        if name:
            action = 'изменил' if edited else 'удалил'
            return f'@{name} {action} сообщение:'
        return 'Сообщение изменено:' if edited else 'Сообщение удалено:'

    def notifications(self):
        if self.kind == 'edited':
            yield from self.edit_notifications()
            if self.content.media:
                yield Notification('', self.content.media, _UNAVAILABLE)
            return

        heading = f'<b>{self.heading()}</b>'
        media = self.content.media
        text = self.content.text
        temporary = self.kind == 'temporary'
        if not media:
            for quote in quote_parts(self.content.description):
                yield Notification(f'{heading}\n{quote}')
            return

        unavailable = f'{_UNAVAILABLE}\n{_TRY_REPLY}' if temporary else _UNAVAILABLE
        caption_width = utf16_length(self.heading()) + 1 + utf16_length(text)
        if media.allows_caption and caption_width <= _CAPTION_LIMIT:
            caption = f'{heading}\n{escape(text)}' if text else heading
            fallback = f'{heading}\n{blockquote(self.content.description)}\n{unavailable}'
            yield Notification(caption, media, fallback, temporary)
            return
        for quote in quote_parts(self.content.description):
            yield Notification(f'{heading}\n{quote}')
        yield Notification('', media, unavailable, temporary)

    def edit_notifications(self):
        heading = f'<b>{self.heading()}</b>'
        text = self.content.description
        old = self.previous_text
        if old is not None and utf16_length(old + text) <= _QUOTE_LIMIT:
            yield Notification(f'{heading}\n<b>Old:</b>\n{blockquote(old)}\n<b>New:</b>\n{blockquote(text)}')
            return
        if old is not None:
            for quote in quote_parts(old):
                yield Notification(f'{heading}\n<b>Old:</b>\n{quote}')
        for quote in quote_parts(text):
            yield Notification(f'{heading}\n<b>New:</b>\n{quote}')


def utf16_length(text):
    return len(text.encode('utf-16-le')) // 2


def blockquote(text):
    return f'<blockquote>{escape(text)}</blockquote>'


def quote_parts(text):
    return (blockquote(part) for part in text_parts(text))


def text_parts(text):
    start = width = 0
    for index, char in enumerate(text):
        length = 2 if ord(char) > 0xFFFF else 1
        if width + length > _QUOTE_LIMIT:
            yield text[start:index]
            start, width = index, 0
        width += length
    yield text[start:]


def deletion_notifications(messages):
    for has_media, group in groupby(messages, key=lambda message: message.media is not None):
        if has_media:
            for message in group:
                yield from Change('deleted', message).notifications()
        else:
            yield from grouped_deletion_notifications(list(group))


def grouped_deletion_notifications(messages):
    if len(messages) == 1:
        yield from Change('deleted', messages[0]).notifications()
        return
    username = messages[0].username
    heading = 'Сообщения удалены:'
    if username and all(message.username == username for message in messages):
        heading = f'@{username} удалил сообщения:'
    heading = f'<b>{heading}</b>\n'
    quotes = []
    width = 0
    for message in messages:
        for part in text_parts(message.text):
            part_width = utf16_length(part)
            if quotes and (width + 2 + part_width > _QUOTE_LIMIT or len(quotes) == _MAX_DELETION_QUOTES):
                yield Notification(heading + '\n\n'.join(quotes))
                quotes = []
                width = 0
            width += part_width + (2 if quotes else 0)
            quotes.append(blockquote(part))
    yield Notification(heading + '\n\n'.join(quotes))


def positive_id(value):
    return type(value) is int and value > 0


class SpyBot:
    def __init__(self, user_id, chat_ids, excluded_chat_ids, telegram, *, connection_data=None):
        self.user_id = user_id
        self.chat_ids = chat_ids
        self.excluded_chat_ids = excluded_chat_ids
        self.telegram = telegram
        self.connection: tuple[str, bool] | None = self._user_connection(connection_data)
        self.last_change: tuple[int, float] | None = None
        self.messages: OrderedDict[tuple[int, int], CachedMessage] = OrderedDict()
        self.pending: OrderedDict[int, tuple[float, deque[Notification]]] = OrderedDict()
        self.processed: deque[int] = deque(maxlen=512)
        self.lock = asyncio.Lock()

    def _user_connection(self, data):
        if not isinstance(data, dict):
            return None
        user = data.get('user')
        connection_id = data.get('id')
        if (not isinstance(user, dict) or user.get('id') != self.user_id
                or not isinstance(connection_id, str) or not connection_id):
            return None
        # Notifications are sent in the bot's own chat and use no delegated rights.
        return connection_id, data.get('is_enabled') is True

    def _expire(self, now):
        cutoff = now - _RETENTION
        while self.messages and next(iter(self.messages.values())).saved_at <= cutoff:
            self.messages.popitem(last=False)
        while self.pending and next(iter(self.pending.values()))[0] <= cutoff:
            self.pending.popitem(last=False)

    def discard_delivery(self, update_id):
        if positive_id(update_id):
            self.pending.pop(update_id, None)

    async def update(self, update, trace):
        update_id = update.get('update_id')
        if not positive_id(update_id):
            return
        async with self.lock:
            now = monotonic()
            self._expire(now)
            # Telegram can choose a new sequence after a week without updates.
            if self.last_change and update_id <= self.last_change[0] and now - self.last_change[1] < _RETENTION:
                trace('before_connection_change')
                return
            if 'business_connection' in update:
                connection = self._user_connection(update['business_connection'])
                if connection is not None:
                    if self.connection != connection:
                        self.messages.clear()
                        self.pending.clear()
                        self.processed.clear()
                    self.connection = connection
                    self.last_change = (update_id, now)
                    trace('connection_allowed' if connection[1] else 'connection_rejected')
                return
            if update_id in self.processed:
                trace('duplicate')
                return
            if update_id not in self.pending:
                notifications = await self._record(update, update_id, now, trace)
                if notifications:
                    self.pending[update_id] = (now, deque(notifications))
                    if len(self.pending) > _PENDING_LIMIT:
                        self.pending.popitem(last=False)
            delivery = self.pending.get(update_id)
            if delivery is not None:
                _, notifications = delivery
                while notifications:
                    notification = notifications[0]
                    if notification.media is not None:
                        try:
                            await self.telegram.send_media(notification.media, self.user_id, notification.text,
                                                           temporary=notification.temporary)
                        except TelegramError as exc:
                            if not exc.file_unavailable:
                                raise
                            trace(f'attachment_unavailable_{exc.code}')
                            notifications[0] = Notification(notification.fallback)
                            continue
                    else:
                        await self.telegram.call(
                            'sendMessage', chat_id=self.user_id, text=notification.text, parse_mode='HTML',
                            link_preview_options={'is_disabled': True})
                    notifications.popleft()
                del self.pending[update_id]
                trace('delivered')
            self.processed.append(update_id)

    async def _record(self, update, update_id, now, trace):
        kind = next((kind for kind in _EVENT_TYPES if kind in update), None)
        data = update.get(kind)
        if not isinstance(data, dict):
            return []
        chat = data.get('chat')
        if not isinstance(chat, dict) or chat.get('type') != 'private':
            trace('non_private_chat')
            return []
        chat_id = chat.get('id')
        if not positive_id(chat_id) or chat_id in self.excluded_chat_ids:
            trace('chat_filtered')
            return []
        if self.chat_ids is not None and chat_id not in self.chat_ids:
            trace('chat_filtered')
            return []
        connection_id = data.get('business_connection_id')
        if not isinstance(connection_id, str) or not connection_id:
            return []

        if kind == 'deleted_business_messages':
            if self.connection != (connection_id, True):
                trace('connection_rejected')
                return []
            ids = data.get('message_ids')
            if not isinstance(ids, list):
                return []
            messages = []
            for message_id in filter(positive_id, ids):
                key = (chat_id, message_id)
                previous = self.messages.get(key)
                if previous and previous.update_id < update_id:
                    del self.messages[key]
                    messages.append(previous.content)
            if len(ids) > 1:
                trace(f'deletion_messages_{len(messages)}_of_{len(ids)}')
            if not messages:
                trace('original_missing')
                return []
            return list(deletion_notifications(messages))

        message_id = data.get('message_id')
        if not positive_id(message_id):
            return []
        key = (chat_id, message_id)
        previous = self.messages.get(key)
        if previous and previous.update_id >= update_id:
            return []
        sender = data.get('from')
        if not isinstance(sender, dict) or sender.get('is_bot') is not False:
            trace('sender_filtered')
            if self.connection == (connection_id, True):
                self.messages.pop(key, None)
            return []

        if self.connection is None:
            current = await self.telegram.call('getBusinessConnection', business_connection_id=connection_id)
            connection = self._user_connection(current)
            if connection is not None and connection[0] == connection_id:
                self.connection = connection
        if self.connection != (connection_id, True):
            trace('connection_rejected')
            return []

        sent_by_user = sender.get('id') == self.user_id
        username = username_from(sender)

        if sent_by_user:
            self.messages.pop(key, None)
            reply = data.get('reply_to_message')
            if isinstance(reply, dict) and reply.get('has_protected_content') is True:
                quoted = message_content(reply, username_from(reply.get('from')))
                if quoted.media is not None:
                    text = quoted.text or message_content(data, username).text
                    return list(Change('temporary', MessageContent(text, quoted.username, quoted.media)).notifications())
            return []

        content = message_content(data, username)
        # Widgets are always protected by Telegram, including when they do not expire.
        if data.get('has_protected_content') is True and 'widget' not in data:
            self.messages.pop(key, None)
            if not content.text and content.media is None:
                content = MessageContent(f'Telegram не передал содержимое сообщения.\n{_TRY_REPLY}', username)
            return list(Change('temporary', content).notifications())

        if not content.text and content.media is None:
            self.messages.pop(key, None)
            trace('content_not_cached')
            return []

        self.messages[key] = CachedMessage(content, update_id, now)
        self.messages.move_to_end(key)
        if len(self.messages) > _CACHE_LIMIT:
            self.messages.popitem(last=False)
        if kind == 'edited_business_message' and (previous is None or not content.matches(previous.content)):
            old = previous.content.description if previous is not None else None
            return list(Change('edited', content, previous_text=old).notifications())
        trace('cached')
        return []
