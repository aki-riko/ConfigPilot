# coding: utf-8
"""引擎更新器的限流兜底:条件请求 + 本地缓存 + 403 回退。

PrismQML 引擎尚未内置这套能力时(``Updater.supports_release_cache`` 为
False),这里接管检查请求:带 ``If-None-Match`` 的条件请求命中 304 不消耗
GitHub 未认证配额;被限流(403)时用最近一次成功结果继续判断版本。
引擎升级后 ``create_app_updater`` 直接返回引擎实现,本层自动停用。
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit

from PySide6.QtCore import QStandardPaths, QUrl, Slot
from PySide6.QtNetwork import QNetworkReply, QNetworkRequest
from prismqml import Updater


_USER_AGENT = b"PrismQML-Updater"
_CACHE_FILENAME = "update-release-cache.json"
_CACHE_FORMAT_VERSION = 1
_FALLBACK_MAX_AGE_SECONDS = 7 * 24 * 60 * 60
_NOT_MODIFIED_STATUS = 304
_RATE_LIMITED_STATUS = 403
_RATE_LIMIT_MESSAGE = "GitHub 接口限流（403），请稍后重试"
_CACHE_MISS_MESSAGE = "更新信息未变化但本地缓存缺失"


def _is_safe_update_url(url: str) -> bool:
    """与引擎相同的更新地址安全约束。"""
    try:
        parsed = urlsplit((url or "").strip())
    except ValueError:
        return False
    if parsed.username or parsed.password or not parsed.hostname:
        return False
    if parsed.scheme.lower() == "https":
        return True
    return (
        parsed.scheme.lower() == "http"
        and parsed.hostname.lower() in {"localhost", "127.0.0.1", "::1"}
    )


def _default_cache_path() -> Path:
    base = QStandardPaths.writableLocation(
        QStandardPaths.StandardLocation.AppLocalDataLocation
    )
    return Path(base or QStandardPaths.writableLocation(
        QStandardPaths.StandardLocation.TempLocation
    )) / _CACHE_FILENAME


class ResilientUpdater(Updater):
    """为旧版引擎更新器补上条件请求与 403 缓存兜底。"""

    def __init__(
        self,
        repo: str,
        current_version: str,
        asset_keyword: str = "Setup",
        parent=None,
        *,
        cache_path: Optional[str] = None,
    ):
        super().__init__(repo, current_version, asset_keyword, parent)
        self._fallback_cache_path = (
            Path(cache_path) if cache_path else _default_cache_path()
        )

    # ==================== 检测 ====================
    @Slot()
    def checkForUpdate(self) -> None:
        """带条件请求的更新检查;结果经基类信号回传。"""
        if self._check_reply is not None or self._download_reply is not None:
            self.checkFailed.emit("更新检查已在进行")
            return
        self._expected_digest = ""
        self._expected_download_url = ""
        url = (
            f"{self.api_base_url}/repos/{self._repo.strip().strip('/')}"
            "/releases/latest"
        )
        if not _is_safe_update_url(url):
            self.checkFailed.emit("更新 API 地址不安全")
            return
        self._check_reply = self._nam.get(self._build_request(url))
        self._check_reply.finished.connect(self._on_check_finished)

    def _build_request(self, url: str) -> QNetworkRequest:
        request = QNetworkRequest(QUrl(url))
        request.setRawHeader(b"User-Agent", _USER_AGENT)
        request.setRawHeader(b"Accept", b"application/vnd.github+json")
        request.setAttribute(
            QNetworkRequest.Attribute.RedirectPolicyAttribute,
            QNetworkRequest.RedirectPolicy.NoLessSafeRedirectPolicy,
        )
        request.setAttribute(
            QNetworkRequest.Attribute.ConnectionCacheExpiryTimeoutSecondsAttribute,
            0,
        )
        entry = self._load_cache()
        if entry is not None and entry.get("etag"):
            request.setRawHeader(
                b"If-None-Match", str(entry["etag"]).encode("utf-8")
            )
        return request

    def _on_check_finished(self) -> None:
        reply = self._check_reply
        self._check_reply = None
        if reply is None:
            return
        status, error, message, payload, etag = _read_reply(reply)
        if status in (_NOT_MODIFIED_STATUS, _RATE_LIMITED_STATUS):
            self._replay_cached_release(status)
            return
        if error != QNetworkReply.NetworkError.NoError:
            self.checkFailed.emit(message)
            return
        self._process_and_cache(payload, etag)

    def _process_and_cache(self, payload: bytes, etag: str) -> None:
        failures = []
        connection = self.checkFailed.connect(failures.append)
        try:
            self._process_release_data(payload)
        finally:
            self.checkFailed.disconnect(connection)
        if not failures and etag:
            self._save_cache(etag, payload)

    def _replay_cached_release(self, status: int) -> None:
        entry = self._load_cache()
        if entry is None or not entry.get("payload"):
            message = (
                _CACHE_MISS_MESSAGE
                if status == _NOT_MODIFIED_STATUS
                else _RATE_LIMIT_MESSAGE
            )
            self.checkFailed.emit(message)
            return
        if (
            status == _RATE_LIMITED_STATUS
            and not _entry_is_fresh(entry)
        ):
            self.checkFailed.emit(_RATE_LIMIT_MESSAGE)
            return
        self._process_release_data(str(entry["payload"]).encode("utf-8"))

    # ==================== 缓存 ====================
    def _load_cache(self) -> Optional[dict]:
        try:
            text = self._fallback_cache_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except OSError:
            return None
        try:
            data = json.loads(text)
        except ValueError:
            return None
        if data.get("format") != _CACHE_FORMAT_VERSION:
            return None
        return data

    def _save_cache(self, etag: str, payload: bytes) -> None:
        if not etag or not payload:
            return
        try:
            text = payload.decode("utf-8")
        except UnicodeDecodeError:
            return
        document = {
            "format": _CACHE_FORMAT_VERSION,
            "etag": etag,
            "saved_at": time.time(),
            "payload": text,
        }
        temp_path = self._fallback_cache_path.with_name(
            self._fallback_cache_path.name + ".tmp"
        )
        try:
            self._fallback_cache_path.parent.mkdir(parents=True, exist_ok=True)
            temp_path.write_text(
                json.dumps(document, ensure_ascii=False), encoding="utf-8"
            )
            os.replace(temp_path, self._fallback_cache_path)
        except OSError:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass


def _read_reply(reply) -> tuple:
    """读取应答状态、错误、正文与 ETag,并释放应答对象。"""
    try:
        status = int(
            reply.attribute(
                QNetworkRequest.Attribute.HttpStatusCodeAttribute
            ) or 0
        )
        error = reply.error()
        message = reply.errorString()
        payload = b""
        if (
            error == QNetworkReply.NetworkError.NoError
            and status != _NOT_MODIFIED_STATUS
        ):
            payload = bytes(reply.readAll())
        etag = bytes(reply.rawHeader("ETag")).decode("utf-8", "ignore").strip()
    finally:
        reply.deleteLater()
    return status, error, message, payload, etag


def _entry_is_fresh(entry: dict) -> bool:
    try:
        saved_at = float(entry.get("saved_at") or 0.0)
    except (TypeError, ValueError):
        return False
    return (time.time() - saved_at) <= _FALLBACK_MAX_AGE_SECONDS


def create_app_updater(settings, parent=None):
    """构造 QML 用的更新器:引擎支持缓存时直接用引擎实现。"""
    updates = settings.updates
    current_version = f"v{settings.version}"
    if getattr(Updater, "supports_release_cache", False):
        updater = Updater(
            updates.repository,
            current_version,
            updates.asset_keyword,
            parent,
        )
    else:
        updater = ResilientUpdater(
            updates.repository,
            current_version,
            updates.asset_keyword,
            parent,
        )
    updater.set_require_artifact_digest(True)
    return updater
