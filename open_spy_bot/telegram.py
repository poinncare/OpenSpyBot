import asyncio
import json
from dataclasses import dataclass
from pathlib import PurePosixPath

import httpx


class TelegramError(RuntimeError):
    def __init__(self, method: str, code: int = 0):
        super().__init__(f'Telegram {method} failed ({code})')
        self.code = code

    @property
    def retryable(self):
        return self.code == 0 or self.code == 429 or self.code >= 500

    @property
    def file_unavailable(self):
        return self.code in (400, 404, 413)


MEDIA_METHODS = {
    'photo': ('sendPhoto', 'photo', True),
    'video': ('sendVideo', 'video', True),
    'animation': ('sendAnimation', 'animation', True),
    'audio': ('sendAudio', 'audio', True),
    'voice': ('sendVoice', 'voice', True),
    'video_note': ('sendVideoNote', 'video_note', False),
    'document': ('sendDocument', 'document', True),
    'sticker': ('sendSticker', 'sticker', False),
    'live_photo': ('sendLivePhoto', 'live_photo', True),
}
_SPOILER_MEDIA = {'animation', 'live_photo', 'photo', 'video'}


@dataclass(frozen=True)
class Media:
    kind: str
    file_id: str
    file_unique_id: str = ''
    file_name: str = ''
    still_id: str = ''
    spoiler: bool = False

    @property
    def identity(self):
        return self.kind, self.file_unique_id or self.file_id, self.still_id, self.spoiler

    @property
    def allows_caption(self):
        return MEDIA_METHODS[self.kind][2]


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

    async def download(self, file_id: str, retries: int) -> tuple[str, bytes]:
        for attempt in range(retries):
            try:
                info = await self.call('getFile', file_id=file_id)
                path = info.get('file_path') if isinstance(info, dict) else None
                if not isinstance(path, str) or not path:
                    raise TelegramError('getFile', 404)
                response = await self.http.get(f'{self.file_url}/{path}')
                if response.is_error:
                    raise TelegramError('download', response.status_code)
                return PurePosixPath(path).name, response.content
            except (httpx.HTTPError, TelegramError) as exc:
                if isinstance(exc, TelegramError) and exc.code == 429:
                    raise
                if attempt + 1 == retries:
                    if isinstance(exc, TelegramError):
                        raise
                    raise TelegramError('download') from None
                await asyncio.sleep(0.4)

    async def send_media(self, media: Media, chat_id, caption: str, *, temporary: bool):
        method, field, _ = MEDIA_METHODS[media.kind]
        params = {'chat_id': chat_id}
        if caption:
            params.update(caption=caption, parse_mode='HTML')
        if media.spoiler and media.kind in _SPOILER_MEDIA:
            params['has_spoiler'] = True
        references = {field: media.file_id}
        if media.still_id:
            references['photo'] = media.still_id

        if not temporary:
            try:
                await self.call(method, **params, **references)
                return
            except TelegramError as exc:
                if not exc.file_unavailable:
                    raise

        files = {}
        try:
            for attachment, file_id in references.items():
                name, content = await self.download(file_id, retries=3 if temporary else 1)
                if attachment == field and media.file_name:
                    name = media.file_name
                files[attachment] = (name, content)
        except TelegramError as download_error:
            if not temporary or download_error.code == 429:
                raise
            try:
                await self.call(method, **params, **references)
            except TelegramError as send_error:
                if send_error.file_unavailable and download_error.retryable:
                    raise download_error from None
                raise
            return
        try:
            await self.call(method, files=files, **params)
        except TelegramError as exc:
            if not temporary or not exc.file_unavailable:
                raise
            await self.call(method, **params, **references)
