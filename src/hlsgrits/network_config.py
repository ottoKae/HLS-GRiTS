"""
Network configuration for HLS-GRiTS-core.

Handles SSL certificates, proxy settings, and session management for
environments where direct HTTPS to NASA servers is restricted (corporate
proxy, SSL inspection, GFW, etc.).

Configuration priority (highest wins):
    1. Config YAML network: section
    2. Environment variables (HTTPS_PROXY, SSL_CERT_FILE, etc.)
    3. System defaults (certifi bundle)
"""

from __future__ import annotations

import os
import ssl
import threading
from pathlib import Path
from typing import Any

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from hlsgrits.logger_config import get_logger

logger = get_logger(__name__)

# Thread-local session storage (mirrors S1-GRiTS asf_io.py pattern)
_thread_local: threading.local = threading.local()

# Module-level config state
_network_configured: bool = False
_ssl_verify: str | bool = True
_proxy_dict: dict[str, str] | None = None


def configure_network(config: dict) -> None:
    """
    Apply network settings from config YAML.

    Must be called BEFORE any earthaccess or requests operations.
    Reads config["network"] section and sets process-wide SSL/proxy state.
    """
    global _network_configured, _ssl_verify, _proxy_dict

    net_cfg = config.get("network", {})

    # --- SSL Certificate Configuration ---
    _ssl_verify = _resolve_ssl_verify(net_cfg)

    # --- Proxy Configuration ---
    _proxy_dict = _resolve_proxy(net_cfg)

    # --- Apply to environment (for libraries that read env vars directly) ---
    _apply_to_environment()

    _network_configured = True
    logger.info(
        "Network configured: verify=%s, proxy=%s",
        _ssl_verify if isinstance(_ssl_verify, str) else _ssl_verify,
        "set" if _proxy_dict else "none",
    )


def _resolve_ssl_verify(net_cfg: dict) -> str | bool:
    """Determine SSL verification setting."""
    verify = net_cfg.get("ssl_verify", None)

    if verify is not None:
        if isinstance(verify, bool):
            return verify
        # Could be a path to CA bundle
        if Path(verify).exists():
            return str(verify)
        logger.warning("ssl_verify path not found: %s, using True", verify)
        return True

    # Check environment variables
    ca_bundle = os.environ.get("REQUESTS_CA_BUNDLE") or os.environ.get("SSL_CERT_FILE")
    if ca_bundle and Path(ca_bundle).exists():
        logger.info("Using CA bundle from environment: %s", ca_bundle)
        return ca_bundle

    # Try truststore (Windows system certificate store)
    try:
        import truststore
        truststore.inject_into_ssl()
        logger.info("Using Windows system certificate store via truststore")
        return True
    except ImportError:
        pass

    return True


def _resolve_proxy(net_cfg: dict) -> dict[str, str] | None:
    """Determine proxy settings."""
    proxy_url = net_cfg.get("proxy", None)

    if proxy_url:
        return {"http": proxy_url, "https": proxy_url}

    # Check environment (requests reads these automatically, but we track them)
    env_proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
    if env_proxy:
        return {"http": env_proxy, "https": env_proxy}

    return None


def _apply_to_environment() -> None:
    """Set environment variables for libraries that read them directly."""
    global _ssl_verify, _proxy_dict

    if isinstance(_ssl_verify, str) and _ssl_verify not in ("True", "False"):
        os.environ.setdefault("REQUESTS_CA_BUNDLE", _ssl_verify)
        os.environ.setdefault("SSL_CERT_FILE", _ssl_verify)
        os.environ.setdefault("CURL_CA_BUNDLE", _ssl_verify)

    if _proxy_dict:
        for key, val in _proxy_dict.items():
            env_key = f"{key.upper()}_PROXY"
            os.environ.setdefault(env_key, val)


def get_session(
    retries: int = 5,
    backoff_factor: float = 1.0,
    pool_maxsize: int = 8,
) -> requests.Session:
    """
    Return a thread-local requests Session with retry and SSL configuration.

    Mirrors the S1-GRiTS asf_io.py pattern: one session per thread,
    reused across all downloads in that thread.
    """
    s = getattr(_thread_local, "session", None)
    if s is None:
        s = requests.Session()

        retry = Retry(
            total=retries,
            read=retries,
            connect=retries,
            backoff_factor=backoff_factor,
            status_forcelist=(429, 500, 502, 503, 504),
            allowed_methods=("GET", "HEAD", "POST"),
            raise_on_status=False,
        )
        adapter = HTTPAdapter(
            max_retries=retry,
            pool_connections=pool_maxsize,
            pool_maxsize=pool_maxsize,
        )
        s.mount("https://", adapter)
        s.mount("http://", adapter)

        # Apply SSL verification setting
        if _ssl_verify is not True:
            s.verify = _ssl_verify

        # Apply proxy
        if _proxy_dict:
            s.proxies = _proxy_dict

        _thread_local.session = s

    return s


def patch_earthaccess_session() -> None:
    """
    Monkey-patch earthaccess's internal session to use our SSL/proxy settings
    and increase CMR query timeout.

    earthaccess uses requests internally but doesn't expose SSL config or timeout.
    This patches the session AFTER login to inject our settings:
    - SSL verification (custom CA or disable)
    - Proxy configuration
    - CMR query timeout (120 seconds, up from default 30s)
    """
    try:
        import earthaccess

        # earthaccess stores its auth session on the module
        auth = getattr(earthaccess, "__auth__", None)
        if auth is None:
            return

        # Patch the internal session's verify and proxies
        session = getattr(auth, "session", None) or getattr(auth, "_session", None)
        if session and isinstance(session, requests.Session):
            if _ssl_verify is not True:
                session.verify = _ssl_verify
            if _proxy_dict:
                session.proxies.update(_proxy_dict)

            # Set CMR query timeout to 120 seconds (default is 30s)
            # Format: (connect_timeout, read_timeout)
            session.timeout = (30, 120)  # 30s to establish connection, 120s to receive data

            logger.debug(
                "Patched earthaccess session with network config (timeout=%s)",
                session.timeout,
            )
    except Exception as e:
        logger.debug("Could not patch earthaccess session: %s", e)
