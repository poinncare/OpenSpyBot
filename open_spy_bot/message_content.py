import re
from dataclasses import dataclass

from .telegram import Media

_USERNAME = re.compile(r'[a-zA-Z0-9_]{1,32}')
_MEDIA_LABELS = {
    'live_photo': 'Живое фото', 'photo': 'Фото', 'video': 'Видео', 'animation': 'GIF',
    'audio': 'Аудио', 'voice': 'Голосовое сообщение', 'video_note': 'Кружок',
    'document': 'Документ', 'sticker': 'Стикер',
}


@dataclass(frozen=True)
class MessageContent:
    text: str
    username: str
    media: Media | None = None

    @property
    def description(self):
        if self.text:
            return self.text
        if self.media:
            return details(_MEDIA_LABELS[self.media.kind], self.media.file_name)
        return 'Без текста'

    def matches(self, other):
        return (self.text == other.text
                and (self.media and self.media.identity) == (other.media and other.media.identity))


def username_from(user):
    name = user.get('username') if isinstance(user, dict) else None
    return name if isinstance(name, str) and _USERNAME.fullmatch(name) else ''


def string(value):
    return value if isinstance(value, str) else ''


def photo_size(sizes):
    if isinstance(sizes, list):
        return next((item for item in reversed(sizes)
                     if isinstance(item, dict) and string(item.get('file_id'))), {})
    return {}


def message_media(data):
    for kind in _MEDIA_LABELS:
        item = photo_size(data.get(kind)) if kind == 'photo' else data.get(kind)
        if not isinstance(item, dict) or not string(item.get('file_id')):
            continue
        still = ''
        if kind == 'live_photo':
            photo = photo_size(item.get('photo')) or photo_size(data.get('photo'))
            if not photo:
                continue
            still = photo['file_id']
        return Media(kind, item['file_id'], string(item.get('file_unique_id')),
                     string(item.get('file_name')), still, data.get('has_media_spoiler') is True)
    return None


def details(label, *parts):
    text = '\n'.join(part for part in parts if part)
    return f'{label}\n{text}' if text else label


def coordinates(location):
    if isinstance(location, dict):
        latitude, longitude = location.get('latitude'), location.get('longitude')
        if type(latitude) in (float, int) and type(longitude) in (float, int):
            return f'{latitude}, {longitude}'
    return ''


def rich_text(value):
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return ''.join(map(rich_text, value))
    if isinstance(value, dict):
        return rich_text(value.get('text', value.get('alternative_text')))
    return ''


def rich_blocks(value):
    if isinstance(value, dict):
        for field, child in value.items():
            if field in ('text', 'title', 'expression'):
                yield rich_text(child)
            elif field in ('blocks', 'items', 'cells', 'rows', 'caption'):
                yield from rich_blocks(child)
    elif isinstance(value, list):
        for child in value:
            yield from rich_blocks(child)


def rows(data, key):
    items = data.get(key)
    if isinstance(items, list):
        yield from (item for item in items if isinstance(item, dict))


def non_file_summary(data):
    for kind in ('contact', 'venue', 'location', 'poll', 'checklist', 'dice', 'story',
                 'rich_message', 'widget', 'game', 'invoice', 'paid_media', 'gift', 'unique_gift'):
        item = data.get(kind)
        if not isinstance(item, dict):
            continue
        match kind:
            case 'contact':
                name = ' '.join(filter(None, (string(item.get('first_name')), string(item.get('last_name')))))
                return details('Контакт', name, string(item.get('phone_number')))
            case 'venue':
                return details('Место', string(item.get('title')), string(item.get('address')),
                               coordinates(item.get('location')))
            case 'location':
                return details('Геопозиция', coordinates(item))
            case 'poll':
                options = []
                for option in rows(item, 'options'):
                    text, votes = string(option.get('text')), option.get('voter_count')
                    options.append(f'• {text} ({votes})' if type(votes) is int else f'• {text}')
                return details('Опрос', string(item.get('question')), string(item.get('description')), *options)
            case 'checklist':
                tasks = []
                for task in rows(item, 'tasks'):
                    completed = task.get('completion_date') or task.get('completed_by_user') or task.get('completed_by_chat')
                    mark = '☑' if completed else '☐'
                    tasks.append(f'{mark} {string(task.get("text"))}')
                return details('Чек-лист', string(item.get('title')), *tasks)
            case 'dice':
                value = item.get('value')
                return details('Результат броска', f'{string(item.get("emoji"))} {value}' if type(value) is int else '')
            case 'story':
                name, story_id = username_from(item.get('chat')), item.get('id')
                link = f'https://t.me/{name}/s/{story_id}' if name and type(story_id) is int else ''
                return details('История', link)
            case 'rich_message':
                return details('Форматированное сообщение', *rich_blocks(item.get('blocks')))
            case 'widget':
                return 'Виджет'
            case 'game' | 'invoice':
                label = 'Игра' if kind == 'game' else 'Счёт'
                return details(label, string(item.get('title')), string(item.get('description')))
            case 'paid_media':
                stars = item.get('star_count')
                return details('Платное медиа', f'Стоимость: {stars} ⭐' if type(stars) is int else '')
            case 'gift' | 'unique_gift':
                gift = item.get('gift')
                name = string(gift.get('name')) if isinstance(gift, dict) else ''
                return details('Подарок', name, string(item.get('text')))
    return ''


def message_content(data, username):
    text = string(data.get('text'))
    if text.strip() and len(text) <= 4096:
        return MessageContent(text, username)
    caption = string(data.get('caption'))
    media = message_media(data)
    if media:
        return MessageContent(caption, username, media)
    summary = non_file_summary(data)
    if not summary:
        summary = next((label for kind, label in _MEDIA_LABELS.items() if data.get(kind)), '')
    return MessageContent(details(summary, caption) if summary else caption, username)
