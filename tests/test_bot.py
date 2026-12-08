import json
import unittest
from hashlib import sha256

import httpx

from open_spy_bot.__main__ import create_app
from open_spy_bot.bot import RETENTION

OWNER, PEER = 101, 102
SECRET = 'local-test-only-secret-value-0000'


def connection(update_id, *, rights=None, enabled=True):
    return {'update_id': update_id, 'business_connection': {
        'id': 'connection', 'user': {'id': OWNER}, 'is_enabled': enabled, 'rights': rights or {},
    }}


def business(update_id, text='Пример <текста>', *, edited=False, protected=False, message_id=42, peer=PEER):
    kind = 'edited_business_message' if edited else 'business_message'
    return {'update_id': update_id, kind: {
        'business_connection_id': 'connection', 'message_id': message_id,
        'chat': {'id': peer, 'type': 'private'}, 'from': {'id': peer, 'is_bot': False},
        'text': text, 'has_protected_content': protected,
    }}


def deleted(update_id, *ids):
    return {'update_id': update_id, 'deleted_business_messages': {
        'business_connection_id': 'connection', 'chat': {'id': PEER, 'type': 'private'}, 'message_ids': list(ids),
    }}


class BotTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.sent = []
        self.methods = []
        self.responses = []
        self.app = create_app('mock-token', OWNER, 'https://example.test', SECRET,
                              transport=httpx.MockTransport(self.telegram))
        await self.enterAsyncContext(self.app.router.lifespan_context(self.app))
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url='https://example.test',
        ))
        self.headers = {'X-Telegram-Bot-Api-Secret-Token': sha256(SECRET.encode()).hexdigest()}

    def telegram(self, request):
        method = request.url.path.rsplit('/', 1)[-1]
        params = json.loads(request.content)
        self.methods.append(method)
        result = True
        if method == 'getMe':
            result = {'username': 'Mock_Test_Bot'}
        elif method == 'setWebhook':
            self.assertEqual(params['max_connections'], 1)
            self.assertIn('deleted_business_messages', params['allowed_updates'])
        elif method == 'sendMessage':
            code = self.responses.pop(0) if self.responses else 200
            if code != 200:
                return httpx.Response(code, json={'ok': False, 'error_code': code})
            self.sent.append(params)
        return httpx.Response(200, json={'ok': True, 'result': result})

    async def update(self, update, status=200):
        response = await self.client.post('/telegram/webhook', headers=self.headers, json=update)
        self.assertEqual(response.status_code, status)

    async def direct(self, update_id, peer, text):
        await self.update({'update_id': update_id, 'message': {
            'chat': {'type': 'private', 'id': peer}, 'from': {'id': peer}, 'text': text,
        }})

    async def consent(self, update_id, peer=PEER):
        await self.update({'update_id': update_id, 'callback_query': {
            'id': 'callback', 'data': 'consent', 'from': {'id': peer},
            'message': {'chat': {'type': 'private', 'id': peer}},
        }})

    async def test_rejects_unsigned_webhook_and_guides_owner(self):
        response = await self.client.post('/telegram/webhook', json=business(1))
        self.assertEqual(response.status_code, 403)
        await self.direct(2, OWNER, '/старт')
        self.assertIn('https://t.me/Mock_Test_Bot?start=consent', self.sent[0]['text'])
        await self.direct(3, PEER, '/start consent')
        self.assertEqual(self.sent[1]['reply_markup']['inline_keyboard'][0][0]['callback_data'], 'consent')

    async def test_ordinary_edits_and_deletions_are_delivered_once(self):
        await self.update(connection(1))
        await self.update(business(2, edited=True))
        self.assertEqual(self.sent, [])
        await self.consent(3)
        await self.update(business(4))
        self.assertEqual(self.sent, [])
        await self.update(business(5, 'Новая версия', edited=True))
        await self.update(deleted(6, 42))
        await self.update(deleted(6, 42))
        self.assertEqual(len(self.sent), 2)
        self.assertIn('&lt;текста&gt;', self.sent[0]['text'])
        self.assertIn('Стало\n<blockquote>Новая версия', self.sent[0]['text'])
        self.assertIn('Сообщение удалено', self.sent[1]['text'])
        self.assertTrue(all(message['chat_id'] == OWNER and message['protect_content'] for message in self.sent))

    async def test_ignores_protected_and_privileged_content(self):
        await self.update(connection(1))
        await self.consent(2)
        await self.update(business(3))
        await self.update(business(4, edited=True, protected=True))
        await self.update(deleted(5, 42))
        await self.update(connection(6, rights={'can_reply': True}))
        await self.update(business(7, edited=True))
        self.assertEqual(self.sent, [])
        self.assertEqual(self.methods, ['getMe', 'setWebhook', 'answerCallbackQuery'])

    async def test_disconnect_revocation_and_expiry_clear_cached_text(self):
        await self.update(connection(1))
        await self.consent(2)
        await self.update(business(3))
        await self.direct(4, PEER, '/stop')
        await self.consent(5)
        await self.update(deleted(6, 42))
        await self.update(business(7))
        await self.update(connection(8, enabled=False))
        await self.update(connection(9))
        await self.update(deleted(10, 42))
        await self.update(business(11))
        bot = self.app.state.bot
        bot.expire(next(iter(bot.messages.values())).received_at + RETENTION)
        await self.update(deleted(12, 42))
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0]['chat_id'], PEER)
        self.assertFalse(bot.messages)

    async def test_retry_resumes_after_successful_parts(self):
        await self.update(connection(1))
        await self.consent(2)
        await self.update(business(3, message_id=41, text='a'))
        await self.update(business(4, message_id=42, text='b'))
        self.responses = [200, 429]
        await self.update(deleted(5, 41, 42), status=503)
        await self.update(deleted(5, 41, 42))
        self.assertEqual(len(self.sent), 2)
        self.assertIn('<blockquote>a</blockquote>', self.sent[0]['text'])
        self.assertIn('<blockquote>b</blockquote>', self.sent[1]['text'])
