# coding: utf-8
"""让 Python 的 HTTPS 请求改用操作系统证书库。

背景：Nuitka 打包的 macOS 版里，OpenSSL 只会去编译机上的证书目录找根证书，
客户电脑上没有这个目录，所有 urllib 的 HTTPS 请求都会报
CERTIFICATE_VERIFY_FAILED(unable to get local issuer certificate)。
truststore 让 ssl 改用系统证书库(macOS 钥匙串 / Windows 证书库 / Linux 系统 CA)，
企业代理装在系统里的根证书也能被认可。

truststore 首次导入约 50ms，所以不在启动时注入，而是在后台请求线程里、
发请求之前调用 ensure_system_trust()；重复调用无开销。
"""

from __future__ import annotations

import logging
import threading


LOGGER = logging.getLogger(__name__)
_LOCK = threading.Lock()
_injected = False


def ensure_system_trust() -> bool:
    """把 ssl.SSLContext 替换为 truststore 版本；成功（或已注入）返回 True。"""
    global _injected
    if _injected:
        return True
    with _LOCK:
        if _injected:
            return True
        try:
            import truststore

            truststore.inject_into_ssl()
        except Exception:
            # 回退到 Python 默认证书配置：Windows 仍可用，macOS 打包版大概率失败。
            LOGGER.error("启用系统证书库失败，HTTPS 将使用 Python 默认证书配置", exc_info=True)
            return False
        _injected = True
        LOGGER.info("HTTPS 证书校验已切换到系统证书库(truststore)")
        return True
