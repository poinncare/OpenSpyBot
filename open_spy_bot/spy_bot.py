import asyncio
import re
from collections import OrderedDict, deque
from dataclasses import dataclass
from html import escape
from time import monotonic

_EVENT_TYPES = ('business_message', 'edited_business_message', 'deleted_business_messages')
BUSINESS_UPDATES = ('business_connection', *_EVENT_TYPES)
_USERNAME = re.compile(r'[a-zA-Z0-9_]{1,32}')
_RETENTION = 24 * 60 * 60
_CACHE_LIMIT = 2000
_PENDING_LIMIT = 20
_QUOTE_LIMIT = 4000  # Leave room for the heading and labels in Telegram's text limit.
_MAX_DELETION_QUOTES = 99  # Telegram allows 100 entities, including the bold heading.
_CAPTION_LIMIT = 1024
_MEDIA_FIELDS = ('video', 'animation', 'audio', 'voice', 'video_note', 'document', 'sticker')


@dataclass(frozen=True)
class MessageText:
    text: str
    username: str


@dataclass(frozen=True)
class CachedText:
    content: MessageText
    update_id: int
    saved_at: float


@dataclass(frozen=True)
class Media:
    kind: str
    file_id: str


@dataclass(frozen=True)
class Notification:
    text: str
    media: Media | None = None


@dataclass(frozen=True)
class Change:
    kind: str
    content: MessageText
    previous_text: str | None = None
    media: Media | None = None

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
        if self.media is not None:
            yield Notification(self.media_caption(), self.media)
            return
        edited = self.kind == 'edited'
        heading = f'<b>{self.heading()}</b>'
        text = self.content.text
        if not edited:
            for quote in quote_parts(text):
                yield Notification(f'{heading}\n{quote}')
            return

        old = self.previous_text
        if old is not None and len((old + text).encode('utf-16-le')) // 2 <= _QUOTE_LIMIT:
            yield Notification(f'{heading}\n<b>Old:</b>\n{blockquote(old)}\n<b>New:</b>\n{blockquote(text)}')
            return
        if old is not None:
            for quote in quote_parts(old):
                yield Notification(f'{heading}\n<b>Old:</b>\n{quote}')
        for quote in quote_parts(text):
            yield Notification(f'{heading}\n<b>New:</b>\n{quote}')

    def media_caption(self):
        heading = f'<b>{escape(self.heading())}</b>'
        text = self.content.text.strip()
        if not text:
            return heading
        return f'{heading}\n{escape(clip(text, _CAPTION_LIMIT - len(heading) - 1))}'


def clip(text, limit):
    width = 0
    for index, char in enumerate(text):
        width += 2 if ord(char) > 0xFFFF else 1
        if width > max(limit, 0):
            return text[:index] + ('…' if index else '')
    return text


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
            part_width = len(part.encode('utf-16-le')) // 2
            if quotes and (width + 2 + part_width > _QUOTE_LIMIT or len(quotes) == _MAX_DELETION_QUOTES):
                yield Notification(heading + '\n\n'.join(quotes))
                quotes = []
                width = 0
            width += part_width + (2 if quotes else 0)
            quotes.append(blockquote(part))
    yield Notification(heading + '\n\n'.join(quotes))


def positive_id(value):
    return type(value) is int and value > 0


def message_media(data):
    if not isinstance(data, dict):
        return None
    photo = data.get('photo')
    if isinstance(photo, list):
        sizes = [item for item in photo if isinstance(item, dict) and isinstance(item.get('file_id'), str)]
        if sizes:
            return Media('photo', sizes[-1]['file_id'])
    for field in _MEDIA_FIELDS:
        item = data.get(field)
        if isinstance(item, dict) and isinstance(item.get('file_id'), str):
            return Media(field, item['file_id'])
    return None


class SpyBot:
    def __init__(self, user_id, chat_ids, excluded_chat_ids, telegram, *, connection_data=None):
        self.user_id = user_id
        self.chat_ids = chat_ids
        self.excluded_chat_ids = excluded_chat_ids
        self.telegram = telegram
        self.connection: tuple[str, bool] | None = self._user_connection(connection_data)
        self.last_change: tuple[int, float] | None = None
        self.messages: OrderedDict[tuple[int, int], CachedText] = OrderedDict()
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
                        await self.telegram.send_media(notification.media.kind, self.user_id,
                                                       notification.media.file_id, notification.text,
                                                       retries=3)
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
                trace(f'deletion_texts_{len(messages)}_of_{len(ids)}')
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

        username = sender.get('username')
        username = username if isinstance(username, str) and _USERNAME.fullmatch(username) else ''

        reply = data.get('reply_to_message')
        protected_reply = isinstance(reply, dict) and reply.get('has_protected_content') is True
        reply_media = message_media(reply) if protected_reply else None
        sent_by_user = sender.get('id') == self.user_id

        # Timed/view-once messages are marked as protected content by Telegram and are
        # forwarded immediately, with a few download retries for their media.
        temporary = data.get('has_protected_content') is True

        # Temporary messages are forwarded immediately. The media of such a message can also
        # be saved from a reply that quotes it, in case Telegram withholds it from the update.
        if temporary and not sent_by_user:
            media = message_media(data)
            text = data.get('text') if isinstance(data.get('text'), str) else ''
            if not text.strip() and isinstance(data.get('caption'), str):
                text = data['caption']
            self.messages.pop(key, None)
            if not text.strip() and media is None:
                return []
            return list(Change('temporary', MessageText(text.strip(), username), media=media).notifications())

        if sent_by_user and reply_media is not None:
            quoted = reply.get('from')
            name = quoted.get('username') if isinstance(quoted, dict) else None
            name = name if isinstance(name, str) and _USERNAME.fullmatch(name) else ''
            text = reply.get('caption') if isinstance(reply.get('caption'), str) else ''
            if not text.strip() and isinstance(data.get('text'), str):
                text = data['text']
            self.messages.pop(key, None)
            return list(Change('temporary', MessageText(text.strip(), name), media=reply_media).notifications())

        if temporary or protected_reply:
            self.messages.pop(key, None)
            return []

        text = data.get('text')
        if (sent_by_user
                or not isinstance(text, str) or not text.strip() or len(text) > 4096):
            self.messages.pop(key, None)
            trace('text_not_cached')
            return []

        content = MessageText(text, username)
        self.messages[key] = CachedText(content, update_id, now)
        self.messages.move_to_end(key)
        if len(self.messages) > _CACHE_LIMIT:
            self.messages.popitem(last=False)
        if kind == 'edited_business_message' and (previous is None or previous.content.text != text):
            old = previous.content.text if previous is not None else None
            return list(Change('edited', content, previous_text=old).notifications())
        trace('cached')
        return []
