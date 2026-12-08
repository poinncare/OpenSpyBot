import logging
from pathlib import Path

from .spy_bot import BUSINESS_UPDATES, Change, MessageText, SpyBot
from .telegram import TelegramError

log = logging.getLogger(__name__)
UPDATES = ('message', 'callback_query')
WELCOME_IMAGE = Path(__file__).with_name('static') / 'welcome.png'
WELCOME_TEXT = (
    'Добро пожаловать!\n\n'
    'Open Spy Bot присылает уведомления о правках и удалениях текстовых сообщений.\n\n'
    'Нажмите «Подключить», откройте «Автоматизацию чатов» и добавьте @{username}. '
    'Выберите нужные личные чаты и оставьте права действий выключенными.\n\n'
    'Чтобы снова открыть это сообщение, отправьте /старт.'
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
            'sendPhoto', chat_id=self.owner, caption=WELCOME_TEXT.format(username=self.username),
            reply_markup=WELCOME_BUTTONS,
            files={'photo': (WELCOME_IMAGE.name, WELCOME_IMAGE.read_bytes(), 'image/png')},
        )

    async def send_demo(self):
        edited = Change('edited', MessageText('Встречаемся в 16:00.', 'example'), 'Встречаемся в 15:00.')
        deleted = Change('deleted', MessageText('Встречу перенесли.', 'example'))
        text = '\n\n'.join(['Демонстрация работы бота', *edited.notifications(), *deleted.notifications()])
        await self.telegram.call('sendMessage', chat_id=self.owner, text=text, parse_mode='HTML')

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
        elif command == '/demo':
            await self.send_demo()
