"""Proxy routing policy: direct default for public X & Drive, HK egress proxy for protected accounts."""

from __future__ import annotations

import os
from collections.abc import Mapping
from urllib.parse import quote

from xdl.config import AppConfig
from xdl.db import QueueStore
from xdl.errors import ErrorType, ProxyNotConfiguredError

_PROXY_ENV_KEYS = frozenset({"http_proxy", "https_proxy", "all_proxy"})


def _normalize_username(username: str) -> str:
    return str(username or "").strip().lstrip("@").lower()


class ProxyRouter:
    """Routes X downloads direct vs. HK egress proxy and strips proxies from Drive upload environments."""

    def __init__(self, cfg: AppConfig, store: QueueStore | None = None) -> None:
        self.cfg = cfg
        self.store = store

    def is_protected(self, username: str) -> bool:
        norm = _normalize_username(username)
        if not norm:
            return False
        if norm in self.cfg.protected_accounts:
            return True
        if self.store is not None:
            account = self.store.get_account(norm)
            if account and bool(account.get("protected")):
                return True
        return False

    def build_hk_proxy_url(self) -> str | None:
        if not self.cfg.hk_proxy_enabled:
            return None

        explicit_url = (self.cfg.hk_proxy_url or "").strip()
        if explicit_url:
            return explicit_url

        host = (self.cfg.hk_proxy_host or "").strip()
        port = int(self.cfg.hk_proxy_port or 0)
        if not host or port <= 0:
            return None

        scheme = (self.cfg.hk_proxy_scheme or "http").strip().lower() or "http"
        user = (self.cfg.hk_proxy_user or "").strip()
        password = (self.cfg.hk_proxy_pass or "").strip()

        if user or password:
            creds = f"{quote(user, safe='')}:{quote(password, safe='')}@"
        else:
            creds = ""
        return f"{scheme}://{creds}{host}:{port}"

    def resolve_proxy(
        self,
        username: str,
        *,
        force_proxy: bool | None = None,
        node: str | None = None,
    ) -> str | None:
        eff_node = (node if node is not None else self.cfg.node_role or "").strip().lower()
        if eff_node == "altare" or eff_node.startswith("altare:"):
            return None
        if force_proxy is False:
            return None
        if force_proxy is None:
            if not self.is_protected(username):
                return None
            # Flexus itself is the clean HK egress IP; go direct locally to avoid hairpinning.
            if self.cfg.hk_proxy_local_direct:
                return None

        proxy_url = self.build_hk_proxy_url()
        if not proxy_url:
            clean_user = _normalize_username(username)
            raise ProxyNotConfiguredError(
                ErrorType.PROXY_NOT_CONFIGURED,
                f"HK proxy is required for protected account @{clean_user}, but proxy is disabled or unconfigured",
            )
        return proxy_url

    @staticmethod
    def drive_env_without_proxy(base_env: Mapping[str, str] | None = None) -> dict[str, str]:
        """Return a copy of env with HTTP_PROXY/HTTPS_PROXY/ALL_PROXY stripped so Drive uploads go direct."""
        source = os.environ if base_env is None else base_env
        return {
            str(k): str(v)
            for k, v in source.items()
            if str(k).lower() not in _PROXY_ENV_KEYS
        }


__all__ = ["ProxyRouter"]
