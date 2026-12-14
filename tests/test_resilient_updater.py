import json
import time
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from PySide6.QtNetwork import QNetworkReply, QNetworkRequest
from prismqml import Updater

import prismqml.python.core.updater as engine_updater
from backend.resilient_updater import (
    ResilientUpdater,
    _RATE_LIMIT_MESSAGE,
    create_app_updater,
)
from backend.app_settings import load_app_settings


ROOT = Path(__file__).resolve().parents[1]
_DIGEST = "sha256:" + "b" * 64


def _release_payload(tag="v1.0.4"):
    return {
        "tag_name": tag,
        "body": "更新说明",
        "html_url": f"https://github.com/aki-riko/ConfigPilot/releases/tag/{tag}",
        "assets": [
            {
                "name": "ConfigPilot_Setup_1.0.4.exe",
                "browser_download_url": (
                    "https://example.com/ConfigPilot_Setup_1.0.4.exe"
                ),
                "digest": _DIGEST,
            }
        ],
    }


class FakeReply:
    def __init__(self, status=200, body=b"", etag="", message="", error=None):
        self._status = status
        self._body = body
        self._etag = etag
        self._message = message
        self._error = error or QNetworkReply.NetworkError.NoError
        self.deleted = False

    def attribute(self, _attribute):
        return self._status

    def error(self):
        return self._error

    def errorString(self):
        return self._message

    def readAll(self):
        return self._body

    def rawHeader(self, name):
        return self._etag.encode("utf-8") if str(name).lower() == "etag" else b""

    def deleteLater(self):
        self.deleted = True


class ResilientUpdaterTests(unittest.TestCase):
    def setUp(self):
        original_pick_asset = engine_updater._pick_asset
        patcher = mock.patch.object(
            engine_updater,
            "_pick_asset",
            lambda assets, keyword: original_pick_asset(assets, keyword, "win32"),
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.cache_path = str(Path(self.temp_dir.name) / "cache.json")
        self.updater = ResilientUpdater(
            "aki-riko/ConfigPilot",
            "v1.0.3",
            "Setup",
            cache_path=self.cache_path,
        )
        self.available = []
        self.failed = []
        self.up_to_date = []
        self.updater.updateAvailable.connect(
            lambda *args: self.available.append(args)
        )
        self.updater.checkFailed.connect(self.failed.append)
        self.updater.upToDate.connect(self.up_to_date.append)

    def _payload_bytes(self):
        return json.dumps(_release_payload()).encode("utf-8")

    def test_successful_reply_caches_release(self):
        self.updater._process_and_cache(self._payload_bytes(), 'W/"etag-1"')

        self.assertEqual(self.available[0][0], "v1.0.4")
        document = json.loads(Path(self.cache_path).read_text(encoding="utf-8"))
        self.assertEqual(document["etag"], 'W/"etag-1"')
        self.assertEqual(document["payload"], self._payload_bytes().decode())

    def test_not_modified_replays_cached_release(self):
        self.updater._save_cache('W/"etag-2"', self._payload_bytes())

        self.updater._replay_cached_release(304)

        self.assertEqual(self.available[0][0], "v1.0.4")
        self.assertEqual(self.failed, [])

    def test_not_modified_without_cache_reports_missing(self):
        self.updater._replay_cached_release(304)

        self.assertEqual(self.available, [])
        self.assertEqual(self.failed, ["更新信息未变化但本地缓存缺失"])

    def test_rate_limited_replays_fresh_cache(self):
        self.updater._save_cache('W/"etag-3"', self._payload_bytes())

        self.updater._replay_cached_release(403)

        self.assertEqual(self.available[0][0], "v1.0.4")
        self.assertEqual(self.failed, [])

    def test_rate_limited_without_cache_reports_limit(self):
        self.updater._replay_cached_release(403)

        self.assertEqual(self.failed, [_RATE_LIMIT_MESSAGE])

    def test_rate_limited_with_stale_cache_reports_limit(self):
        document = {
            "format": 1,
            "etag": 'W/"etag-4"',
            "saved_at": time.time() - 8 * 24 * 60 * 60,
            "payload": self._payload_bytes().decode("utf-8"),
        }
        Path(self.cache_path).write_text(
            json.dumps(document), encoding="utf-8"
        )

        self.updater._replay_cached_release(403)

        self.assertEqual(self.failed, [_RATE_LIMIT_MESSAGE])

    def test_network_error_keeps_original_message(self):
        reply = FakeReply(
            status=0,
            error=QNetworkReply.NetworkError.HostNotFoundError,
            message="Host not found",
        )

        status, error, message, payload, etag = _read(reply)

        self.assertEqual(status, 0)
        self.assertEqual(message, "Host not found")
        self.assertEqual(payload, b"")
        self.assertTrue(reply.deleted)

    def test_downward_engine_uses_engine_updater(self):
        settings = load_app_settings(ROOT / "app_config.json")

        with mock.patch.object(Updater, "supports_release_cache", True, create=True):
            updater = create_app_updater(settings)

        self.assertIs(type(updater), Updater)
        self.assertEqual(updater.currentVersion, f"v{settings.version}")

    def test_old_engine_gets_resilient_updater(self):
        settings = load_app_settings(ROOT / "app_config.json")
        with mock.patch.object(Updater, "supports_release_cache", False, create=True):
            updater = ResilientUpdater(
                settings.updates.repository,
                f"v{settings.version}",
                settings.updates.asset_keyword,
                cache_path=self.cache_path,
            )

        self.assertEqual(updater.repository, settings.updates.repository)
        self.assertTrue(updater.requireArtifactDigest)


def _read(reply):
    from backend.resilient_updater import _read_reply

    return _read_reply(reply)


if __name__ == "__main__":
    unittest.main()
