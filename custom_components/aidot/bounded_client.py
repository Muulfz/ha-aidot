"""Cap API retries for python-aidot 0.3.60 without changing other clients."""

import asyncio
from typing import Any

import aiohttp
from aidot.client import AidotClient
from aidot.const import (
    CONF_ACCESS_TOKEN,
    CONF_APP_ID,
    CONF_CODE,
    CONF_REFRESH_TOKEN,
    CONF_TERMINAL,
    CONF_TOKEN,
    ServerErrorCode,
)
from aidot.exceptions import AidotAuthFailed
from aidot.login_const import APP_ID


_INVALID_LOGIN = (ServerErrorCode.LOGIN_INVALID, 21027, 21041)


class BoundedAidotClient(AidotClient):
    """Retry an expired request once, even if a refresh appears to succeed."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._refresh_lock = asyncio.Lock()

    async def async_refresh_token(self) -> dict[str, Any]:
        # The upstream refresh method logs the full response, including secrets.
        refresh = self.login_info.get(CONF_REFRESH_TOKEN)
        if not refresh:
            raise AidotAuthFailed()
        response = await self.session.post(
            f"{self._base_url}/users/refreshToken",
            headers={CONF_TERMINAL: "app", CONF_APP_ID: APP_ID},
            json={CONF_REFRESH_TOKEN: refresh},
        )
        try:
            result = await response.json()
        except (aiohttp.ContentTypeError, ValueError):
            if response.status in (401, 403):
                raise AidotAuthFailed() from None
            response.raise_for_status()
            raise
        if response.status in (401, 403) or (
            isinstance(result, dict) and result.get(CONF_CODE) in _INVALID_LOGIN
        ):
            raise AidotAuthFailed()
        response.raise_for_status()
        if not isinstance(result, dict) or not result.get(CONF_ACCESS_TOKEN):
            raise AidotAuthFailed()
        self.login_info[CONF_ACCESS_TOKEN] = result[CONF_ACCESS_TOKEN]
        if result.get(CONF_REFRESH_TOKEN):
            self.login_info[CONF_REFRESH_TOKEN] = result[CONF_REFRESH_TOKEN]
        if self._token_fresh_cb:
            self._token_fresh_cb()
        return result

    async def async_session_get(self, params, headers=None):
        return await self._request(self.session.get, params, headers)

    async def async_session_post(self, params, data, headers=None):
        return await self._request(self.session.post, params, headers, json=data)

    async def _request(self, send, path, headers, **options):
        for attempt in range(2):
            token = self.login_info.get(CONF_ACCESS_TOKEN)
            if not token:
                raise AidotAuthFailed()
            request_headers = {CONF_TERMINAL: "app", CONF_APP_ID: APP_ID, **(headers or {})}
            request_headers[CONF_TOKEN] = token
            response = await send(f"{self._base_url}{path}", headers=request_headers, **options)
            if response.status < 400:
                return await response.json()
            try:
                payload = await response.json()
            except (aiohttp.ContentTypeError, ValueError):
                response.raise_for_status()
                raise
            code = payload.get(CONF_CODE) if isinstance(payload, dict) else None
            if code in _INVALID_LOGIN:
                raise AidotAuthFailed()
            if code != ServerErrorCode.TOKEN_EXPIRED or response.status not in (401, 403):
                response.raise_for_status()
                raise AidotAuthFailed()
            if attempt:
                raise AidotAuthFailed()
            async with self._refresh_lock:
                # A concurrent request may have finished the same refresh.
                if token == self.login_info.get(CONF_ACCESS_TOKEN):
                    await self.async_refresh_token()
