"""bili_client.py 的离线辅助逻辑单测（不联网）。"""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import unittest
from pathlib import Path

PLUGIN_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WORKSPACE_DIR = os.path.dirname(PLUGIN_DIR)
if WORKSPACE_DIR not in sys.path:
    sys.path.insert(0, WORKSPACE_DIR)

# bili_client 现在通过 astrbot.api 取日志；没有宿主源码时整组跳过。
for _env in ("ASTRBOT_SRC", "ASTRBOT_ROOT"):
    _root = os.environ.get(_env, "")
    if _root and os.path.isdir(os.path.join(_root, "astrbot")):
        if _root not in sys.path:
            sys.path.insert(0, _root)
        break


import types  # noqa: E402

if "astrbot_plugin_bili_scroll" not in sys.modules:
    _pkg = types.ModuleType("astrbot_plugin_bili_scroll")
    _pkg.__path__ = [PLUGIN_DIR]  # type: ignore[attr-defined]
    sys.modules["astrbot_plugin_bili_scroll"] = _pkg

try:
    from astrbot_plugin_bili_scroll import bili_client  # noqa: E402
except ModuleNotFoundError as exc:
    if exc.name == "astrbot":
        raise unittest.SkipTest("未找到 AstrBot 源码；跳过 bili_client 测试") from exc
    raise
from astrbot_plugin_bili_scroll.bili_client import (  # noqa: E402
    QR_STATE_TEXT,
    BiliClient,
    _parse_set_cookie,
)
from astrbot_plugin_bili_scroll.store import Store  # noqa: E402


class TestCookieParsing(unittest.TestCase):
    def test_parse_set_cookie(self):
        jar = _parse_set_cookie(
            [
                "SESSDATA=abc%2C123; Path=/; Domain=.bilibili.com; HttpOnly",
                "bili_jct=deadbeef; Path=/",
                "DedeUserID=12345; Path=/",
                "buvid3=xyz-infoc; Path=/",
                "unrelated=1; Path=/",
            ]
        )
        self.assertEqual(jar["sessdata"], "abc%2C123")
        self.assertEqual(jar["bili_jct"], "deadbeef")
        self.assertEqual(jar["dedeuserid"], "12345")
        self.assertEqual(jar["buvid3"], "xyz-infoc")
        self.assertNotIn("unrelated", jar)

    def test_parse_set_cookie_empty(self):
        self.assertEqual(_parse_set_cookie([]), {})
        self.assertEqual(_parse_set_cookie(["no-equals-sign"]), {})

    def test_qr_state_text_covers_states(self):
        for state in ("waiting", "scanned", "expired", "done"):
            self.assertIn(state, QR_STATE_TEXT)


class TestReadRetryAndCache(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self._tmp.name) / "data")
        self.client = BiliClient(self.store)

    def tearDown(self):
        self._tmp.cleanup()

    def test_transient_dns_error_is_retried(self):
        calls = {"n": 0}

        async def factory():
            calls["n"] += 1
            if calls["n"] == 1:
                raise OSError("getaddrinfo failed")
            return "ok"

        result = asyncio.run(
            self.client._read_with_backoff(factory, attempts=2, base_delay=0.001)
        )
        self.assertEqual(result, "ok")
        self.assertEqual(calls["n"], 2)

    def test_http_400_is_not_retried(self):
        calls = {"n": 0}

        async def factory():
            calls["n"] += 1
            raise RuntimeError("bad request")

        with self.assertRaises(RuntimeError):
            asyncio.run(
                self.client._read_with_backoff(factory, attempts=3, base_delay=0.001)
            )
        self.assertEqual(calls["n"], 1)

    def test_read_cache_ttl(self):
        self.client._cache_set("k", "v")
        self.assertEqual(self.client._cache_get("k", 60), "v")
        self.assertIsNone(self.client._cache_get("k", -1))


class TestCredentialLoading(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self._tmp.name) / "data")

    def tearDown(self):
        self._tmp.cleanup()

    def test_has_credential_before_and_after_save(self):
        client = BiliClient(self.store)
        self.assertFalse(client.has_credential())
        self.store.save_credential(
            {"sessdata": "s", "bili_jct": "j", "buvid3": "b", "dedeuserid": "1"}
        )
        client.reload_credential()
        self.assertTrue(client.has_credential())
        self.assertEqual(client.credential.dedeuserid, "1")


