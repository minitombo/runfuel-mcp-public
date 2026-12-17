import asyncio
import os
import unittest
from unittest import mock

from api import index, oauth_auth, request_identity


class BearerScopeBindingTests(unittest.TestCase):
    def _invoke(self, scopes):
        seen = {}

        async def app(scope, receive, send):
            seen["principal"] = request_identity.get_principal()
            seen["scopes"] = request_identity.get_scopes()

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            return None

        asgi_scope = {
            "type": "http", "method": "POST", "path": "/mcp",
            "query_string": b"", "headers": [(b"authorization", b"Bearer test-access-token")],
            "server": ("test", 443), "client": ("127.0.0.1", 1234), "scheme": "https",
        }
        async def run():
            middleware = index.BearerAuth(app)
            await middleware(asgi_scope, receive, send)
        with (
            mock.patch.dict(os.environ, {
                "UPSTASH_REDIS_REST_URL": "https://redis.test",
                "UPSTASH_REDIS_REST_TOKEN": "test",
            }),
            mock.patch.object(oauth_auth, "get_access_context", new=mock.AsyncMock(return_value={
                "principal": "principal-a", "scopes": scopes,
            })),
            mock.patch.object(index, "apply_managed_credentials", new=mock.AsyncMock()),
        ):
            asyncio.run(run())
        return seen

    def test_bearer_auth_binds_read_only_scope(self):
        seen = self._invoke(["runfuel:read"])
        self.assertEqual(seen["principal"], "principal-a")
        self.assertEqual(seen["scopes"], frozenset({"runfuel:read"}))

    def test_bearer_auth_binds_write_scope_when_granted(self):
        seen = self._invoke(["runfuel:read", "runfuel:write"])
        self.assertEqual(seen["scopes"], frozenset({"runfuel:read", "runfuel:write"}))


if __name__ == "__main__":
    unittest.main()
