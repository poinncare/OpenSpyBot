import json

import httpx


class TelegramError(RuntimeError):
    def __init__(self, method: str, code: int = 0):
        super().__init__(f'Telegram {method} failed ({code})')
        self.code = code

    @property
    def retryable(self):
        return self.code == 0 or self.code == 429 or self.code >= 500


class Telegram:
    def __init__(self, token: str, http: httpx.AsyncClient):
        self.url = f'https://api.telegram.org/bot{token}'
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