class TestCommentResultUnwrap(unittest.TestCase):
    """Api.result 会剥掉外层 data；post_comment 必须从 data 本体取 rpid。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self._tmp.name) / "data")
        self.store.save_credential(
            {"sessdata": "s", "bili_jct": "j", "buvid3": "b", "dedeuserid": "1"}
        )
        self.client = BiliClient(self.store)
        self.client.reload_credential()
        self._original = bili_client.comment.send_comment

    def tearDown(self):
        bili_client.comment.send_comment = self._original
        self._tmp.cleanup()

    def _patch(self, result):
        async def fake_send_comment(**kwargs):
            return result

        bili_client.comment.send_comment = fake_send_comment

    def test_rpid_from_unwrapped_data(self):
        self._patch({"rpid": 998877, "rpid_str": "998877"})
        result = asyncio.run(self.client.post_comment({"aid": 1}, "hi"))
        self.assertEqual(result["rpid"], 998877)

    def test_rpid_from_legacy_nested_data(self):
        self._patch({"data": {"rpid": 42}})
        result = asyncio.run(self.client.post_comment({"aid": 1}, "hi"))
        self.assertEqual(result["rpid"], 42)


class TestSendDmGuard(unittest.TestCase):
    """B 站禁止自投（21026）：给自己发私信必须在联网前就被拦下。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self._tmp.name) / "data")
        self.store.save_credential(
            {"sessdata": "s", "bili_jct": "j", "buvid3": "b", "dedeuserid": "12345"}
        )
        self.client = BiliClient(self.store)
        self.client.reload_credential()

    def tearDown(self):
        self._tmp.cleanup()

    def test_self_dm_rejected_locally(self):
        with self.assertRaises(bili_client.BiliError) as ctx:
            asyncio.run(self.client.send_dm("hi", receiver_uid=12345))
        self.assertIn("21026", str(ctx.exception))
        self.assertIn("另一个账号", str(ctx.exception))

    def test_zero_receiver_falls_back_to_self_and_rejected(self):
        with self.assertRaises(bili_client.BiliError):
            asyncio.run(self.client.send_dm("hi", receiver_uid=0))


class _FakeStreamContent:
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks

    async def iter_chunked(self, _size: int):
        for chunk in self._chunks:
            yield chunk


class _FakeResponse:
    def __init__(
        self,
        status: int,
        *,
        headers: dict[str, str] | None = None,
        chunks: list[bytes] | None = None,
    ) -> None:
        self.status = status
        self.headers = headers or {}
        self.content = _FakeStreamContent(chunks or [])

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _FakeDownloadSession:
    def __init__(self, responses: list[_FakeResponse], exc: Exception | None = None) -> None:
        self._responses = list(responses)
        self._exc = exc
        self.calls: list[dict] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def get(self, url: str, *, headers=None, allow_redirects=None, timeout=None):
        self.calls.append(
            {
                "url": url,
                "headers": dict(headers or {}),
                "allow_redirects": allow_redirects,
            }
        )
        if self._exc is not None:
            raise self._exc
        return self._responses.pop(0)


