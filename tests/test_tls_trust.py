import ssl
import sys
import unittest
from unittest.mock import patch

from backend import tls_trust


class TlsTrustTests(unittest.TestCase):
    def setUp(self):
        self._orig_context = ssl.SSLContext
        self._orig_flag = tls_trust._injected

    def tearDown(self):
        ssl.SSLContext = self._orig_context
        tls_trust._injected = self._orig_flag

    def test_injects_truststore_context(self):
        tls_trust._injected = False
        self.assertTrue(tls_trust.ensure_system_trust())
        self.assertEqual(ssl.SSLContext.__module__, "truststore._api")
        # 标准库 urllib 用的默认 context 也随之改用系统证书库
        self.assertEqual(type(ssl.create_default_context()).__module__, "truststore._api")

    def test_repeat_call_is_noop(self):
        tls_trust._injected = True
        with patch.dict(sys.modules, {"truststore": None}):
            self.assertTrue(tls_trust.ensure_system_trust())

    def test_import_failure_logs_and_falls_back(self):
        tls_trust._injected = False
        with patch.dict(sys.modules, {"truststore": None}):
            with self.assertLogs("backend.tls_trust", level="ERROR"):
                self.assertFalse(tls_trust.ensure_system_trust())
        self.assertIs(ssl.SSLContext, self._orig_context)
        self.assertFalse(tls_trust._injected)


if __name__ == "__main__":
    unittest.main()
