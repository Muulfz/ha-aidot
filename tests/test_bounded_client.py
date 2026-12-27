"""Replay expiry responses without a network or a Home Assistant session."""

import asyncio
import importlib.util
import logging
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

import aiohttp
from aidot.const import CONF_ACCESS_TOKEN, CONF_REFRESH_TOKEN, CONF_TOKEN
from aidot.exceptions import AidotAuthFailed


SOURCE = Path(__file__).parents[1] / "custom_components" / "aidot" / "bounded_client.py"
spec = importlib.util.spec_from_file_location("bounded_client", SOURCE)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
Client = module.BoundedAidotClient


class Response:
    def __init__(self, status, data):
        self.status = status
        self.data = data

    async def json(self):
        return self.data

    def release(self):
        pass

    def raise_for_status(self):
        if self.status >= 400:
            raise aiohttp.ClientResponseError(None, (), status=self.status)


class OfflineSession:
    def __init__(self):
        self.refreshes = 0
        self.requests = []
        self.always_expired = False
        self.refresh_response = Response(200, {CONF_ACCESS_TOKEN: "renewed", CONF_REFRESH_TOKEN: "rotated"})
        self.other_failure = None

    async def get(self, url, headers):
        return await self.respond("GET", headers, None)

    async def post(self, url, headers, json):
        if url.endswith("/users/refreshToken"):
            self.refreshes += 1
            await asyncio.sleep(0)
            return self.refresh_response
        return await self.respond("POST", headers, json)

    async def respond(self, method, headers, data):
        self.requests.append((method, data, headers.get("Extra")))
        await asyncio.sleep(0)
        if self.other_failure:
            return self.other_failure
        if self.always_expired or headers[CONF_TOKEN] == "expired":
            return Response(401, {"code": 21026})
        return Response(200, {"ok": True})


class RetryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.session = OfflineSession()
        with patch.object(Client, "setup_discover"):
            self.client = Client(session=self.session)
        self.client.login_info = {CONF_ACCESS_TOKEN: "expired", CONF_REFRESH_TOKEN: "initial"}
        self.callback = Mock()
        self.client.set_token_fresh_cb(self.callback)

    async def test_valid_renewal_rotates_once_without_logging_response(self):
        with self.assertNoLogs("aidot.client", level=logging.DEBUG):
            result = await self.client.async_session_get("/test")
        self.assertEqual(result, {"ok": True})
        self.assertEqual((len(self.session.requests), self.session.refreshes), (2, 1))
        self.callback.assert_called_once_with()
        self.assertTrue(self.client.login_info[CONF_REFRESH_TOKEN] == "rotated")

    async def test_expired_again_after_successful_refresh_stops_get(self):
        self.session.always_expired = True
        with self.assertRaises(AidotAuthFailed):
            await self.client.async_session_get("/test")
        self.assertEqual((len(self.session.requests), self.session.refreshes), (2, 1))

    async def test_expired_again_after_successful_refresh_stops_post(self):
        self.session.always_expired = True
        with self.assertRaises(AidotAuthFailed):
            await self.client.async_session_post("/test", {"example": 1})
        self.assertEqual((len(self.session.requests), self.session.refreshes), (2, 1))

    async def test_post_retry_keeps_body_and_custom_header(self):
        result = await self.client.async_session_post("/test", {"example": 2}, {"Extra": "kept"})
        self.assertEqual(result, {"ok": True})
        self.assertEqual(self.session.requests, [("POST", {"example": 2}, "kept")] * 2)
        self.assertEqual(self.session.refreshes, 1)

    async def test_failed_refresh_does_not_repeat_request(self):
        self.session.refresh_response = Response(401, {"code": 21027})
        with self.assertRaises(AidotAuthFailed):
            await self.client.async_session_get("/test")
        self.assertEqual((len(self.session.requests), self.session.refreshes), (1, 1))
        self.callback.assert_not_called()

    async def test_concurrent_requests_share_only_the_refresh(self):
        results = await asyncio.gather(
            self.client.async_session_get("/first"),
            self.client.async_session_get("/second"),
        )
        self.assertEqual(results, [{"ok": True}] * 2)
        self.assertEqual((len(self.session.requests), self.session.refreshes), (4, 1))
        self.callback.assert_called_once_with()

    async def test_server_failure_is_not_replayed(self):
        self.session.other_failure = Response(500, {"code": 21026})
        with self.assertRaises(aiohttp.ClientResponseError):
            await self.client.async_session_post("/test", {})
        self.assertEqual((len(self.session.requests), self.session.refreshes), (1, 0))

    async def test_invalid_login_on_refresh_uses_reauthentication(self):
        for status in (400, 401, 403):
            for code in (21025, 21027, 21041):
                with self.subTest(status=status, code=code):
                    self.session.refresh_response = Response(status, {"code": code})
                    with self.assertRaises(AidotAuthFailed):
                        await self.client.async_session_get("/test")
        self.assertEqual((len(self.session.requests), self.session.refreshes), (9, 9))
        self.callback.assert_not_called()

    async def test_non_auth_refresh_failure_is_transient(self):
        self.session.refresh_response = Response(503, {})
        with self.assertRaises(aiohttp.ClientResponseError):
            await self.client.async_session_get("/test")
        self.assertEqual((len(self.session.requests), self.session.refreshes), (1, 1))
        self.callback.assert_not_called()

    async def test_bad_refresh_payload_requires_auth(self):
        self.session.refresh_response = Response(200, {})
        with self.assertRaises(AidotAuthFailed):
            await self.client.async_session_get("/test")
        self.callback.assert_not_called()