class TestDownloadVideoRedirects(unittest.TestCase):
    """抽帧视频流下载：支持安全 HTTPS 重定向，同时守住 SSRF 与请求头边界。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self._tmp.name) / "data")
        self.client = BiliClient(self.store)
        self._orig_video = bili_client.video.Video

    def tearDown(self):
        bili_client.video.Video = self._orig_video
        self._tmp.cleanup()

    def _patch_download_url(self, url: str) -> None:
        class _FakeVideo:
            def __init__(self, bvid, credential=None):
                self.bvid = bvid

            async def get_download_url(self, cid):
                return {"dash": {"video": [{"baseUrl": url, "bandwidth": 100000}]}}

        bili_client.video.Video = _FakeVideo

    def test_follows_safe_302_and_preserves_headers(self):
        self._patch_download_url("https://upos-a.bilivideo.com/v1.m4s")
        fake_session = _FakeDownloadSession(
            [
                _FakeResponse(
                    302,
                    headers={"Location": "https://upos-b.bilivideo.com/v1.m4s?token=ok"},
                ),
                _FakeResponse(
                    307,
                    headers={"Location": "/edge/v1.m4s"},
                ),
                _FakeResponse(206, chunks=[b"a" * (70 * 1024)]),
            ]
        )
        captured_jar = {}

        def _fake_session(*, cookie_jar=None):
            captured_jar["jar"] = cookie_jar
            return fake_session

        self.client._session = _fake_session
        path = asyncio.run(
            self.client.download_video({"bvid": "BV1ZbUPzUE1K", "cid": 123}, max_mb=5)
        )
        try:
            self.assertTrue(path.is_file())
            self.assertEqual(path.stat().st_size, 70 * 1024)
            self.assertEqual(len(fake_session.calls), 3)
            self.assertEqual(
                [call["url"] for call in fake_session.calls],
                [
                    "https://upos-a.bilivideo.com/v1.m4s",
                    "https://upos-b.bilivideo.com/v1.m4s?token=ok",
                    "https://upos-b.bilivideo.com/edge/v1.m4s",
                ],
            )
            for call in fake_session.calls:
                self.assertIs(call["allow_redirects"], False)
                self.assertEqual(
                    call["headers"]["Referer"],
                    "https://www.bilibili.com/video/BV1ZbUPzUE1K",
                )
                self.assertEqual(call["headers"]["User-Agent"], bili_client.UA)
                self.assertTrue(call["headers"]["Range"].startswith("bytes=0-"))
                self.assertNotIn("Cookie", call["headers"])
                self.assertNotIn("Authorization", call["headers"])
            self.assertIsInstance(captured_jar["jar"], bili_client.aiohttp.DummyCookieJar)
        finally:
            path.unlink(missing_ok=True)

    def test_rejects_unsafe_redirect_targets(self):
        self._patch_download_url("https://upos-a.bilivideo.com/v1.m4s")
        for bad_location in (
            "http://upos-b.bilivideo.com/v1.m4s",
            "https://127.0.0.1/secret",
            "https://10.0.0.1/internal",
            "https://localhost/v1.m4s",
            "https://user:pass@upos-b.bilivideo.com/v1.m4s",
        ):
            fake_session = _FakeDownloadSession(
                [_FakeResponse(302, headers={"Location": bad_location})]
            )
            self.client._session = lambda *, cookie_jar=None, s=fake_session: s
            with self.assertRaises(bili_client.BiliError) as ctx:
                asyncio.run(
                    self.client.download_video({"bvid": "BV1ZbUPzUE1K", "cid": 123})
                )
            self.assertIn("重定向目标不安全", str(ctx.exception))
            self.assertEqual(len(fake_session.calls), 1)

    def test_rejects_missing_location_and_too_many_redirects(self):
        self._patch_download_url("https://upos-a.bilivideo.com/v1.m4s")
        missing = _FakeDownloadSession([_FakeResponse(302, headers={})])
        self.client._session = lambda *, cookie_jar=None: missing
        with self.assertRaises(bili_client.BiliError) as ctx:
            asyncio.run(self.client.download_video({"bvid": "BV1ZbUPzUE1K", "cid": 123}))
        self.assertIn("缺少 Location", str(ctx.exception))

        loop_responses = [
            _FakeResponse(302, headers={"Location": f"https://upos-{i}.bilivideo.com/v.m4s"})
            for i in range(bili_client.MAX_VIDEO_REDIRECTS + 2)
        ]
        too_many = _FakeDownloadSession(loop_responses)
        self.client._session = lambda *, cookie_jar=None: too_many
        with self.assertRaises(bili_client.BiliError) as ctx:
            asyncio.run(self.client.download_video({"bvid": "BV1ZbUPzUE1K", "cid": 123}))
        self.assertIn("重定向次数过多", str(ctx.exception))
        self.assertEqual(len(too_many.calls), bili_client.MAX_VIDEO_REDIRECTS + 1)

    def test_empty_exception_message_includes_type_and_repr(self):
        self._patch_download_url("https://upos-a.bilivideo.com/v1.m4s")
        timeout_session = _FakeDownloadSession([], exc=asyncio.TimeoutError())
        self.client._session = lambda *, cookie_jar=None: timeout_session
        with self.assertRaises(bili_client.BiliError) as ctx:
            asyncio.run(self.client.download_video({"bvid": "BV1ZbUPzUE1K", "cid": 123}))
        self.assertIn("TimeoutError", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
