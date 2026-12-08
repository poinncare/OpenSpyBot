import asyncio
import json

import httpx


class TelegramError(RuntimeError):
    def __init__(self, method: str, code: int = 0):
        super().__init__(f'Telegram {method} failed ({code})')
        self.code = code

    @property
    def retryable(self):
        return self.code == 0 or self.code == 429 or self.code >= 500


MEDIA_METHODS = {
    'photo': ('sendPhoto', 'photo', True),
    'video': ('sendVideo', 'video', True),
    'animation': ('sendAnimation', 'animation', True),
    'audio': ('sendAudio', 'audio', True),
    'voice': ('sendVoice', 'voice', True),
    'video_note': ('sendVideoNote', 'video_note', False),
    'document': ('sendDocument', 'document', True),
    'sticker': ('sendSticker', 'sticker', False),
}


class Telegram:
    def __init__(self, token: str, http: httpx.AsyncClient):
        self.url = f'https://api.telegram.org/bot{token}'
        self.file_url = f'https://api.telegram.org/file/bot{token}'
        self.http = http

    async def call(self, method: str, *, files=None, **params):
        try:
            url = f'{self.url}/{method}'
            if files:
                fields = {key: value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
                          for key, value in params.items()}
                response = await self.http.post(url, data=fields, files=files)
            else:
                response = await self.http.post(url, json=params)
            data = response.json()
        except (httpx.HTTPError, ValueError):
            raise TelegramError(method) from None
        if not data.get('ok'):
            raise TelegramError(method, data.get('error_code', response.status_code))
        return data.get('result')

    async def download(self, file_id: str, retries: int = 1) -> bytes:
        info = None
        for attempt in range(max(retries, 1)):
            try:
                info = await self.call('getFile', file_id=file_id)
                break
            except TelegramError:
                if attempt + 1 >= max(retries, 1):
                    raise
                await asyncio.sleep(0.4)
        path = info.get('file_path') if isinstance(info, dict) else None
        if not isinstance(path, str) or not path:
            raise TelegramError('getFile')
        try:
            response = await self.http.get(f'{self.file_url}/{path}')
            response.raise_for_status()
        except httpx.HTTPError:
            raise TelegramError('download') from None
        return response.content

    async def send_media(self, kind: str, chat_id, file_id: str, caption: str = '', retries: int = 1):
        method, field, captioned = MEDIA_METHODS.get(kind, (None, None, False))
        if method is None:
            return
        params = {'chat_id': chat_id}
        if captioned and caption:
            params.update(caption=caption, parse_mode='HTML')
        try:
            content = await self.download(file_id, retries)
        except TelegramError:
            # Large files cannot be downloaded by bots, but a file_id can still be reused.
            params[field] = file_id
            await self.call(method, **params)
            return
        await self.call(method, files={field: ('file', content)}, **params)
