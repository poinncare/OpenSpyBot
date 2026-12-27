import asyncio
import hmac
import json
import logging
import os
from collections import Counter
from contextlib import asynccontextmanager, suppress
from hashlib import sha256
from time import monotonic
from urllib.parse import urlsplit

import httpx
import uvicorn
from dotenv import load_dotenv
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse, Response
from starlette.routing import Route

from .bot import COMMANDS, Bot
from .telegram import Telegram, TelegramError

log = logging.getLogger(__name__)


class TrafficStats:
    """Only count fixed categories and payload bytes, never paths or message data."""

    def __init__(self):
        self.totals = Counter()
        self.since = monotonic()

    async def telegram_request(self, request):
        self.totals['api_requests'] += 1
        self.totals['api_body_bytes'] += int(request.headers.get('content-length', 0))

    def count(self, category):
        self.totals[category] += 1
        if monotonic() - self.since >= 900:
            self.report()

    def reply(self, category, status=200, *, headers=None):
        self.count(category)
        return Response(status_code=status, headers=headers)

    def report(self):
        if self.totals:
            log.info('Traffic over %ds: %s', monotonic() - self.since, dict(self.totals))
            self.totals.clear()
            self.since = monotonic()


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
               chat_ids=None, excluded_chat_ids=frozenset(), transport=None, business_trace_until=0):
    if not token:
        raise ValueError('Set BOT_TOKEN')
    if public_url:
        url = urlsplit(public_url)
        if url.scheme != 'https' or not url.hostname or url.path or url.query or url.fragment or url.username:
            raise ValueError('WEBHOOK_BASE_URL must be an HTTPS origin')
        if len(secret) < 32:
            raise ValueError('Set WEBHOOK_SECRET to a random value of at least 32 characters')
    webhook_key = sha256(secret.encode()).hexdigest()
    traffic = TrafficStats()

    @asynccontextmanager
    async def lifespan(app):
        hooks = {'request': [traffic.telegram_request]} if public_url else {}
        async with httpx.AsyncClient(timeout=35, transport=transport, trust_env=False, event_hooks=hooks) as http:
            telegram = Telegram(token, http)
            identity = await telegram.call('getMe')
            bot = Bot(identity['username'], telegram, chat_ids, excluded_chat_ids,
                      business_trace_until=business_trace_until)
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
                traffic.report()
                if polling:
                    polling.cancel()
                    with suppress(asyncio.CancelledError):
                        await polling

    async def health(_):
        traffic.count('health')
        return PlainTextResponse('ok\n')

    async def unknown(_, exc):
        return traffic.reply('unmatched', exc.status_code, headers=exc.headers)

    async def webhook(request):
        supplied = request.headers.get('x-telegram-bot-api-secret-token', '')
        if not public_url or not hmac.compare_digest(supplied.encode(), webhook_key.encode()):
            return traffic.reply('forbidden', 403)
        try:
            update = await request.json()
        except (UnicodeDecodeError, json.JSONDecodeError):
            return traffic.reply('invalid', 400)
        if not isinstance(update, dict):
            return traffic.reply('invalid', 400)
        try:
            await request.app.state.bot.update(update)
        except TelegramError as exc:
            log.warning('%s', exc)
            if exc.retryable:
                return traffic.reply('retry', 503)
        except Exception as exc:
            log.warning('Update will be retried (%s)', type(exc).__name__)
            return traffic.reply('retry', 503)
        return traffic.reply('webhook')

    return Starlette(lifespan=lifespan, exception_handlers={404: unknown, 405: unknown}, routes=[
        Route('/healthz', health),
        Route('/telegram/webhook', webhook, methods=['POST']),
    ])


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
    try:
        trace_until = int(os.getenv('SPY_BOT_TRACE_UNTIL', '0'))
    except ValueError:
        log.warning('SPY_BOT_TRACE_UNTIL must be a Unix timestamp')
        trace_until = 0
    app = create_app(os.getenv('BOT_TOKEN', ''), public_url=public_url,
                     secret=os.getenv('WEBHOOK_SECRET', ''),
                     chat_ids=parse_chat_ids(os.getenv('SPY_BOT_CHAT_IDS', 'all')),
                     excluded_chat_ids=excluded, business_trace_until=trace_until)
    uvicorn.run(app, host='0.0.0.0' if public_url else '127.0.0.1', port=int(os.getenv('PORT', '8000')),
                access_log=False, server_header=False)


if __name__ == '__main__':
    main()
