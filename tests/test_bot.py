import asyncio
import html
import json
import re
import unittest
from hashlib import sha256
from unittest.mock import patch

import httpx

from open_spy_bot.__main__ import create_app, parse_chat_ids

USER = 100001
PEER = 100002
OTHER = 100003
EXCLUDED = 100004
SECRET = 'test-webhook-secret-value-0123456789'
EVENTS = {'business_connection', 'business_message', 'edited_business_message', 'deleted_business_messages'}
MEDIA = (
    ('photo', 'sendPhoto', [{'file_id': 'small'}, {'file_id': 'photo'}]),
    ('video', 'sendVideo', {'file_id': 'video'}),
    ('animation', 'sendAnimation', {'file_id': 'animation'}),
    ('audio', 'sendAudio', {'file_id': 'audio'}),
    ('voice', 'sendVoice', {'file_id': 'voice'}),
    ('video_note', 'sendVideoNote', {'file_id': 'video_note'}),
    ('document', 'sendDocument', {'file_id': 'document', 'file_name': 'report.pdf'}),
    ('sticker', 'sendSticker', {'file_id': 'sticker', 'is_animated': True}),
    ('live_photo', 'sendLivePhoto', {'file_id': 'live_photo', 'photo': [{'file_id': 'still'}]}),
)


def connection(connection_id='test-connection', user_id=USER, *, enabled=True, rights=None):
    data = {'id': connection_id, 'user': {'id': user_id, 'first_name': 'User', 'is_bot': False},
            'user_chat_id': user_id, 'date': 1760000000, 'is_enabled': enabled}
    if rights is not None:
        data['rights'] = rights
    return data


def message(update_id, *, chat_id=PEER, message_id=501, text='Первый <текст> & слово',
            username='sender_one', edited=False, connection_id='test-connection', **fields):
    kind = 'edited_business_message' if edited else 'business_message'
    data = {'business_connection_id': connection_id, 'message_id': message_id, 'date': 1760000000,
            'chat': {'id': chat_id, 'type': 'private', 'first_name': 'Peer'},
            'from': {'id': chat_id, 'is_bot': False, 'first_name': 'Sender', 'username': username},
            **fields}
    if text is not None:
        data['text'] = text
    if edited:
        data['edit_date'] = 1760000100
    return {'update_id': update_id, kind: data}


def deleted(update_id, *message_ids, chat_id=PEER, connection_id='test-connection'):
    return {'update_id': update_id, 'deleted_business_messages': {'business_connection_id': connection_id,
            'chat': {'id': chat_id, 'type': 'private'}, 'message_ids': list(message_ids)}}


def plain(text):
    return html.unescape(re.sub(r'<[^>]*>', '', text))


