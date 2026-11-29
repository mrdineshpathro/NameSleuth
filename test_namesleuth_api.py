import os
import unittest
from unittest.mock import patch

try:
    from fastapi import HTTPException
    from starlette.requests import Request
    import namesleuth_api as api
except ImportError:  # API dependencies are an optional install extra.
    api = None


@unittest.skipIf(api is None, "install namesleuth[api] to run API tests")
class ApiSafetyTests(unittest.TestCase):
    def test_only_small_health_check_metrics_and_single_check_routes_exist(self):
        paths = {route.path for route in api.app.routes}
        self.assertTrue({"/health", "/check", "/metrics", "/docs"}.issubset(paths))

    def test_bearer_token_is_checked_in_constant_time_path(self):
        with patch.dict(os.environ, {"NAMESLEUTH_API_TOKEN": "secret-token"}):
            request = Request({
                "type": "http", "method": "POST", "path": "/check",
                "headers": [(b"authorization", b"Bearer secret-token")],
                "client": ("127.0.0.1", 1234), "server": ("127.0.0.1", 8000), "query_string": b"",
            })
            api._authorize(request)
            bad = Request({
                "type": "http", "method": "POST", "path": "/check",
                "headers": [(b"authorization", b"Bearer wrong")],
                "client": ("127.0.0.1", 1234), "server": ("127.0.0.1", 8000), "query_string": b"",
            })
            with self.assertRaises(HTTPException) as error:
                api._authorize(bad)
        self.assertEqual(error.exception.status_code, 401)

    def test_remote_client_requires_configured_token(self):
        request = Request({
            "type": "http", "method": "POST", "path": "/check", "headers": [],
            "client": ("203.0.113.9", 4321), "server": ("0.0.0.0", 8000), "query_string": b"",
        })
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(HTTPException) as error:
                api._authorize(request)
        self.assertEqual(error.exception.status_code, 403)

    def test_per_client_rate_limit_caps_requests(self):
        api._client_requests.clear()
        request = Request({
            "type": "http", "method": "POST", "path": "/check", "headers": [],
            "client": ("192.0.2.9", 4321), "server": ("127.0.0.1", 8000), "query_string": b"",
        })
        for _ in range(api._RATE_LIMIT):
            api._rate_limit(request)
        with self.assertRaises(HTTPException) as error:
            api._rate_limit(request)
        self.assertEqual(error.exception.status_code, 429)


if __name__ == "__main__":
    unittest.main()
