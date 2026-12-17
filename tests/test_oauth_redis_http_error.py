import os
os.environ.setdefault("RUNFUEL_BASE_URL", "https://runfuel-test.example")

import unittest
import httpx

from api.oauth_auth import _redis_http_error_code


class OAuthRedisHTTPErrorClassificationTests(unittest.TestCase):
    def classify(self, message):
        response = httpx.Response(
            400,
            json={"error": message},
            request=httpx.Request("POST", "https://redis.example"),
        )
        return _redis_http_error_code(response)

    def test_read_only_or_acl_denial_is_classified_as_permission_denied(self):
        self.assertEqual(
            self.classify("NOPERM this user has no permissions to run the 'EVAL' command"),
            "PERMISSION_DENIED",
        )

    def test_unknown_command_is_classified_without_echoing_server_message(self):
        self.assertEqual(
            self.classify("ERR unknown command 'EVAL' with args beginning with: secret-key"),
            "UNSUPPORTED_COMMAND",
        )

    def test_script_compilation_failure_is_classified(self):
        self.assertEqual(
            self.classify("ERR Error compiling script: private-key-value"),
            "SCRIPT_COMPILE_ERROR",
        )

    def test_wrong_argument_count_is_classified(self):
        self.assertEqual(
            self.classify("ERR wrong number of arguments for 'eval' command"),
            "WRONG_NUMBER_OF_ARGUMENTS",
        )

    def test_unrecognized_error_does_not_return_raw_response(self):
        result = self.classify("ERR private customer key and secret value")
        self.assertEqual(result, "REDIS_COMMAND_ERROR")
        self.assertNotIn("private", result)
        self.assertNotIn("secret", result)


if __name__ == "__main__":
    unittest.main()
