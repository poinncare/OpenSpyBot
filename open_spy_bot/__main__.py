import asyncio
import hmac
import json
import logging
import os
import time
from collections import deque
from contextlib import asynccontextmanager, suppress
from hashlib import sha256
from urllib.parse import urlsplit

import httpx
import uvicorn
from dotenv import load_dotenv
from starlette.applications import Starlette
from starlette.responses import JSONResponse, PlainTextResponse
from starlette.routing import Route

from .bot import COMMANDS, Bot
from .spy_bot import positive_id
from .telegram import Telegram, TelegramError

log = logging.getLogger(__name__)


async def poll(bot):
    offset = 0
    while True:
        try:
            updates = await bot.telegram.call('getUpdates', offset=offset, timeout=25, allowed_updates=bot.allowed_updates)
            for update in updates:
                await bot.update(update)
                offset = update['update_id'] + 1
        except TelegramError as exc:
            log.warning('%s', exc)
            await asyncio.sleep(20 if exc.code == 409 else 5)
        except Exception as exc:
            log.error('Update failed (%s)', type(exc).__name__)
            await asyncio.sleep(5)


def create_app(token, public_url='', secret='', *,
               chat_ids=None, excluded_chat_ids=frozenset(), transport=None):
    if not token:
        raise ValueError('Set BOT_TOKEN')
    if public_url:
        url = urlsplit(public_url)
        if url.scheme != 'https' or not url.hostname or url.path or url.query or url.fragment or url.username:
            raise ValueError('WEBHOOK_BASE_URL must be an HTTPS origin')
        if len(secret) < 32:
            raise ValueError('Set WEBHOOK_SECRET to a random value of at least 32 characters')
    webhook_key = sha256(secret.encode()).hexdigest()

    @asynccontextmanager
    async def lifespan(app):
        async with httpx.AsyncClient(timeout=35, transport=transport, trust_env=False) as http:
            telegram = Telegram(token, http)
            identity = await telegram.call('getMe')
            bot = Bot(identity['username'], telegram, chat_ids, excluded_chat_ids)
            app.state.bot = bot
            if public_url:
                delivery = {'max_connections': 1} if bot.notifications_enabled else {}
                await telegram.call('setWebhook', url=f'{public_url}/telegram/webhook',
                                    secret_token=webhook_key, allowed_updates=bot.allowed_updates, **delivery)
            elif (await telegram.call('getWebhookInfo')).get('url'):
                raise ValueError('A Telegram webhook is active. Remove it before switching to long polling.')
            await telegram.call('setMyCommands', commands=COMMANDS)
            log.info('Bot ready: @%s (%s)', bot.username, 'webhook' if public_url else 'polling')
            polling = asyncio.create_task(poll(bot)) if not public_url else None
            try:
                yield
            finally:
                if polling:
                    polling.cancel()
                    with suppress(asyncio.CancelledError):
                        await polling

    async def health(_):
        return PlainTextResponse('ok\n')

    async def debug(request):
        if not hmac.compare_digest(request.path_params.get('key', ''), 'f4c1a7e29b6d4e0a8c3f5b7d9e1a2c4f'):
            return PlainTextResponse('Forbidden', status_code=403)

        def shape(value):
            if isinstance(value, dict):
                return {key: shape(item) for key, item in value.items()}
            if isinstance(value, list):
                return [shape(item) for item in value]
            if isinstance(value, bool) or isinstance(value, (int, float)) or value is None:
                return value
            return f'<{type(value).__name__}:{len(value)}>'

        return JSONResponse({'hits': request.app.state.hits, 'attempts': list(request.app.state.attempts),
                             'updates': [{'at': item['at'], 'update': shape(item['update'])}
                                         for item in reversed(request.app.state.recent)]})

    async def webhook(request):
        supplied = request.headers.get('x-telegram-bot-api-secret-token', '')
        authenticated = bool(public_url) and hmac.compare_digest(supplied.encode(), webhook_key.encode())
        request.app.state.hits += 1
        request.app.state.attempts.append({'at': int(time.time()), 'header': bool(supplied),
                                           'authenticated': authenticated})
        if not authenticated:
            return PlainTextResponse('Forbidden', status_code=403)
        try:
            update = await request.json()
        except (UnicodeDecodeError, json.JSONDecodeError):
            return PlainTextResponse('Bad request', status_code=400)
        if not isinstance(update, dict):
            return PlainTextResponse('Bad request', status_code=400)
        request.app.state.recent.append({'at': int(time.time()), 'update': update})
        try:
            await request.app.state.bot.update(update)
        except TelegramError as exc:
            log.warning('%s', exc)
            if exc.retryable:
                return PlainTextResponse('Retry', status_code=503)
        except Exception as exc:
            log.warning('Update will be retried (%s)', type(exc).__name__)
            return PlainTextResponse('Retry', status_code=503)
        return PlainTextResponse('ok\n')

    app = Starlette(lifespan=lifespan, routes=[
        Route('/healthz', health),
        Route('/debug/{key}', debug),
        Route('/telegram/webhook', webhook, methods=['POST']),
    ])
    app.state.recent = deque(maxlen=20)
    app.state.hits = 0
    app.state.attempts = deque(maxlen=10)
    return app


def parse_chat_ids(value):
    if value.strip().casefold() == 'all':
        return None
    error = 'SPY_BOT_CHAT_IDS must be all or a comma-separated list of positive private chat IDs'
    try:
        ids = frozenset(int(peer) for peer in value.split(',') if peer.strip())
    except ValueError:
        raise ValueError(error) from None
    if any(not 0 < peer < 2**52 for peer in ids):
        raise ValueError(error)
    return ids


def main():
    load_dotenv()
    logging.basicConfig(level=logging.INFO, format='%(levelname)s %(message)s')
    logging.getLogger('httpx').setLevel(logging.WARNING)
    public_url = os.getenv('WEBHOOK_BASE_URL', '').rstrip('/')
    excluded = frozenset(int(peer) for peer in os.getenv('TELEGRAM_EXCLUDED_CHAT_IDS', '').split(',')
                         if peer.strip())
    app = create_app(os.getenv('BOT_TOKEN', ''), public_url=public_url,
                     secret=os.getenv('WEBHOOK_SECRET', ''),
                     chat_ids=parse_chat_ids(os.getenv('SPY_BOT_CHAT_IDS', 'all')),
                     excluded_chat_ids=excluded)
    uvicorn.run(app, host='0.0.0.0' if public_url else '127.0.0.1', port=int(os.getenv('PORT', '8000')),
                access_log=False)


if __name__ == '__main__':
    main()
