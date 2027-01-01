"""Офлайн-тесты защиты IP: подменяем context.request (сети не нужно)."""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from posting import proxy_guard as pg  # noqa: E402

CFG = {"proxy_guard": {"check_url": "https://api.ipify.org?format=json"}}
PROXY = {"id": "acc_1", "proxy": "socks5://127.0.0.1:10808"}


class _Resp:
    def __init__(self, data=None, status=200):
        self._d, self.status, self.ok = data or {}, status, status < 400

    def json(self):
        return self._d


class _Request:
    def __init__(self, routes):
        self.routes = routes

    def get(self, url, timeout=None):
        for key, val in self.routes.items():
            if key in url:
                if isinstance(val, Exception):
                    raise val
                return val
        raise AssertionError(f"неожиданный URL {url}")


class _Ctx:
    def __init__(self, routes):
        self.request = _Request(routes)


def _ok_routes(ip="198.51.100.4", country="US"):
    return {"api.ipify.org": _Resp({"ip": ip}),
            "ip-api.com": _Resp({"countryCode": country})}


class ProxyGuardTests(unittest.TestCase):
    def setUp(self):
        # Локальный IP без прокси фиксируем, чтобы тест не ходил в сеть.
        pg._local_ip_cache.clear()
        pg._local_ip_cache[CFG["proxy_guard"]["check_url"]] = "203.0.113.7"

    def _expect_block(self, routes, profile=PROXY):
        with self.assertRaises(pg.ProxyLeakError):
            pg.check_exit_ip(_Ctx(routes), profile, CFG)

    def test_ipify_error_blocks(self):
        self._expect_block({"api.ipify.org": RuntimeError("net down")})

    def test_ipify_http_error_blocks(self):
        self._expect_block({"api.ipify.org": _Resp(status=503)})

    def test_same_ip_as_local_blocks(self):
        self._expect_block(_ok_routes(ip="203.0.113.7"))

    def test_russian_ip_blocks(self):
        self._expect_block(_ok_routes(country="RU"))

    def test_geo_failure_blocks_fail_closed(self):
        self._expect_block({"api.ipify.org": _Resp({"ip": "198.51.100.4"}),
                            "ip-api.com": RuntimeError("geo down")})

    def test_clean_ip_passes(self):
        res = pg.check_exit_ip(_Ctx(_ok_routes()), PROXY, CFG)
        self.assertTrue(res["checked"])
        self.assertEqual(res["country"], "US")

    def test_no_proxy_skips_check(self):
        ctx = _Ctx({})
        res = pg.check_exit_ip(ctx, {"id": "x", "proxy": ""}, CFG)
        self.assertFalse(res["checked"])

    def test_failed_local_ip_is_not_cached(self):
        """Сбой определения домашнего IP не должен отключать сверку навсегда."""
        pg._local_ip_cache.clear()
        url = CFG["proxy_guard"]["check_url"]
        with mock.patch("posting.proxy_guard.requests.Session") as sess:
            sess.return_value.get.side_effect = ConnectionError("no route")
            self.assertIsNone(pg._local_ip(url, 1000))
        self.assertNotIn(url, pg._local_ip_cache)


if __name__ == "__main__":
    unittest.main()