class SpyBotIntegrationTest(unittest.IsolatedAsyncioTestCase):
    async def start_app(self, chat_ids='', *, polling=False, user_id=USER, **options):
        self.requests = []
        self.connections = {'test-connection': connection(user_id=user_id)}
        self.send_errors = []
        self.media_errors = {}
        self.media_results = {}
        self.file_paths = {}
        self.downloads = []
        self.poll_advanced = asyncio.Event()
        app = create_app('mock-token', '' if polling else 'https://example.test', SECRET,
                         chat_ids=parse_chat_ids(chat_ids), excluded_chat_ids={EXCLUDED},
                         transport=httpx.MockTransport(self.telegram), **options)
        await self.enterAsyncContext(app.router.lifespan_context(app))
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url='https://example.test'))

    async def telegram(self, request):
        self.assertEqual(request.url.host, 'api.telegram.org')
        if request.method == 'GET' and '/file/' in request.url.path:
            self.downloads.append(request.url.path)
            return httpx.Response(200, content=b'file-bytes')
        method = request.url.path.rsplit('/', 1)[-1]
        multipart = request.headers.get('content-type', '').startswith('multipart/form-data')
        params = request.content if multipart else json.loads(request.content)
        self.requests.append((method, params))
        if method in self.media_errors and self.media_errors[method]:
            code = self.media_errors[method].pop(0)
            if code:
                return httpx.Response(code, json={'ok': False, 'error_code': code})
        if method == 'sendMediaGroup' or method in {method for _, method, _ in MEDIA}:
            return httpx.Response(200, json={'ok': True, 'result': self.media_results.get(method, True)})

        result = True
        if method == 'getMe':
            result = {'username': 'Example_Test_Bot'}
        elif method == 'getBusinessConnection':
            result = self.connections[params['business_connection_id']]
        elif method == 'getWebhookInfo':
            result = {'url': ''}
        elif method == 'getFile':
            path = self.file_paths.get(params['file_id'], 'photos/file.jpg')
            if path is None:
                return httpx.Response(400, json={'ok': False, 'error_code': 400})
            result = {'file_path': path}
        elif method == 'getUpdates':
            if params['offset'] == 0:
                result = [message(1), deleted(2, 501)]
            else:
                self.poll_advanced.set()
                await asyncio.Future()
        elif method == 'sendMessage' and self.send_errors:
            code = self.send_errors.pop(0)
            if code:
                return httpx.Response(code, json={'ok': False, 'error_code': code})
        else:
            self.assertIn(method, ('setWebhook', 'sendMessage', 'answerCallbackQuery', 'setMyCommands'))
        return httpx.Response(200, json={'ok': True, 'result': result})

    async def webhook(self, update, *, authenticated=True, status=200):
        headers = {'x-telegram-bot-api-secret-token': sha256(SECRET.encode()).hexdigest()} if authenticated else {}
        response = await self.client.post('/telegram/webhook', json=update, headers=headers)
        self.assertEqual(response.status_code, status if authenticated else 403)
        self.assertEqual(response.content, b'')
        self.assertNotIn('content-type', response.headers)

    async def direct(self, number, command, peer=USER):
        await self.webhook({'update_id': number, 'message': {
            'text': command, 'from': {'id': peer}, 'chat': {'id': peer, 'type': 'private'}}})

    async def demo(self, number, peer=USER, **kwargs):
        await self.webhook({'update_id': number, 'callback_query': {
            'id': f'demo-{number}', 'data': 'demo', 'from': {'id': peer},
            'message': {'chat': {'id': peer, 'type': 'private'}},
        }}, **kwargs)

    def posts(self):
        return [params for method, params in self.requests if method == 'sendMessage']

    async def test_http_status_codes_and_aggregate_traffic_do_not_expose_content(self):
        clock = self.enterContext(patch('open_spy_bot.__main__.monotonic', return_value=100))
        await self.start_app('all')
        await self.webhook(message(1, text='private-sample'))
        await self.webhook(message(2, edited=True, text='private-edit'))
        await self.webhook(message(3), authenticated=False)
        await self.webhook([], status=400)
        for path, code in (('/healthz', 200), ('/not-a-route', 404), ('/telegram/webhook', 405)):
            response = await self.client.get(path)
            self.assertEqual(response.status_code, code)
            self.assertEqual(response.content, b'ok\n' if path == '/healthz' else b'')
        self.assertEqual(response.headers['allow'], 'POST')

        clock.return_value += 900
        with self.assertLogs('open_spy_bot.__main__', level='INFO') as logs:
            await self.client.get('/healthz')
        self.assertEqual(len(logs.records), 1)
        report = logs.records[0].getMessage()
        for count in ("'health': 2", "'webhook': 2", "'forbidden': 1", "'invalid': 1",
                      "'unmatched': 2", "'api_requests': 5"):
            self.assertIn(count, report)
        self.assertRegex(report, r"'api_body_bytes': [1-9][0-9]*")
        for private in ('mock-token', SECRET, 'test-connection', 'private-', 'sender_one',
                        'not-a-route', str(USER), str(PEER)):
            self.assertNotIn(private, report)

    async def test_new_text_is_silent_and_edit_alert_quotes_old_and_new_text(self):
        await self.start_app(str(PEER))
        self.assertTrue(EVENTS <= set(self.requests[1][1]['allowed_updates']))
        await self.webhook(message(1))
        self.assertEqual(self.posts(), [])
        await self.webhook(message(2, edited=True, text='Правка <b> & слово'))
        await self.webhook(deleted(3, 501, 123))
        await self.webhook(deleted(3, 501, 123))
        posts = self.posts()
        self.assertEqual([plain(p['text']) for p in posts], [
            '@sender_one изменил сообщение:\nOld:\nПервый <текст> & слово\nNew:\nПравка <b> & слово',
            '@sender_one удалил сообщение:\nПравка <b> & слово',
        ])
        self.assertEqual(posts[0]['text'].count('<blockquote>'), 2)
        self.assertTrue(posts[0]['text'].startswith('<b>@sender_one изменил сообщение:</b>'))
        self.assertIn('<b>Old:</b>', posts[0]['text'])
        self.assertIn('<b>New:</b>', posts[0]['text'])
        self.assertTrue(posts[1]['text'].startswith('<b>@sender_one удалил сообщение:</b>'))
        self.assertIn('&lt;b&gt; &amp;', posts[0]['text'])
        for post in posts:
            self.assertEqual(post['chat_id'], USER)
            self.assertFalse(post.get('protect_content', False))
            self.assertNotIn('business_connection_id', post)

    async def test_edits_with_no_text_change_are_silent_and_no_username_is_invented(self):
        await self.start_app(str(PEER))
        await self.webhook(message(1, username=None, text='Привет'))
        await self.webhook(message(2, edited=True, username=None, text='Привет'))
        await self.webhook(deleted(3, 501))
        self.assertEqual([plain(p['text']) for p in self.posts()], ['Сообщение удалено:\nПривет'])

    async def test_edit_without_cached_original_shows_only_the_received_version(self):
        await self.start_app(str(PEER))
        await self.webhook(message(1, edited=True, text='Первая полученная версия'))
        self.assertEqual(plain(self.posts()[0]['text']),
                         '@sender_one изменил сообщение:\nNew:\nПервая полученная версия')

    async def test_only_other_authors_trigger_ordinary_edit_and_deletion_alerts(self):
        for user_id in (USER, OTHER):
            with self.subTest(user_id=user_id):
                await self.start_app(str(PEER), user_id=user_id)
                user = {'id': user_id, 'is_bot': False, 'first_name': 'User', 'username': 'user_test'}
                await self.webhook(message(1, text='Исходный текст пользователя', **{'from': user}))
                await self.webhook(message(2, edited=True, text='Правка пользователя', **{'from': user}))
                self.assertEqual(self.posts(), [])

                await self.webhook(message(3, message_id=502, text='Текст собеседника'))
                await self.webhook(message(4, message_id=502, edited=True, text='Правка собеседника'))
                await self.webhook(deleted(5, 501, 502))
                self.assertEqual([(post['chat_id'], plain(post['text'])) for post in self.posts()], [
                    (user_id, '@sender_one изменил сообщение:\nOld:\nТекст собеседника\nNew:\nПравка собеседника'),
                    (user_id, '@sender_one удалил сообщение:\nПравка собеседника'),
                ])

    async def test_unauthenticated_unselected_excluded_and_foreign_messages_cannot_be_recovered(self):
        await self.start_app(f'{PEER}, {EXCLUDED}')
        await self.webhook(message(1), authenticated=False)
        await self.webhook(message(2, chat_id=EXCLUDED))
        await self.webhook(message(3, chat_id=OTHER))
        self.assertFalse(self.posts())
        self.assertEqual([method for method, _ in self.requests], ['getMe', 'setWebhook', 'setMyCommands', 'getBusinessConnection'])

    async def test_each_business_connection_notifies_only_its_own_user(self):
        await self.start_app(f'{PEER}, {EXCLUDED}')
        self.connections['other-connection'] = connection('other-connection', user_id=OTHER)
        await self.webhook(message(1))
        await self.webhook(message(2, message_id=502, connection_id='other-connection'))
        await self.webhook(deleted(3, 501))
        await self.webhook(deleted(4, 502, connection_id='other-connection'))
        self.assertEqual([(post['chat_id'], plain(post['text'])) for post in self.posts()], [
            (USER, '@sender_one удалил сообщение:\nПервый <текст> & слово'),
            (OTHER, '@sender_one удалил сообщение:\nПервый <текст> & слово'),
        ])

    async def test_connected_accounts_with_different_rights_receive_their_own_deletion_alerts(self):
        await self.start_app('all')
        other_connection = 'other-connection'
        self.connections[other_connection] = connection(other_connection, user_id=OTHER, rights={
            'can_read_messages': True, 'can_reply': True, 'can_delete_all_messages': True,
        })
        admin = {'id': USER, 'is_bot': False, 'first_name': 'Admin', 'username': 'admin_user'}
        tester = {'id': OTHER, 'is_bot': False, 'first_name': 'Tester', 'username': 'test_user'}

        await self.webhook(message(1, chat_id=USER, connection_id=other_connection,
                                   text='Первое сообщение', **{'from': admin}))
        await self.webhook(message(2, chat_id=OTHER, text='Первое сообщение', **{'from': admin}))
        await self.webhook(deleted(3, 501, chat_id=OTHER))
        await self.webhook(deleted(4, 501, chat_id=USER, connection_id=other_connection))

        await self.webhook(message(5, chat_id=OTHER, text='Ответ', **{'from': tester}))
        await self.webhook(message(6, chat_id=USER, connection_id=other_connection,
                                   text='Ответ', **{'from': tester}))
        await self.webhook(deleted(7, 501, chat_id=USER, connection_id=other_connection))
        await self.webhook(deleted(8, 501, chat_id=OTHER))

        self.assertEqual([(post['chat_id'], plain(post['text'])) for post in self.posts()], [
            (OTHER, '@admin_user удалил сообщение:\nПервое сообщение'),
            (USER, '@test_user удалил сообщение:\nОтвет'),
        ])
        for post in self.posts():
            self.assertNotIn('business_connection_id', post)

    async def test_business_trace_reports_where_a_deletion_stopped_without_private_data(self):
        await self.start_app('all', business_trace_until=4102444800)
        self.connections['other-connection'] = connection('other-connection', user_id=OTHER)
        with self.assertLogs('open_spy_bot.bot', level='INFO') as logs:
            await self.webhook(message(1, text='private-test-text'))
            await self.webhook(deleted(2, 501))
            await self.webhook(deleted(3, 501, connection_id='other-connection'))

        entries = [record.getMessage().split() for record in logs.records]
        self.assertEqual([entry[-1] for entry in entries], [
            'received', 'cached', 'received', 'delivered', 'received', 'original_missing',
        ])
        self.assertTrue(all(entry[2] == entries[0][2] for entry in entries[:4]))
        self.assertEqual(entries[4][2], entries[5][2])
        self.assertNotEqual(entries[0][2], entries[4][2])
        for entry in entries:
            self.assertEqual(len(entry), 5)
            self.assertRegex(entry[2], r'^[a-f0-9]{16}$')
        for private in ('private-test-text', 'sender_one', 'test-connection', 'other-connection'):
            self.assertFalse(any(private in entry.getMessage() for entry in logs.records))
        self.assertEqual([post['chat_id'] for post in self.posts()], [USER])

    async def test_expired_business_trace_is_silent(self):
        await self.start_app('all', business_trace_until=1)
        with self.assertNoLogs('open_spy_bot.bot', level='INFO'):
            await self.webhook(message(1))
            await self.webhook(deleted(2, 501))
        self.assertEqual([post['chat_id'] for post in self.posts()], [USER])

    async def test_revocation_purges_cached_text_and_rejects_late_events(self):
        await self.start_app(str(PEER))
        await self.webhook({'update_id': 1, 'business_connection': connection()})
        await self.webhook(message(2))
        await self.webhook({'update_id': 3, 'business_connection': connection(enabled=False)})
        await self.webhook({'update_id': 1, 'business_connection': connection()})
        await self.webhook(deleted(4, 501))
        await self.webhook(message(5, edited=True))
        await self.webhook({'update_id': 6, 'business_connection': connection('reconnected')})
        await self.webhook(deleted(7, 501, connection_id='reconnected'))
        self.assertFalse(self.posts())

    async def test_local_polling_keeps_new_messages_silent_and_reports_deletion(self):
        await self.start_app(str(PEER), polling=True)
        await asyncio.wait_for(self.poll_advanced.wait(), timeout=2)
        polls = [params for method, params in self.requests if method == 'getUpdates']
        self.assertTrue(EVENTS <= set(polls[0]['allowed_updates']))
        self.assertEqual(polls[1]['offset'], 3)
        self.assertEqual(len(self.posts()), 1)
        self.assertIn('@sender_one удалил сообщение:', self.posts()[0]['text'])

    async def test_all_mode_keeps_messages_with_the_same_id_in_separate_chats(self):
        await self.start_app('all')
        await self.webhook(message(1, text='Первый чат'))
        await self.webhook(message(2, chat_id=OTHER, text='Второй чат', username='sender_two'))
        await self.webhook(message(3, chat_id=EXCLUDED))
        await self.webhook(deleted(4, 501, chat_id=OTHER))
        await self.webhook(deleted(5, 501))
        await self.webhook(deleted(6, 501, chat_id=EXCLUDED))
        self.assertEqual([plain(p['text']) for p in self.posts()], [
            '@sender_two удалил сообщение:\nВторой чат', '@sender_one удалил сообщение:\nПервый чат',
        ])

    async def test_bulk_deletion_sends_all_saved_texts_in_one_notification(self):
        await self.start_app(str(PEER))
        await self.webhook(message(1, message_id=501, text='Первый <текст>'))
        await self.webhook(message(2, message_id=502, text='Второй & третий'))
        await self.webhook(message(3, message_id=503, text='Последний'))
        event = deleted(4, 502, 501, 503, 502)
        await self.webhook(event)
        await self.webhook(event)

        self.assertEqual([(post['chat_id'], post['text']) for post in self.posts()], [
            (USER, '<b>@sender_one удалил сообщения:</b>\n'
                   '<blockquote>Второй &amp; третий</blockquote>\n\n'
                   '<blockquote>Первый &lt;текст&gt;</blockquote>\n\n'
                   '<blockquote>Последний</blockquote>'),
        ])

    async def test_long_bulk_deletion_retry_sends_only_the_remaining_part(self):
        await self.start_app(str(PEER))
        long_text = '🌍' * 2300
        await self.webhook(message(1, message_id=501, text=long_text))
        await self.webhook(message(2, message_id=502, text='Последний <текст>'))
        event = deleted(3, 501, 502)
        self.send_errors.extend([0, 429])
        with self.assertLogs('open_spy_bot.__main__', level='WARNING'):
            await self.webhook(event, status=503)
        await asyncio.gather(self.webhook(event), self.webhook(event))

        self.assertEqual(len(self.posts()), 3)
        first, failed, retried = [p['text'] for p in self.posts()]
        self.assertEqual(failed, retried)
        self.assertTrue(all(len(plain(part).encode('utf-16-le')) // 2 <= 4096 for part in (first, retried)))
        quotes = re.findall(r'<blockquote>(.*?)</blockquote>', first + retried, re.S)
        self.assertEqual(html.unescape(''.join(quotes[:-1])), long_text)
        self.assertEqual(html.unescape(quotes[-1]), 'Последний <текст>')

    async def test_long_text_is_delivered_in_full_within_telegram_message_limit(self):
        await self.start_app(str(PEER))
        text = '🌍' * 4096
        await self.webhook(message(1, text=text))
        await self.webhook(deleted(2, 501))
        self.assertGreater(len(self.posts()), 1)
        payloads = [plain(p['text']) for p in self.posts()]
        self.assertTrue(all(len(p.encode('utf-16-le')) // 2 <= 4096 for p in payloads))
        self.assertEqual(''.join(p.split('\n', 1)[1] for p in payloads), text)

    async def test_long_edits_preserve_both_versions_within_telegram_message_limit(self):
        await self.start_app(str(PEER))
        old, new = '🌍' * 2600, '<новый>' * 500
        await self.webhook(message(1, text=old))
        await self.webhook(message(2, edited=True, text=new))
        payloads = [plain(p['text']) for p in self.posts()]
        self.assertTrue(all(len(p.encode('utf-16-le')) // 2 <= 4096 for p in payloads))
        parts = [p.split('\n', 2)[1:] for p in payloads]
        self.assertEqual(''.join(body for label, body in parts if label == 'Old:'), old)
        self.assertEqual(''.join(body for label, body in parts if label == 'New:'), new)

    async def test_old_text_cannot_be_recovered_after_cache_expiry(self):
        await self.start_app(str(PEER))
        with patch('open_spy_bot.spy_bot.monotonic', return_value=100):
            await self.webhook(message(1))
        with patch('open_spy_bot.spy_bot.monotonic', return_value=100 + 86400):
            await self.webhook(deleted(2, 501))
        self.assertFalse(self.posts())

    async def test_welcome_uses_updated_image_without_an_invitation(self):
        await self.start_app()
        self.assertTrue(EVENTS.isdisjoint(self.requests[1][1]['allowed_updates']))
        await self.direct(1, '/start', PEER)
        await self.direct(2, '/stop')
        await self.direct(3, '/старт')
        self.assertEqual([name for name, _ in self.requests],
                         ['getMe', 'setWebhook', 'setMyCommands', 'sendPhoto', 'sendPhoto'])
        payload = self.requests[-1][1]
        self.assertIn(b'filename="welcome.png"', payload)
        self.assertIn(b'@Example_Test_Bot', payload)
        self.assertIn('<i>Возможности бота:'.encode(), payload)
        self.assertNotIn('Чтобы снова открыть это сообщение'.encode(), payload)
        self.assertIn(b'name="parse_mode"\r\n\r\nHTML', payload)
        self.assertIn((
            '<blockquote>❓ Подключить бот:\n'
            '1. Нажмите кнопку "🔌 Подключить"\n'
            '2. Выберите "Автоматизация чатов" и напишите в поле для ввода: '
            '<code>@Example_Test_Bot</code></blockquote>'
        ).encode(), payload)
        self.assertNotIn(b'start=consent', payload)

    async def test_only_start_is_suggested_and_demo_button_sends_video_album(self):
        await self.start_app()
        self.assertEqual(self.requests[2], ('setMyCommands', {
            'commands': [{'command': 'start', 'description': 'Открыть инструкцию по подключению'}],
        }))
        await self.direct(1, '/demo')
        self.assertEqual(len(self.requests), 3)
        await self.webhook({'update_id': 2, 'callback_query': {
            'id': 'private-demo', 'data': 'demo', 'from': {'id': USER},
            'message': {'chat': {'id': USER, 'type': 'private'}},
        }})
        self.assertEqual(self.requests[-2][0], 'answerCallbackQuery')
        method, payload = self.requests[-1]
        self.assertEqual(method, 'sendMediaGroup')
        filenames = (
            b'demo-1-timed-media.mp4',
            b'demo-2-edited-message.mp4',
            b'demo-3-deleted-message.mp4',
        )
        offsets = [payload.index(b'filename="' + name + b'"') for name in filenames]
        self.assertEqual(offsets, sorted(offsets))
        for number in range(1, len(filenames) + 1):
            self.assertIn(f'attach://video{number}'.encode(), payload)
        self.assertIn('<b>Демонстрация работы бота</b>'.encode(), payload)
        self.assertIn('<b>Видео 1:</b> Скачивание медиа с таймером'.encode(), payload)
        self.assertIn('<b>Видео 2:</b> Уведомление об изменении сообщения собеседником'.encode(), payload)
        self.assertIn('<b>Видео 3:</b> Уведомление об удалении сообщения собеседником'.encode(), payload)
        self.assertIn('<b>Бот работает даже когда вы оффлайн!</b>'.encode(), payload)
        self.assertIn(b'"parse_mode": "HTML"', payload)

    async def test_static_files_are_reused_with_unchanged_captions_buttons_and_order(self):
        await self.start_app('all')
        self.media_results['sendPhoto'] = {'photo': [{'file_id': 'small'}, {'file_id': 'large'}]}
        ids = ['first', 'second', 'third']
        self.media_results['sendMediaGroup'] = [{'video': {'file_id': item}} for item in ids]
        await self.direct(1, '/start')
        await self.demo(2)
        with patch('pathlib.Path.read_bytes', side_effect=AssertionError('unexpected upload')):
            await self.direct(3, '/старт', OTHER)
            await self.demo(4, OTHER)

        original, reused = [p for method, p in self.requests if method == 'sendPhoto']
        self.assertEqual((reused['chat_id'], reused['photo']), (OTHER, 'large'))
        self.assertEqual(reused['parse_mode'], 'HTML')
        self.assertIn(reused['caption'].encode(), original)
        self.assertIn(json.dumps(reused['reply_markup'], ensure_ascii=False).encode(), original)
        album, cached = [p for method, p in self.requests if method == 'sendMediaGroup']
        self.assertEqual(cached['chat_id'], OTHER)
        self.assertEqual([item['media'] for item in cached['media']], ids)
        self.assertEqual([item['type'] for item in cached['media']], ['video'] * 3)
        self.assertEqual(cached['media'][0]['parse_mode'], 'HTML')
        self.assertIn(json.dumps(cached['media'][0]['caption'], ensure_ascii=False).encode(), album)
        self.assertNotIn('caption', cached['media'][1])
        self.assertNotIn('caption', cached['media'][2])

    async def test_bad_file_references_are_replaced_and_transient_errors_do_not_force_uploads(self):
        await self.start_app('all')
        self.media_results['sendPhoto'] = {'photo': [{'file_id': 'old'}]}
        self.media_results['sendMediaGroup'] = [{'video': {'file_id': str(i)}} for i in range(3)]
        await self.direct(1, '/start')
        await self.demo(2)
        self.media_results['sendPhoto'] = {'photo': [{'file_id': 'new'}]}
        self.media_errors = {'sendPhoto': [400], 'sendMediaGroup': [400, 0, 500]}
        await self.direct(3, '/start')
        await self.direct(4, '/start')
        await self.demo(5)
        with self.assertLogs('open_spy_bot.__main__', level='WARNING'):
            await self.demo(6, status=503)
        await self.demo(6)
        photos = [p for method, p in self.requests if method == 'sendPhoto']
        self.assertEqual([isinstance(p, bytes) for p in photos], [True, False, True, False])
        self.assertEqual(photos[-1]['photo'], 'new')
        albums = [p for method, p in self.requests if method == 'sendMediaGroup']
        self.assertEqual([isinstance(p, bytes) for p in albums], [True, False, True, False, False])

    async def test_redelivery_is_silent_but_real_repeated_commands_still_work(self):
        await self.start_app('all')
        await asyncio.gather(self.direct(1, '/start'), self.direct(1, '/start'))
        await self.direct(2, '/start')
        await asyncio.gather(self.demo(3), self.demo(3))
        await self.demo(4)
        methods = [method for method, _ in self.requests]
        for method in ('sendPhoto', 'sendMediaGroup', 'answerCallbackQuery'):
            self.assertEqual(methods.count(method), 2)

    async def test_partial_album_result_does_not_cache_an_incomplete_demo(self):
        await self.start_app('all')
        self.media_results['sendMediaGroup'] = [{'video': {'file_id': 'one'}}, {}, {'video': {}}]
        await self.demo(1)
        await self.demo(2)
        albums = [p for method, p in self.requests if method == 'sendMediaGroup']
        self.assertEqual(len(albums), 2)
        for album in albums:
            self.assertIsInstance(album, bytes)
            self.assertEqual(album.count(b'filename="demo-'), 3)

    async def test_temporary_messages_are_forwarded_immediately(self):
        await self.start_app(str(PEER))
        await self.webhook(message(1, has_protected_content=True))
        await self.webhook(message(2, message_id=502, text=None, caption='секрет',
                                   has_protected_content=True,
                                   photo=[{'file_id': 'secret-photo', 'file_unique_id': 'id',
                                           'width': 1, 'height': 1}]))
        await self.webhook(deleted(3, 501, 502))
        self.assertEqual([plain(p['text']) for p in self.posts()],
                         ['@sender_one отправил временное сообщение:\nПервый <текст> & слово'])
        self.assertEqual([method for method, _ in self.requests].count('sendPhoto'), 1)
        self.assertEqual(self.downloads, ['/file/botmock-token/photos/file.jpg'])

    async def test_temporary_media_is_saved_from_a_reply(self):
        await self.start_app(str(PEER))
        await self.webhook(message(1, text='сохрани', username='owner_test',
                                   **{'from': {'id': USER, 'is_bot': False, 'username': 'user_test'}},
                                   reply_to_message={'message_id': 500, 'date': 1760000000,
                                                     'has_protected_content': True, 'caption': 'из ответа',
                                                     'from': {'id': PEER, 'is_bot': False,
                                                              'username': 'sender_one'},
                                                     'photo': [{'file_id': 'reply-photo', 'file_unique_id': 'id',
                                                                'width': 1, 'height': 1}]}))
        self.assertEqual([method for method, _ in self.requests].count('sendPhoto'), 1)
        self.assertEqual(self.downloads, ['/file/botmock-token/photos/file.jpg'])
        payload = next(payload for method, payload in self.requests if method == 'sendPhoto')
        self.assertIn('из ответа'.encode(), payload)
        self.assertIn('@sender_one отправил временное сообщение'.encode(), payload)

    async def test_ordinary_media_and_user_temporary_messages_stay_silent(self):
        await self.start_app(str(PEER))
        await self.webhook(message(1, text=None, message_id=503,
                                   photo=[{'file_id': 'ordinary', 'file_unique_id': 'id',
                                           'width': 1, 'height': 1}]))
        await self.webhook(message(2, message_id=504, has_protected_content=True,
                                   **{'from': {'id': USER, 'is_bot': False, 'username': 'user_test'}}))
        self.assertFalse(self.posts())
        self.assertEqual(self.downloads, [])

    async def test_deleted_attachments_are_delivered_in_their_original_types(self):
        await self.start_app('all')
        for index, (field, _, data) in enumerate(MEDIA, 1):
            fields = {field: data}
            if field == 'animation':
                fields['document'] = {'file_id': 'animation-as-document'}
            if field == 'live_photo':
                fields['photo'] = [{'file_id': 'still'}]
            if field not in ('sticker', 'video_note'):
                fields['caption'] = 'Подпись <&>'
            await self.webhook(message(index, text=None, message_id=index, **fields))
        self.assertFalse([item for item in self.requests if item[0].startswith('send')])

        event = deleted(20, *range(1, len(MEDIA) + 1))
        await self.webhook(event)
        await self.webhook(event)
        sent = [(method, params) for method, params in self.requests if method.startswith('send')
                and method != 'sendMessage']
        self.assertEqual([method for method, _ in sent], [method for _, method, _ in MEDIA])
        for (field, _, _), (_, params) in zip(MEDIA, sent):
            self.assertEqual(params[field], field)
            self.assertEqual(params['chat_id'], USER)
            self.assertNotIn('business_connection_id', params)
            if field in ('sticker', 'video_note'):
                self.assertNotIn('caption', params)
            else:
                self.assertIn('Подпись &lt;&amp;&gt;', params['caption'])
        self.assertEqual(sent[-1][1]['photo'], 'still')
        self.assertEqual(len(self.posts()), 2)
        self.assertEqual(self.downloads, [])

    async def test_media_edits_report_caption_removal_and_file_replacement(self):
        await self.start_app('all')
        original = {'file_id': 'old', 'file_unique_id': 'original-video'}
        await self.webhook(message(1, text=None, caption='Старая подпись', video=original))
        await self.webhook(message(2, text=None, edited=True, video=original))
        await self.webhook(message(3, text=None, edited=True,
                                   video={'file_id': 'old-refreshed', 'file_unique_id': 'original-video'}))
        await self.webhook(message(4, text=None, edited=True, video={'file_id': 'new', 'file_unique_id': 'new-video'}))
        await self.webhook(deleted(5, 501))

        posts = self.posts()
        self.assertEqual(len(posts), 2)
        self.assertIn('Old:\nСтарая подпись\nNew:', plain(posts[0]['text']))
        videos = [params['video'] for method, params in self.requests if method == 'sendVideo']
        self.assertEqual(videos, ['old', 'new', 'new'])

    async def test_reply_to_temporary_media_is_still_tracked_for_edits_and_deletion(self):
        await self.start_app('all')
        reply = {'has_protected_content': True, 'message_id': 500, 'photo': [{'file_id': 'quoted'}]}
        await self.webhook(message(1, reply_to_message=reply, text='Ответ'))
        await self.webhook(message(2, reply_to_message=reply, text='Правка', edited=True))
        await self.webhook(deleted(3, 501))
        self.assertEqual([plain(post['text']) for post in self.posts()], [
            '@sender_one изменил сообщение:\nOld:\nОтвет\nNew:\nПравка',
            '@sender_one удалил сообщение:\nПравка',
        ])

    async def test_temporary_upload_keeps_file_extensions_and_labels_uncaptioned_media(self):
        await self.start_app('all')
        self.file_paths.update({
            'photo': 'photos/file.jpg', 'video': 'videos/video.mp4', 'animation': 'animations/clip.gif',
            'audio': 'music/track.mp3', 'voice': 'voice/note.oga', 'video_note': 'video_notes/note.mp4',
            'sticker': 'stickers/sticker.tgs', 'document': 'documents/file_4.pdf',
            'live_photo': 'videos/live.mp4', 'still': 'photos/frame.jpg',
        })
        for index, (field, _, data) in enumerate(MEDIA, 1):
            await self.webhook(message(index, text=None, message_id=index,
                                       has_protected_content=True, **{field: data}))
        uploads = {method: params for method, params in self.requests if isinstance(params, bytes)}
        self.assertEqual(list(uploads), [method for _, method, _ in MEDIA])
        self.assertIn(b'filename="note.oga"', uploads['sendVoice'])
        self.assertIn(b'filename="note.mp4"', uploads['sendVideoNote'])
        self.assertIn(b'filename="sticker.tgs"', uploads['sendSticker'])
        self.assertIn(b'filename="report.pdf"', uploads['sendDocument'])
        self.assertIn(b'name="live_photo"; filename="live.mp4"', uploads['sendLivePhoto'])
        self.assertIn(b'name="photo"; filename="frame.jpg"', uploads['sendLivePhoto'])
        self.assertEqual(len(self.posts()), 2)

    async def test_temporary_files_can_be_sent_by_file_id_when_download_is_unavailable(self):
        await self.start_app('all')
        self.file_paths['large'] = None
        with patch('open_spy_bot.telegram.asyncio.sleep', return_value=None):
            await self.webhook(message(1, text=None, has_protected_content=True,
                                       caption='Сохрани документ', document={'file_id': 'large'}))
        self.assertEqual(self.downloads, [])
        self.assertEqual([params for method, params in self.requests if method == 'sendDocument'], [{
            'chat_id': USER, 'document': 'large', 'parse_mode': 'HTML',
            'caption': '<b>@sender_one отправил временное сообщение:</b>\nСохрани документ',
        }])

    async def test_temporary_file_retries_if_download_has_a_transient_failure(self):
        await self.start_app('all')
        self.media_errors['getFile'] = [500, 500, 500]
        self.media_errors['sendVoice'] = [400]
        event = message(1, text=None, has_protected_content=True, voice={'file_id': 'short-lived'})
        with patch('open_spy_bot.telegram.asyncio.sleep', return_value=None):
            with self.assertLogs('open_spy_bot.__main__', level='WARNING'):
                await self.webhook(event, status=503)
        await self.webhook(event)
        sent = [payload for method, payload in self.requests if method == 'sendVoice']
        self.assertEqual(len(sent), 2)
        self.assertEqual(sent[0]['voice'], 'short-lived')
        self.assertIn(b'file-bytes', sent[1])
        self.assertFalse(self.posts())

    async def test_unavailable_file_does_not_discard_the_rest_of_a_deletion(self):
        await self.start_app('all')
        self.file_paths['gone'] = None
        self.media_errors['sendVideo'] = [400]
        await self.webhook(message(1, text=None, video={'file_id': 'gone'}, caption='Важная подпись'))
        await self.webhook(message(2, message_id=502, text='Следующее сообщение'))
        await self.webhook(deleted(3, 501, 502))
        self.assertEqual(len(self.posts()), 2)
        self.assertIn('Важная подпись', self.posts()[0]['text'])
        self.assertIn('недоступно', self.posts()[0]['text'])
        self.assertIn('Следующее сообщение', self.posts()[1]['text'])

    async def test_media_retry_does_not_duplicate_notifications_already_sent(self):
        await self.start_app('all')
        self.media_errors['sendVideo'] = [429]
        await self.webhook(message(1, message_id=501, text=None, photo=[{'file_id': 'saved'}]))
        await self.webhook(message(2, message_id=502, text=None, video={'file_id': 'retry'}))
        event = deleted(3, 501, 502)
        with self.assertLogs('open_spy_bot.__main__', level='WARNING'):
            await self.webhook(event, status=503)
        await self.webhook(event)
        self.assertEqual([method for method, _ in self.requests if method.startswith('send')],
                         ['sendPhoto', 'sendVideo', 'sendVideo'])

    async def test_max_length_caption_is_preserved_when_the_heading_does_not_fit(self):
        await self.start_app('all')
        caption = '🌍' * 512
        await self.webhook(message(1, text=None, caption=caption, photo=[{'file_id': 'saved'}]))
        await self.webhook(deleted(2, 501))
        self.assertIn(caption, self.posts()[0]['text'])
        photo = next(params for method, params in self.requests if method == 'sendPhoto')
        self.assertNotIn('caption', photo)

    async def test_missing_temporary_content_explains_how_to_retry_from_a_reply(self):
        await self.start_app('all')
        event = message(1, text=None, has_protected_content=True)
        await self.webhook(event)
        await self.webhook(event)
        self.assertEqual(len(self.posts()), 1)
        self.assertIn('Telegram не передал', self.posts()[0]['text'])
        self.assertIn('Ответьте', self.posts()[0]['text'])

    async def test_deleted_non_file_content_keeps_its_details(self):
        await self.start_app('all')
        cases = (
            ({'contact': {'first_name': 'Иван', 'last_name': 'Иванов', 'phone_number': '+70000000000'}},
             'Иван Иванов'),
            ({'location': {'latitude': 55.75, 'longitude': 37.61}}, '55.75, 37.61'),
            ({'venue': {'title': 'Встреча', 'address': 'Улица 1',
                        'location': {'latitude': 55.75, 'longitude': 37.61}}}, 'Улица 1'),
            ({'poll': {'question': 'Да или нет?', 'options': [{'text': 'Да'}, {'text': 'Нет'}]}},
             'Да или нет?'),
            ({'dice': {'emoji': '🎲', 'value': 4}}, '🎲 4'),
            ({'checklist': {'title': 'Покупки', 'tasks': [{'id': 1, 'text': 'Молоко'}]}}, 'Молоко'),
            ({'story': {'id': 42, 'chat': {'id': PEER, 'username': 'sender_one'}}}, 't.me/sender_one/s/42'),
            ({'game': {'title': 'Шахматы'}}, 'Шахматы'),
            ({'invoice': {'title': 'Счёт за заказ'}}, 'Счёт за заказ'),
            ({'paid_media': {'star_count': 15, 'paid_media': [{'type': 'preview'}]}}, '15'),
            ({'rich_message': {'blocks': [{'type': 'paragraph',
                                          'text': ['Это ', {'type': 'bold', 'text': 'абзац'}, '.']},
                                         {'type': 'paragraph', 'text': 'Вторая строка'}]}},
             'Это абзац.\nВторая строка'),
            ({'widget': {'app_name': 'Приложение'}, 'caption': 'Интерактивная карточка'},
             'Интерактивная карточка'),
        )
        for index, (fields, _) in enumerate(cases, 1):
            await self.webhook(message(index, text=None, message_id=index,
                                       has_protected_content='widget' in fields, **fields))
        self.assertFalse(self.posts())
        await self.webhook(deleted(20, *range(1, len(cases) + 1)))
        self.assertEqual(len(self.posts()), 1)
        for _, expected in cases:
            self.assertIn(expected, plain(self.posts()[0]['text']))
