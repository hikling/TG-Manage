"""Per-account Xray & direct proxy route policy, subscription state and read-only projection."""
from __future__ import annotations

import asyncio
import base64
import contextlib
import inspect
import ipaddress
import logging
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote

import httpx

from backend.core.config import get_settings
from backend.services.subscription_import import (
    ImportedNode,
    SubscriptionError,
    _validate_public_url,
    fetch_subscription,
    parse_direct_proxies,
    parse_single_proxy_entry,
    parse_subscription,
)
from backend.services.xray_runtime import XrayRuntime, XrayRuntimeError
from backend.utils.atomic_io import read_json_safe, write_json_atomic
from backend.utils.tg_session import (
    get_account_session_string,
    get_session_mode,
    list_account_names,
)

logger = logging.getLogger("backend.account_routes")

HEALTH_INTERVAL_SECONDS = 300
CONFIRM_SECONDS = 60
GEO_TTL_SECONDS = 3600
GEO_FAILURE_RETRY_SECONDS = 300
GEO_ENDPOINT = "https://ipwho.is/"
GEO_FALLBACK_ENDPOINT = "https://ipapi.co/json/"

_POOL_SOURCES = ("manual", "primary", "fallback")
_SOURCE_PRIORITY = {"manual": 0, "primary": 1, "fallback": 2}


class RouteSetupRequired(ValueError):
    """No proxy/subscription or direct mode has ever been configured; account traffic must pause."""

    def __init__(self, message: str = "请先在设置中配置代理/订阅，或启用直连模式") -> None:
        super().__init__(message)


class CustomProxyUnavailable(RouteSetupRequired):
    """An account's explicit custom proxy is not ready; never silently fall back to direct."""

    def __init__(self) -> None:
        super().__init__("CUSTOM_PROXY_UNAVAILABLE")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _default_source() -> dict[str, Any]:
    return {"status": "unconfigured", "last_refreshed_at": None, "unsupported_count": 0}


def _default_assignment(mode: str = "direct") -> dict[str, Any]:
    return {
        "mode": mode, "key": None, "generation": 0, "runtime_generation": 0,
        "created_at": time.time(), "status": "pending" if mode != "direct" else "direct",
        "latency_ms": None, "route_checked_at": None, "exit_ip": None,
        "exit_country": None, "exit_region": None, "exit_checked_at": None,
        "exit_lookup_status": "pending",
    }


def _direct_proxy_url(proxy: dict[str, Any]) -> str:
    scheme = str(proxy.get("scheme") or "socks5").lower()
    host = str(proxy.get("hostname") or "")
    port = int(proxy.get("port") or 0)
    host_fmt = f"[{host}]" if ":" in host else host
    user = proxy.get("username")
    pwd = proxy.get("password")
    auth = ""
    if user is not None or pwd is not None:
        auth = f"{quote(str(user or ''), safe='')}:{quote(str(pwd or ''), safe='')}@"
    return f"{scheme}://{auth}{host_fmt}:{port}"


async def _probe_socks_port(port: int, timeout: float = 4.0) -> float | None:
    """Time local SOCKS CONNECT to Telegram DC; no Telegram session is opened."""
    async def run() -> float:
        from pyrogram.session.internals.data_center import DataCenter

        start = time.monotonic()
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            writer.write(b"\x05\x01\x00")
            await writer.drain()
            if await reader.readexactly(2) != b"\x05\x00":
                raise OSError("socks handshake")
            host, target_port = DataCenter(2, False, False, False)
            ip = ipaddress.ip_address(host)
            writer.write(bytes((5, 1, 0, 1 if ip.version == 4 else 4)) + ip.packed + target_port.to_bytes(2, "big"))
            await writer.drain()
            head = await reader.readexactly(4)
            if head[:3] != b"\x05\x00\x00":
                raise OSError("socks connect")
            size = {1: 4, 4: 16}.get(head[3])
            if head[3] == 3:
                size = (await reader.readexactly(1))[0]
            if size is None:
                raise OSError("socks address")
            await reader.readexactly(size + 2)
            return (time.monotonic() - start) * 1000
        finally:
            writer.close()
            with contextlib.suppress(OSError, asyncio.TimeoutError):
                await asyncio.wait_for(writer.wait_closed(), timeout=1)

    try:
        return await asyncio.wait_for(run(), timeout=timeout)
    except (OSError, asyncio.TimeoutError, asyncio.IncompleteReadError):
        return None


async def _probe_direct_proxy(proxy: dict[str, Any], timeout: float = 4.0) -> float | None:
    """Time a direct SOCKS5 / SOCKS4 / HTTP CONNECT handshake to Telegram DC2."""
    scheme = str(proxy.get("scheme") or "socks5").lower()
    host = str(proxy.get("hostname") or "")
    port = int(proxy.get("port") or 0)
    username = proxy.get("username")
    password = proxy.get("password")
    if not host or not (1 <= port <= 65535):
        return None

    async def run() -> float:
        from pyrogram.session.internals.data_center import DataCenter

        target_host, target_port = DataCenter(2, False, False, False)
        target_ip = ipaddress.ip_address(target_host)
        start = time.monotonic()
        reader, writer = await asyncio.open_connection(host, port)
        try:
            if scheme == "socks5":
                has_auth = username is not None or password is not None
                writer.write(b"\x05\x02\x00\x02" if has_auth else b"\x05\x01\x00")
                await writer.drain()
                greeting = await reader.readexactly(2)
                if greeting[0] != 5 or greeting[1] not in (0, 2):
                    raise OSError("socks5 greeting")
                if greeting[1] == 2:
                    u_bytes = str(username or "").encode("utf-8")[:255]
                    p_bytes = str(password or "").encode("utf-8")[:255]
                    writer.write(bytes((1, len(u_bytes))) + u_bytes + bytes((len(p_bytes),)) + p_bytes)
                    await writer.drain()
                    auth_reply = await reader.readexactly(2)
                    if auth_reply[1] != 0:
                        raise OSError("socks5 auth")
                writer.write(
                    bytes((5, 1, 0, 1 if target_ip.version == 4 else 4))
                    + target_ip.packed
                    + target_port.to_bytes(2, "big")
                )
                await writer.drain()
                head = await reader.readexactly(4)
                if head[:3] != b"\x05\x00\x00":
                    raise OSError("socks5 connect")
                size = {1: 4, 4: 16}.get(head[3])
                if head[3] == 3:
                    size = (await reader.readexactly(1))[0]
                if size is None:
                    raise OSError("socks5 addr")
                await reader.readexactly(size + 2)
                return (time.monotonic() - start) * 1000

            if scheme == "socks4":
                if target_ip.version != 4:
                    raise OSError("socks4 ipv4 only")
                u_bytes = str(username or "").encode("utf-8")[:255]
                writer.write(b"\x04\x01" + target_port.to_bytes(2, "big") + target_ip.packed + u_bytes + b"\x00")
                await writer.drain()
                reply = await reader.readexactly(8)
                if reply[1] != 0x5A:
                    raise OSError("socks4 connect")
                return (time.monotonic() - start) * 1000

            if scheme == "http":
                authority = f"{target_host}:{target_port}"
                lines = [f"CONNECT {authority} HTTP/1.1", f"Host: {authority}"]
                if username is not None or password is not None:
                    raw_auth = f"{username or ''}:{password or ''}".encode("utf-8")
                    token = base64.b64encode(raw_auth).decode("ascii")
                    lines.append(f"Proxy-Authorization: Basic {token}")
                lines.append("Proxy-Connection: Keep-Alive")
                writer.write(("\r\n".join(lines) + "\r\n\r\n").encode("ascii"))
                await writer.drain()
                head = await reader.readuntil(b"\r\n\r\n")
                status_line = head.split(b"\r\n", 1)[0].decode("iso-8859-1")
                parts = status_line.split(" ", 2)
                if len(parts) < 2 or not parts[1].startswith("2"):
                    raise OSError("http connect")
                return (time.monotonic() - start) * 1000

            raise OSError("unsupported direct proxy scheme")
        finally:
            writer.close()
            with contextlib.suppress(OSError, asyncio.TimeoutError):
                await asyncio.wait_for(writer.wait_closed(), timeout=1)

    try:
        return await asyncio.wait_for(run(), timeout=timeout)
    except (OSError, asyncio.TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
        return None


def _deserialize_node(raw: Any, source: str) -> ImportedNode | None:
    if not isinstance(raw, dict):
        return None
    try:
        outbound = raw.get("outbound")
        if not isinstance(outbound, dict):
            return None
        direct_proxy = raw.get("direct_proxy")
        if direct_proxy is not None and not isinstance(direct_proxy, dict):
            direct_proxy = None
        return ImportedNode(
            raw["node_id"],
            raw["label"],
            source,
            outbound,
            direct_proxy,
        )
    except (KeyError, TypeError):
        return None


class AccountRouteService:
    def __init__(self, directory: Path | None = None, runtime: XrayRuntime | None = None) -> None:
        self.directory = directory or get_settings().resolve_base_dir() / "xray"
        self.secrets_path = self.directory / "subscriptions.json"
        self.state_path = self.directory / "routes.json"
        self.runtime = runtime or XrayRuntime(self.directory)
        self._lock = asyncio.Lock()
        self._callbacks: list[Callable[[set[str]], Any]] = []
        self._confirm_tasks: dict[str, asyncio.Task[None]] = {}
        self._geo_tasks: set[asyncio.Task[None]] = set()
        self._geo_pending: set[str] = set()
        self._geo_inflight: dict[str, asyncio.Task[dict[str, str | None]]] = {}
        self._last_health = 0.0
        self._secret = read_json_safe(self.secrets_path, {})
        if not isinstance(self._secret, dict):
            self._secret = {}
        self._secret.setdefault("primary_url", None)
        self._secret.setdefault("fallback_url", None)
        self._secret.setdefault("manual_proxies", None)
        self._secret.setdefault("direct_mode", False)
        self._secret.setdefault("manual_allow_shared", True)
        self._secret.setdefault("account_overrides", {})
        if not isinstance(self._secret.get("account_overrides"), dict):
            self._secret["account_overrides"] = {}
        self._secret.setdefault(
            "ever_configured",
            bool(
                self._secret["primary_url"]
                or self._secret["fallback_url"]
                or self._secret["manual_proxies"]
                or self._secret["direct_mode"]
            ),
        )
        self._secret.setdefault("latency_threshold_ms", 800)
        sources = self._secret.setdefault("sources", {})
        if not isinstance(sources, dict):
            sources = {}
            self._secret["sources"] = sources
        for source in _POOL_SOURCES:
            sources.setdefault(source, _default_source())
        nodes = self._secret.setdefault("nodes", {})
        if not isinstance(nodes, dict):
            nodes = {}
            self._secret["nodes"] = nodes
        for source in _POOL_SOURCES:
            nodes.setdefault(source, [])
        self._state = read_json_safe(self.state_path, {})
        if not isinstance(self._state, dict):
            self._state = {}
        self._state.setdefault("assignments", {})
        self._state.setdefault("health", {})
        self._state.setdefault("generation", 0)
        self._geo_cache: dict[str, tuple[float, dict[str, str | None]]] = {}

    @staticmethod
    def _key(node: ImportedNode) -> str:
        return XrayRuntime.key(node)

    def _nodes(self) -> list[ImportedNode]:
        """Return pool nodes in priority order: manual -> primary -> fallback."""
        nodes: list[ImportedNode] = []
        for source in _POOL_SOURCES:
            for raw in self._secret["nodes"].get(source, []):
                node = _deserialize_node(raw, source)
                if node is not None:
                    nodes.append(node)
        return nodes

    def _override_entry(self, account_name: str) -> dict[str, Any] | None:
        raw = self._secret.get("account_overrides", {}).get(account_name)
        return raw if isinstance(raw, dict) and raw.get("mode") in ("direct", "proxy") else None

    def _override_node(self, account_name: str) -> ImportedNode | None:
        entry = self._override_entry(account_name)
        if not entry or entry.get("mode") != "proxy":
            return None
        return _deserialize_node(entry.get("node"), "custom")

    def _custom_nodes(self) -> list[ImportedNode]:
        seen: set[str] = set()
        nodes: list[ImportedNode] = []
        for entry in self._secret.get("account_overrides", {}).values():
            if not isinstance(entry, dict) or entry.get("mode") != "proxy":
                continue
            node = _deserialize_node(entry.get("node"), "custom")
            if node is not None:
                key = self._key(node)
                if key not in seen:
                    seen.add(key)
                    nodes.append(node)
        return nodes

    def _all_managed_nodes(self) -> list[ImportedNode]:
        seen: set[str] = set()
        combined: list[ImportedNode] = []
        for node in (*self._nodes(), *self._custom_nodes()):
            key = self._key(node)
            if key not in seen:
                seen.add(key)
                combined.append(node)
        return combined

    def _node_by_key(self, key: str) -> ImportedNode | None:
        for node in self._all_managed_nodes():
            if self._key(node) == key:
                return node
        return None

    @staticmethod
    def _xray_nodes(nodes: list[ImportedNode]) -> list[ImportedNode]:
        return [node for node in nodes if node.outbound]

    def _save_secret(self) -> None:
        write_json_atomic(self.secrets_path, self._secret)
        os.chmod(self.secrets_path, 0o600)

    def _save_state(self) -> None:
        write_json_atomic(self.state_path, self._state)
        os.chmod(self.state_path, 0o600)

    def _all_accounts(self) -> set[str]:
        directory = get_settings().resolve_session_dir()
        extension = "*.session_string" if get_session_mode() == "string" else "*.session"
        durable = {
            path.name.removesuffix(".session_string" if get_session_mode() == "string" else ".session")
            for path in directory.glob(extension) if path.is_file()
        }
        if get_session_mode() == "string":
            durable.update(name for name in list_account_names() if get_account_session_string(name))
        now = time.time()
        for name, entry in list(self._state["assignments"].items()):
            if name not in durable and now - float(entry.get("created_at") or 0) > 35 * 60:
                self._state["assignments"].pop(name, None)
        pending = set(self._state["assignments"])
        overrides = set(self._secret.get("account_overrides", {}))
        return durable | pending | overrides

    def register_change_callback(self, callback: Callable[[set[str]], Any]) -> None:
        if callback not in self._callbacks:
            self._callbacks.append(callback)

    async def _notify(self, changed: set[str]) -> None:
        if not changed:
            return
        for callback in tuple(self._callbacks):
            try:
                result = callback(set(changed))
                if inspect.isawaitable(result):
                    await result
            except Exception as exc:
                logger.warning("账户路由变更通知失败（%s）", type(exc).__name__)

    async def startup(self) -> None:
        async with self._lock:
            managed = self._all_managed_nodes()
            xray_nodes = self._xray_nodes(managed)
            if xray_nodes:
                try:
                    await self.runtime.replace(xray_nodes)
                except (XrayRuntimeError, OSError) as exc:
                    logger.warning("Xray 启动失败（%s）", type(exc).__name__)
            changed = self._reconcile()
        await self._notify(changed)
        if not self._nodes() and (self._secret["primary_url"] or self._secret["fallback_url"]):
            await self.refresh_subscriptions()
        else:
            self._schedule_geo_for_accounts(changed)
            if managed and (self.runtime.active or any(node.direct_proxy for node in managed)):
                await self.health_tick()

    async def shutdown(self) -> None:
        for task in (*self._confirm_tasks.values(), *self._geo_tasks, *self._geo_inflight.values()):
            task.cancel()
        if self._confirm_tasks or self._geo_tasks or self._geo_inflight:
            await asyncio.gather(
                *self._confirm_tasks.values(), *self._geo_tasks, *self._geo_inflight.values(),
                return_exceptions=True,
            )
        self._confirm_tasks.clear()
        self._geo_tasks.clear()
        self._geo_pending.clear()
        self._geo_inflight.clear()
        self._callbacks.clear()
        await self.runtime.shutdown()

    async def get_subscription_settings(self) -> dict[str, Any]:
        return self._settings_projection()

    def _has_active_endpoint(self, key: str) -> bool:
        if self.runtime.port_for(key) is not None:
            return True
        node = self._node_by_key(key)
        return node is not None and node.direct_proxy is not None

    def _probe_usable(self, key: str) -> bool:
        health = self._state["health"].get(key, {})
        latency = health.get("latency_ms")
        return (
            health.get("healthy") is True
            and not health.get("bad_streak")
            and (latency is None or latency <= self._secret["latency_threshold_ms"])
            and self._has_active_endpoint(key)
        )

    def _settings_projection(self) -> dict[str, Any]:
        sources: dict[str, Any] = {}
        nodes_by_source: dict[str, list[ImportedNode]] = {source: [] for source in _POOL_SOURCES}
        for node in self._nodes():
            nodes_by_source[node.source].append(node)
        labels = {"primary": "主订阅", "fallback": "兜底订阅", "manual": "手动代理"}
        for source in _POOL_SOURCES:
            raw = self._secret["sources"].get(source, {})
            imported = nodes_by_source[source]
            usable_count = 0
            for node in imported:
                key = self._key(node)
                if (
                    self._probe_usable(key)
                    and "geo_failed_until" not in self._state["health"].get(key, {})
                ):
                    usable_count += 1
            configured = bool(
                self._secret.get("manual_proxies") if source == "manual" else self._secret.get(f"{source}_url")
            )
            sources[source] = {
                "configured": configured,
                "status": str(raw.get("status") or "unconfigured"),
                "last_refreshed_at": raw.get("last_refreshed_at"),
                "imported_count": len(imported),
                "usable_count": usable_count,
                "unsupported_count": int(raw.get("unsupported_count") or 0) + len(imported) - usable_count,
                "label": labels[source],
            }
        assignments = self._state["assignments"].values()
        modes = {entry.get("mode") for entry in assignments if isinstance(entry, dict)}
        if self._secret.get("direct_mode"):
            route_mode = "mixed" if len(modes) > 1 else (next(iter(modes)) if modes else "direct")
        elif not self._secret["ever_configured"]:
            route_mode = "setup_required"
        elif not modes:
            route_mode = "direct"
        elif len(modes) > 1:
            route_mode = "mixed"
        else:
            route_mode = next(iter(modes))
        return {
            **sources,
            "direct_mode": bool(self._secret.get("direct_mode", False)),
            "manual_allow_shared": bool(self._secret.get("manual_allow_shared", True)),
            "latency_threshold_ms": self._secret["latency_threshold_ms"],
            "route_mode": route_mode,
        }

    async def _probe_node(self, node: ImportedNode, port: int | None = None) -> float | None:
        actual_port = port if port is not None else self.runtime.port_for(self._key(node))
        if actual_port is not None:
            return await _probe_socks_port(actual_port)
        if node.direct_proxy is not None:
            return await _probe_direct_proxy(node.direct_proxy)
        return None

    async def _sync_runtime_and_reconcile(self, *, probe_keys: set[str] | None = None) -> set[str]:
        """Apply current pool + custom nodes to Xray, optionally probe selected keys, and reconcile."""
        async with self._lock:
            managed = self._all_managed_nodes()
            managed_keys = {self._key(node) for node in managed}
            xray_nodes = self._xray_nodes(managed)
            try:
                await self.runtime.replace(xray_nodes)
            except (XrayRuntimeError, OSError) as exc:
                logger.warning("Xray 配置更新失败（%s）", type(exc).__name__)
            for key in set(self._state["health"]) - managed_keys:
                self._state["health"].pop(key, None)
                self._geo_cache.pop(key, None)
                task = self._confirm_tasks.pop(key, None)
                if task is not None:
                    task.cancel()
            if probe_keys:
                targets = [node for node in managed if self._key(node) in probe_keys]
                semaphore = asyncio.Semaphore(6)
                samples: dict[str, float | None] = {}

                async def sample_one(node: ImportedNode) -> None:
                    async with semaphore:
                        samples[self._key(node)] = await self._probe_node(node)

                await asyncio.gather(*(sample_one(node) for node in targets))
                for key, latency in samples.items():
                    self._record_sample(key, latency)
            changed = self._reconcile()
        await self._notify(changed)
        self._schedule_geo_for_accounts(changed)
        return changed

    async def update_subscription_settings(self, changes: dict[str, Any]) -> dict[str, Any]:
        allowed_keys = {
            "primary_url",
            "fallback_url",
            "manual_proxies",
            "direct_mode",
            "manual_allow_shared",
            "latency_threshold_ms",
        }
        if not isinstance(changes, dict) or set(changes) - allowed_keys:
            raise SubscriptionError("SUBSCRIPTION_SETTINGS_INVALID")

        for source in ("primary", "fallback"):
            field = f"{source}_url"
            if field in changes and changes[field] is not None and str(changes[field]).strip():
                await _validate_public_url(str(changes[field]).strip())

        parsed_manual = None
        if "manual_proxies" in changes and changes["manual_proxies"] is not None:
            raw_manual = str(changes["manual_proxies"]).strip()
            if raw_manual:
                parsed_manual = parse_direct_proxies(raw_manual, "manual")
                if not parsed_manual.nodes:
                    raise SubscriptionError("MANUAL_PROXY_NO_SUPPORTED_NODES")

        if "direct_mode" in changes and not isinstance(changes["direct_mode"], bool):
            raise SubscriptionError("SUBSCRIPTION_SETTINGS_INVALID")
        if "manual_allow_shared" in changes and not isinstance(changes["manual_allow_shared"], bool):
            raise SubscriptionError("SUBSCRIPTION_SETTINGS_INVALID")
        if "latency_threshold_ms" in changes:
            value = changes["latency_threshold_ms"]
            if isinstance(value, bool) or not isinstance(value, int) or not 100 <= value <= 10000:
                raise SubscriptionError("LATENCY_THRESHOLD_INVALID")

        changed_url = False
        changed_manual = False
        changed_policy = False
        manual_keys: set[str] = set()

        async with self._lock:
            for source in ("primary", "fallback"):
                field = f"{source}_url"
                if field in changes:
                    new_url = str(changes[field]).strip() if changes[field] else None
                    changed_url |= self._secret.get(field) != new_url
                    self._secret[field] = new_url
                    if new_url:
                        self._secret["ever_configured"] = True
                    else:
                        self._secret["nodes"][source] = []
                        self._secret["sources"][source] = _default_source()

            if "manual_proxies" in changes:
                raw_manual = str(changes["manual_proxies"]).strip() if changes["manual_proxies"] else None
                changed_manual |= self._secret.get("manual_proxies") != raw_manual
                self._secret["manual_proxies"] = raw_manual
                if raw_manual and parsed_manual is not None:
                    self._secret["ever_configured"] = True
                    self._secret["nodes"]["manual"] = [node.__dict__ for node in parsed_manual.nodes]
                    self._secret["sources"]["manual"] = {
                        "status": "ready",
                        "last_refreshed_at": _now(),
                        "unsupported_count": parsed_manual.unsupported_count,
                    }
                    manual_keys = {self._key(node) for node in parsed_manual.nodes}
                else:
                    self._secret["nodes"]["manual"] = []
                    self._secret["sources"]["manual"] = _default_source()

            if "direct_mode" in changes:
                new_direct = bool(changes["direct_mode"])
                changed_policy |= bool(self._secret.get("direct_mode", False)) != new_direct
                self._secret["direct_mode"] = new_direct
                if new_direct:
                    self._secret["ever_configured"] = True

            if "manual_allow_shared" in changes:
                new_shared = bool(changes["manual_allow_shared"])
                changed_policy |= bool(self._secret.get("manual_allow_shared", True)) != new_shared
                self._secret["manual_allow_shared"] = new_shared

            if "latency_threshold_ms" in changes:
                changed_policy |= self._secret["latency_threshold_ms"] != changes["latency_threshold_ms"]
                self._secret["latency_threshold_ms"] = changes["latency_threshold_ms"]

            self._save_secret()

        if changed_manual:
            await self._sync_runtime_and_reconcile(probe_keys=manual_keys)
        if changed_url:
            await self.refresh_subscriptions()
        elif not changed_manual and changed_policy:
            async with self._lock:
                changed = self._reconcile()
            await self._notify(changed)
            self._schedule_geo_for_accounts(changed)

        return self._settings_projection()

    async def set_account_override(
        self,
        account_name: str,
        *,
        mode: str,
        proxy: str | None = None,
    ) -> dict[str, Any]:
        """Configure a per-account route override: auto, direct, or custom proxy/node."""
        if mode not in ("auto", "direct", "proxy"):
            raise SubscriptionError("INVALID_ACCOUNT_PROXY")

        probe_keys: set[str] = set()
        async with self._lock:
            overrides = self._secret.setdefault("account_overrides", {})
            if mode == "auto":
                overrides.pop(account_name, None)
            elif mode == "direct":
                overrides[account_name] = {"mode": "direct", "node": None, "preview": None}
            else:
                cleaned = str(proxy or "").strip() if proxy is not None else ""
                if cleaned:
                    node, preview = parse_single_proxy_entry(cleaned)
                    overrides[account_name] = {
                        "mode": "proxy",
                        "node": node.__dict__,
                        "preview": preview,
                    }
                    probe_keys.add(self._key(node))
                else:
                    existing = overrides.get(account_name)
                    if not isinstance(existing, dict) or existing.get("mode") != "proxy" or not existing.get("node"):
                        raise SubscriptionError("INVALID_ACCOUNT_PROXY")
                    existing_node = _deserialize_node(existing.get("node"), "custom")
                    if existing_node is not None:
                        probe_keys.add(self._key(existing_node))
            self._save_secret()

        await self._sync_runtime_and_reconcile(probe_keys=probe_keys)
        return self.account_route_status(account_name)

    async def refresh_subscriptions(self) -> set[str]:
        """Fetch sources, validate a candidate, then atomically publish routes."""
        async with self._lock:
            prospective = {source: list(self._secret["nodes"].get(source, [])) for source in _POOL_SOURCES}
            source_updates: dict[str, dict[str, Any]] = {}
            changed_sources: set[str] = set()
            for source in ("primary", "fallback"):
                url = self._secret.get(f"{source}_url")
                if not url:
                    prospective[source] = []
                    source_updates[source] = _default_source()
                    continue
                try:
                    result = parse_subscription(await fetch_subscription(url), source)
                    if not result.nodes:
                        raise SubscriptionError("SUBSCRIPTION_NO_SUPPORTED_NODES")
                    prospective[source] = [node.__dict__ for node in result.nodes]
                    source_updates[source] = {
                        "status": "ready",
                        "last_refreshed_at": _now(),
                        "unsupported_count": result.unsupported_count,
                    }
                    changed_sources.add(source)
                except SubscriptionError as exc:
                    source_updates[source] = {
                        **self._secret["sources"].get(source, _default_source()),
                        "status": str(exc),
                    }

            candidates_pool = [
                node
                for source in _POOL_SOURCES
                for raw in prospective[source]
                if (node := _deserialize_node(raw, source)) is not None
            ]
            custom_nodes = self._custom_nodes()
            all_candidates: list[ImportedNode] = []
            seen_keys: set[str] = set()
            for node in (*candidates_pool, *custom_nodes):
                key = self._key(node)
                if key not in seen_keys:
                    seen_keys.add(key)
                    all_candidates.append(node)

            xray_candidates = self._xray_nodes(all_candidates)
            samples: dict[str, float | None] = {}

            async def accept(ports: dict[str, int]) -> bool:
                semaphore = asyncio.Semaphore(6)

                async def sample(key: str, port: int) -> None:
                    async with semaphore:
                        samples[key] = await _probe_socks_port(port)

                await asyncio.gather(*(sample(key, port) for key, port in ports.items()))
                has_usable_candidate = any(
                    latency is not None and latency <= self._secret["latency_threshold_ms"]
                    for latency in samples.values()
                )
                has_working_previous = any(
                    self._state["health"].get(self._key(node), {}).get("healthy") is True
                    and self.runtime.port_for(self._key(node)) is not None
                    for node in self._nodes()
                )
                # Preserve a working generation if every new exit fails. An
                # initial unreachable pool must still be published so the
                # recovery job can observe it and leave setup_required.
                return has_usable_candidate or not has_working_previous

            previous_keys = {self._key(node) for node in self._xray_nodes(self._all_managed_nodes())}
            proposed_xray_keys = {self._key(node) for node in xray_candidates}
            proposed_all_keys = {self._key(node) for node in all_candidates}
            try:
                await self.runtime.replace(
                    xray_candidates,
                    accept=accept if changed_sources and proposed_xray_keys != previous_keys else None,
                )
            except (XrayRuntimeError, OSError) as exc:
                for source in changed_sources:
                    source_updates[source] = {
                        **self._secret["sources"].get(source, _default_source()),
                        "status": "XRAY_CANDIDATE_FAILED",
                    }
                self._secret["sources"].update(source_updates)
                self._save_secret()
                logger.warning("Xray 候选配置未启用（%s）", type(exc).__name__)
            else:
                self._secret["nodes"] = prospective
                self._secret["sources"].update(source_updates)
                self._save_secret()
                for key in set(self._state["health"]) - proposed_all_keys:
                    self._state["health"].pop(key, None)
                    self._geo_cache.pop(key, None)
                    task = self._confirm_tasks.pop(key, None)
                    if task is not None:
                        task.cancel()
                # Re-probe installed nodes whose IDs did not trigger the candidate validator.
                unchecked = [node for node in all_candidates if self._key(node) not in samples]
                semaphore = asyncio.Semaphore(6)

                async def sample_installed(node: ImportedNode) -> None:
                    key = self._key(node)
                    async with semaphore:
                        samples[key] = await self._probe_node(node)

                await asyncio.gather(*(sample_installed(node) for node in unchecked))
                for key, latency in samples.items():
                    self._record_sample(key, latency)
            changed = self._reconcile()
        await self._notify(changed)
        self._schedule_geo_for_accounts(changed)
        return changed

    async def subscription_tick(self) -> set[str]:
        return await self.refresh_subscriptions()

    def _record_sample(self, key: str, latency: float | None) -> None:
        state = self._state["health"].setdefault(
            key, {"healthy": None, "bad_streak": 0, "good_streak": 0, "latency_ms": None, "checked_at": None}
        )
        threshold = self._secret["latency_threshold_ms"]
        good = latency is not None and latency <= threshold
        state["checked_at"] = _now()
        state["latency_ms"] = round(latency) if latency is not None else None
        if good:
            state["good_streak"] = min(2, state["good_streak"] + 1)
            state["bad_streak"] = 0
            if state["healthy"] is not False or state["good_streak"] >= 2:
                state["healthy"] = True
        else:
            state["bad_streak"] = min(2, state["bad_streak"] + 1)
            state["good_streak"] = 0
            if state["bad_streak"] >= 2:
                state["healthy"] = False
                self._geo_cache.pop(key, None)
            elif key not in self._confirm_tasks:
                self._confirm_tasks[key] = asyncio.create_task(self._confirm_after(key))

    def _geo_quarantined(self, key: str) -> bool:
        return float(self._state["health"].get(key, {}).get("geo_failed_until") or 0) > time.time()

    async def _confirm_after(self, key: str) -> None:
        try:
            await asyncio.sleep(CONFIRM_SECONDS)
            async with self._lock:
                node = self._node_by_key(key)
                if node is None:
                    return
                port = self.runtime.port_for(key)
                if port is None and node.direct_proxy is None:
                    return
                latency = await self._probe_node(node, port)
                self._record_sample(key, latency)
                changed = self._reconcile()
            await self._notify(changed)
            self._schedule_geo_for_accounts(changed)
        except asyncio.CancelledError:
            raise
        finally:
            self._confirm_tasks.pop(key, None)

    async def health_tick(self) -> set[str]:
        async with self._lock:
            self._last_health = time.monotonic()
            managed = self._all_managed_nodes()
            xray_nodes = self._xray_nodes(managed)
            if xray_nodes and (self.runtime.active is None or self.runtime.active.process.returncode is not None):
                try:
                    await self.runtime.replace(xray_nodes)
                except (XrayRuntimeError, OSError) as exc:
                    logger.warning("Xray 重启失败（%s）", type(exc).__name__)
            semaphore = asyncio.Semaphore(6)
            samples: dict[str, float | None] = {}

            async def probe(node: ImportedNode) -> None:
                key = self._key(node)
                async with semaphore:
                    samples[key] = await self._probe_node(node)

            await asyncio.gather(*(probe(node) for node in managed))
            for key, latency in samples.items():
                self._record_sample(key, latency)
            changed = self._reconcile()
        await self._notify(changed)
        now = time.monotonic()
        geo_due = {
            account for account, entry in self._state["assignments"].items()
            if isinstance(entry, dict) and entry.get("mode") != "setup_required"
            and (
                (cached := self._geo_cache.get(entry.get("key") or "direct")) is None
                or now - cached[0] >= (
                    GEO_TTL_SECONDS
                    if cached[1].get("ip") and cached[1].get("country")
                    else GEO_FAILURE_RETRY_SECONDS
                )
            )
        }
        self._schedule_geo_for_accounts(changed | geo_due)
        return changed

    def _node_exit_ips(self) -> dict[str, str]:
        ips: dict[str, str] = {}
        for entry in self._state["assignments"].values():
            if isinstance(entry, dict) and entry.get("key") and entry.get("exit_ip"):
                ips[entry["key"]] = entry["exit_ip"]
        for key, (_, geo) in self._geo_cache.items():
            if geo.get("ip"):
                ips[key] = geo["ip"]
        return ips

    def _best_node(
        self, account: str, *, exclude: str | None = None, source: str | None = None,
        occupied_keys: set[str] | None = None, used_ips: set[str] | None = None,
        node_ips: dict[str, str] | None = None, min_good_streak: int = 0,
    ) -> ImportedNode | None:
        if node_ips is None:
            node_ips = self._node_exit_ips()
        if occupied_keys is None:
            occupied_keys = {
                entry["key"] for name, entry in self._state["assignments"].items()
                if name != account and isinstance(entry, dict) and entry.get("key")
            }
        if used_ips is None:
            used_ips = {ip for key in occupied_keys if (ip := node_ips.get(key))}
        eligible: list[ImportedNode] = []
        for node in self._nodes():
            key = self._key(node)
            if (
                key == exclude
                or key in occupied_keys
                or (source and node.source != source)
                or not self._probe_usable(key)
                or self._geo_quarantined(key)
                or self._state["health"].get(key, {}).get("good_streak", 0) < min_good_streak
                or node_ips.get(key) in used_ips
            ):
                continue
            eligible.append(node)
        if not eligible:
            return None
        return min(
            eligible,
            key=lambda node: (
                _SOURCE_PRIORITY.get(node.source, 9),
                self._state["health"][self._key(node)].get("latency_ms") or 999999,
            ),
        )

    def _best_shared_manual_node(self, usage_counts: dict[str, int]) -> ImportedNode | None:
        """Select a usable manual proxy for sharing when accounts exceed manual proxy count."""
        eligible = [
            node for node in self._nodes()
            if node.source == "manual"
            and self._probe_usable(self._key(node))
            and not self._geo_quarantined(self._key(node))
        ]
        if not eligible:
            # Allow freshly added direct proxies awaiting initial probe when user explicitly configured them.
            eligible = [
                node for node in self._nodes()
                if node.source == "manual"
                and self._has_active_endpoint(self._key(node))
                and self._state["health"].get(self._key(node), {}).get("healthy") is not False
                and not self._geo_quarantined(self._key(node))
            ]
        if not eligible:
            return None
        return min(
            eligible,
            key=lambda node: (
                usage_counts.get(self._key(node), 0),
                self._state["health"].get(self._key(node), {}).get("latency_ms") or 999999,
            ),
        )

    def _assign(
        self, account: str, node: ImportedNode | None, *, force_mode: str | None = None
    ) -> bool:
        assignments = self._state["assignments"]
        old = assignments.get(account)
        if force_mode is not None:
            mode = force_mode
        elif node is not None:
            mode = node.source
        elif self._secret.get("direct_mode") or self._secret["ever_configured"]:
            mode = "direct"
        else:
            mode = "setup_required"
        key = self._key(node) if node else None
        runtime_generation = self.runtime.active.number if (node and node.outbound and self.runtime.active) else 0
        if (
            old
            and old.get("mode") == mode
            and old.get("key") == key
            and old.get("runtime_generation") == runtime_generation
        ):
            return False
        if key and old and old.get("key") == key and old.get("runtime_generation") != runtime_generation:
            self._geo_cache.pop(key, None)
        self._state["generation"] = int(self._state["generation"]) + 1
        entry = _default_assignment(mode)
        entry.update({
            "key": key,
            "generation": self._state["generation"],
            "runtime_generation": runtime_generation,
            "status": "pending" if node else mode,
        })
        if node:
            health = self._state["health"].get(key, {})
            entry["latency_ms"] = health.get("latency_ms")
            entry["route_checked_at"] = health.get("checked_at")
            entry["status"] = (
                "healthy"
                if (health.get("healthy") or (mode == "custom" and self._has_active_endpoint(key)))
                else "pending"
            )
        assignments[account] = entry
        return True

    def _reconcile(self) -> set[str]:
        changed: set[str] = set()
        accounts = sorted(self._all_accounts())
        nodes = {self._key(node): node for node in self._nodes()}
        node_ips = self._node_exit_ips()
        occupied_keys: set[str] = set()
        used_ips: set[str] = set()
        sticky: dict[str, ImportedNode] = {}
        usage_counts: dict[str, int] = {}

        # First handle accounts with explicit per-account overrides.
        pool_accounts: list[str] = []
        for account in accounts:
            override = self._override_entry(account)
            if override is None:
                pool_accounts.append(account)
                continue
            if override["mode"] == "direct":
                if self._assign(account, None, force_mode="direct"):
                    changed.add(account)
            else:
                custom_node = self._override_node(account)
                if custom_node is not None:
                    key = self._key(custom_node)
                    if self._assign(account, custom_node, force_mode="custom"):
                        changed.add(account)
                    else:
                        current = self._state["assignments"].get(account)
                        if isinstance(current, dict):
                            node_health = self._state["health"].get(key, {})
                            current["latency_ms"] = node_health.get("latency_ms")
                            current["route_checked_at"] = node_health.get("checked_at")
                            if not self._has_active_endpoint(key) or node_health.get("bad_streak", 0) >= 2:
                                current["status"] = "error"
                            elif node_health.get("bad_streak", 0) == 1:
                                current["status"] = "degraded"
                            else:
                                current["status"] = "healthy"
                elif self._assign(account, None, force_mode="custom"):
                    self._state["assignments"][account]["status"] = "error"
                    changed.add(account)

        # Global direct mode: bypass global pools for non-override accounts.
        if self._secret.get("direct_mode"):
            for account in pool_accounts:
                if self._assign(account, None, force_mode="direct"):
                    changed.add(account)
            self._save_state()
            return changed

        # Reserve existing healthy exclusive routes first.
        for account in pool_accounts:
            current = self._state["assignments"].get(account)
            current_key = current.get("key") if isinstance(current, dict) else None
            health = self._state["health"].get(current_key, {}) if current_key else {}
            ip = node_ips.get(current_key) if current_key else None
            if (
                current_key in nodes
                and current_key not in occupied_keys
                and ip not in used_ips
                and self._has_active_endpoint(current_key)
                and health.get("bad_streak", 0) < 2
                and not self._geo_quarantined(current_key)
            ):
                sticky[account] = nodes[current_key]
                occupied_keys.add(current_key)
                usage_counts[current_key] = usage_counts.get(current_key, 0) + 1
                if ip:
                    used_ips.add(ip)

        unassigned: list[str] = []
        for account in pool_accounts:
            current = self._state["assignments"].get(account)
            current_key = current.get("key") if isinstance(current, dict) else None
            health = self._state["health"].get(current_key, {}) if current_key else {}
            node = sticky.get(account)
            if node and node.source in ("primary", "fallback"):
                # Promote to higher-priority pool once recovered (2 consecutive good checks).
                higher_sources = ("manual",) if node.source == "primary" else ("manual", "primary")
                for target_source in higher_sources:
                    better = self._best_node(
                        account,
                        source=target_source,
                        occupied_keys=occupied_keys,
                        used_ips=used_ips,
                        node_ips=node_ips,
                        min_good_streak=2,
                    )
                    if better is not None:
                        occupied_keys.discard(current_key)
                        usage_counts[current_key] = max(0, usage_counts.get(current_key, 1) - 1)
                        old_ip = node_ips.get(current_key)
                        if old_ip:
                            used_ips.discard(old_ip)
                        node = better
                        break
            if node is None:
                recovering_direct = bool(current and current.get("mode") == "direct")
                node = self._best_node(
                    account,
                    exclude=current_key if health.get("bad_streak", 0) >= 2 else None,
                    occupied_keys=occupied_keys,
                    used_ips=used_ips,
                    node_ips=node_ips,
                    min_good_streak=2 if recovering_direct else 0,
                )
            if node is not None:
                key = self._key(node)
                occupied_keys.add(key)
                usage_counts[key] = usage_counts.get(key, 0) + 1
                ip = node_ips.get(key)
                if ip:
                    used_ips.add(ip)
                if self._assign(account, node):
                    changed.add(account)
                elif current:
                    node_health = self._state["health"].get(key, {})
                    current["latency_ms"] = node_health.get("latency_ms")
                    current["route_checked_at"] = node_health.get("checked_at")
                    current["status"] = "healthy" if node_health.get("bad_streak", 0) == 0 else "degraded"
            else:
                unassigned.append(account)

        # Second pass: when manual proxies are configured and sharing is enabled,
        # share healthy manual proxies round-robin so a single HTTP/SOCKS5 proxy
        # can serve multiple accounts instead of dropping extras to direct.
        allow_shared_manual = bool(self._secret.get("manual_allow_shared", True))
        for account in unassigned:
            current = self._state["assignments"].get(account)
            shared_node = self._best_shared_manual_node(usage_counts) if allow_shared_manual else None
            if shared_node is not None:
                key = self._key(shared_node)
                usage_counts[key] = usage_counts.get(key, 0) + 1
                if self._assign(account, shared_node):
                    changed.add(account)
                elif current:
                    node_health = self._state["health"].get(key, {})
                    current["latency_ms"] = node_health.get("latency_ms")
                    current["route_checked_at"] = node_health.get("checked_at")
                    current["status"] = "healthy" if node_health.get("bad_streak", 0) == 0 else "degraded"
            else:
                if self._assign(account, None):
                    changed.add(account)

        self._save_state()
        return changed

    async def switch_account_to_alternate_node(self, account_name: str) -> bool:
        """Move to a healthy node only after confirming a distinct exit IP."""
        async with self._lock:
            # Never override an account's explicit per-account rule or global direct mode.
            if self._override_entry(account_name) is not None or self._secret.get("direct_mode"):
                return False
            current = self._state["assignments"].get(account_name)
            if not isinstance(current, dict) or current.get("mode") == "setup_required":
                return False
            old_key = current.get("key")
            old_generation = current.get("generation")
            runtime_generation = current.get("runtime_generation")
            node_ips = self._node_exit_ips()
            old_ip = current.get("exit_ip") or node_ips.get(old_key)
            occupied_keys = {
                entry["key"]
                for name, entry in self._state["assignments"].items()
                if name != account_name and isinstance(entry, dict) and entry.get("key")
            }
            used_ips = {ip for key in occupied_keys if (ip := node_ips.get(key))}
            candidates = [
                node for node in self._nodes()
                if self._key(node) != old_key
                and self._key(node) not in occupied_keys
                and self._probe_usable(self._key(node))
                and not self._geo_quarantined(self._key(node))
                and self._has_active_endpoint(self._key(node))
                and node_ips.get(self._key(node)) not in used_ips
            ]
            candidates.sort(
                key=lambda node: (
                    _SOURCE_PRIORITY.get(node.source, 9),
                    self._state["health"][self._key(node)].get("latency_ms") or 999999,
                )
            )
            old_port = self.runtime.port_for(old_key, runtime_generation) if old_key else None
            old_node = self._node_by_key(old_key) if old_key else None
        if not old_ip:
            if old_key and old_port is None and (old_node is None or old_node.direct_proxy is None):
                return False
            old_geo = await self._fetch_geo(
                old_key or "direct",
                old_port,
                runtime_generation,
                direct_proxy=old_node.direct_proxy if old_node else None,
            )
            old_ip = old_geo.get("ip")
        if not old_ip:
            return False

        for node in candidates:
            key = self._key(node)
            port = self.runtime.port_for(key)
            if port is None and node.direct_proxy is None:
                continue
            generation = self.runtime.active.number if (port is not None and self.runtime.active) else 0
            geo = await self._fetch_geo(key, port, generation, direct_proxy=node.direct_proxy)
            ip = geo.get("ip")
            if not ip or not geo.get("country") or ip == old_ip:
                continue
            async with self._lock:
                current = self._state["assignments"].get(account_name)
                if not isinstance(current, dict) or current.get("generation") != old_generation:
                    return False
                if port is not None and (
                    self.runtime.active is None
                    or self.runtime.active.number != generation
                    or self.runtime.port_for(key) != port
                ):
                    continue
                if not self._probe_usable(key) or self._geo_quarantined(key):
                    continue
                if key not in {self._key(item) for item in self._nodes()}:
                    continue
                occupied = {
                    entry.get("key") for name, entry in self._state["assignments"].items()
                    if name != account_name and isinstance(entry, dict)
                }
                used = {
                    occupied_ip for occupied_key in occupied
                    if occupied_key and (occupied_ip := self._node_exit_ips().get(occupied_key))
                }
                used.update(
                    entry.get("exit_ip") for name, entry in self._state["assignments"].items()
                    if name != account_name and isinstance(entry, dict) and entry.get("exit_ip")
                )
                if current.get("exit_ip") not in {None, old_ip} or key in occupied or ip in used:
                    continue
                if not self._assign(account_name, node):
                    return False
                assigned = self._state["assignments"][account_name]
                assigned.update({
                    "exit_ip": ip, "exit_country": geo["country"],
                    "exit_region": geo.get("region"), "exit_checked_at": _now(),
                    "exit_lookup_status": "verified",
                })
                self._save_state()
            await self._notify({account_name})
            return True
        return False

    def resolve_account_route(self, account_name: str) -> dict[str, Any] | None:
        override = self._override_entry(account_name)
        if override is not None:
            if override["mode"] == "direct":
                return None
            custom_node = self._override_node(account_name)
            if custom_node is None:
                raise CustomProxyUnavailable()
            key = self._key(custom_node)
            port = self.runtime.port_for(key)
            if port is not None:
                return {"scheme": "socks5", "hostname": "127.0.0.1", "port": port}
            if custom_node.direct_proxy is not None:
                return dict(custom_node.direct_proxy)
            raise CustomProxyUnavailable()

        if self._secret.get("direct_mode"):
            return None

        if not self._secret["ever_configured"]:
            raise RouteSetupRequired()
        entry = self._state["assignments"].get(account_name)
        if not entry:
            node = self._best_node(account_name)
            if node is None and self._secret.get("manual_allow_shared", True):
                usage_counts: dict[str, int] = {}
                for item in self._state["assignments"].values():
                    if isinstance(item, dict) and item.get("key"):
                        usage_counts[item["key"]] = usage_counts.get(item["key"], 0) + 1
                node = self._best_shared_manual_node(usage_counts)
            self._assign(account_name, node)
            self._save_state()
            entry = self._state["assignments"][account_name]
            self._schedule_geo_for_accounts({account_name})
        if entry["mode"] == "setup_required":
            raise RouteSetupRequired()
        key = entry.get("key")
        port = self.runtime.port_for(key, entry.get("runtime_generation")) if key else None
        if port is None and key:
            active_port = self.runtime.port_for(key)
            if active_port is not None and self.runtime.active is not None:
                entry["runtime_generation"] = self.runtime.active.number
                self._save_state()
                port = active_port
        if port is not None:
            return {"scheme": "socks5", "hostname": "127.0.0.1", "port": port}
        if key:
            node = self._node_by_key(key)
            if node is not None and node.direct_proxy is not None:
                return dict(node.direct_proxy)
            self._assign(account_name, None)
            self._save_state()
        return None

    def rename_account_route(self, old_name: str, new_name: str) -> None:
        """Move sticky state and per-account override with account inventory."""
        if old_name == new_name:
            return
        entry = self._state["assignments"].pop(old_name, None)
        if entry is not None:
            self._state["assignments"][new_name] = entry
            self._save_state()
        overrides = self._secret.get("account_overrides", {})
        override = overrides.pop(old_name, None)
        if override is not None:
            overrides[new_name] = override
            self._save_secret()

    def delete_account_route(self, account_name: str) -> None:
        if self._state["assignments"].pop(account_name, None) is not None:
            self._save_state()
        overrides = self._secret.get("account_overrides", {})
        if overrides.pop(account_name, None) is not None:
            self._save_secret()

    def account_route_status(self, account_name: str) -> dict[str, Any]:
        override = self._override_entry(account_name)
        custom_route_mode = override["mode"] if override else "auto"
        custom_proxy_configured = bool(override and override["mode"] == "proxy" and override.get("node"))
        custom_proxy_preview = override.get("preview") if custom_proxy_configured else None

        entry = self._state["assignments"].get(account_name)
        if not isinstance(entry, dict):
            if override is not None:
                default_mode = "direct" if override["mode"] == "direct" else "custom"
            elif self._secret.get("direct_mode") or self._secret["ever_configured"]:
                default_mode = "direct"
            else:
                default_mode = "setup_required"
            entry = _default_assignment(default_mode)
        key = entry.get("key")
        node = self._node_by_key(key) if key else None
        shared = bool(
            key
            and sum(
                1 for item in self._state["assignments"].values()
                if isinstance(item, dict) and item.get("key") == key
            ) > 1
        )
        return {
            "route_mode": entry.get("mode", "direct"),
            "route_status": entry.get("status", "pending"),
            "node_label": node.label if node else None,
            "latency_ms": entry.get("latency_ms"),
            "route_checked_at": entry.get("route_checked_at"),
            "exit_ip": entry.get("exit_ip"),
            "exit_country": entry.get("exit_country"),
            "exit_region": entry.get("exit_region"),
            "exit_checked_at": entry.get("exit_checked_at"),
            "exit_lookup_status": entry.get("exit_lookup_status", "pending"),
            "shared_node": shared,
            "custom_route_mode": custom_route_mode,
            "custom_proxy_configured": custom_proxy_configured,
            "custom_proxy_preview": custom_proxy_preview,
        }

    def _schedule_geo_for_accounts(self, accounts: set[str]) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._geo_pending.update(accounts)
        while len(self._geo_tasks) < min(6, len(self._geo_pending)):
            task = loop.create_task(self._drain_geo())
            self._geo_tasks.add(task)
            task.add_done_callback(self._geo_tasks.discard)

    async def _drain_geo(self) -> None:
        while self._geo_pending:
            account = self._geo_pending.pop()
            try:
                await self._verify_exit(account)
            except Exception as exc:
                logger.warning("账户出口 IP 检测失败（%s）", type(exc).__name__)

    async def refresh_account_exit(
        self, account: str, *, fresh_after: float | None = None,
    ) -> dict[str, Any]:
        """Refresh one account's exit IP without probing node health or Telegram."""
        await self._verify_exit(account, force=fresh_after is None, fresh_after=fresh_after)
        return self.account_route_status(account)

    async def _verify_exit(
        self, account: str, *, force: bool = False, fresh_after: float | None = None,
    ) -> None:
        entry = self._state["assignments"].get(account)
        if not entry or entry["mode"] == "setup_required":
            return
        key, generation = entry.get("key"), entry.get("generation")
        is_user_pinned = entry.get("mode") in ("custom", "manual")
        cache_key = key or "direct"
        cached = self._geo_cache.get(cache_key)
        if (
            not force
            and cached
            and (fresh_after is None or cached[0] >= fresh_after)
            and time.monotonic() - cached[0] < (
                GEO_TTL_SECONDS
                if cached[1].get("ip") and cached[1].get("country")
                else GEO_FAILURE_RETRY_SECONDS
            )
        ):
            geo = cached[1]
        else:
            port = self.runtime.port_for(key, entry.get("runtime_generation")) if key else None
            node = self._node_by_key(key) if key else None
            direct_proxy = node.direct_proxy if (node is not None and port is None) else None
            if key and port is None and direct_proxy is None:
                return
            inflight_key = f"{cache_key}:{entry.get('runtime_generation')}"
            task = self._geo_inflight.get(inflight_key)
            if task is None:
                task = asyncio.create_task(
                    self._fetch_geo(
                        cache_key, port, entry.get("runtime_generation"), direct_proxy=direct_proxy
                    )
                )
                self._geo_inflight[inflight_key] = task

                def release(completed: asyncio.Task[dict[str, str | None]]) -> None:
                    if self._geo_inflight.get(inflight_key) is completed:
                        self._geo_inflight.pop(inflight_key, None)

                task.add_done_callback(release)
            geo = await asyncio.shield(task)
        async with self._lock:
            current = self._state["assignments"].get(account)
            if current and current.get("key") == key and current.get("generation") == generation:
                verified = bool(geo["ip"] and geo["country"])
                current.update({
                    "exit_ip": geo["ip"],
                    "exit_country": geo["country"],
                    "exit_region": geo["region"],
                    "exit_checked_at": _now() if geo["ip"] else None,
                    "exit_lookup_status": "verified" if verified else "failed",
                })
                if key and not is_user_pinned:
                    health = self._state["health"].setdefault(key, {})
                    if verified:
                        health.pop("geo_failed_until", None)
                    else:
                        health["geo_failed_until"] = time.time() + GEO_FAILURE_RETRY_SECONDS
                self._save_state()
                duplicate = bool(
                    key
                    and not is_user_pinned
                    and geo["ip"]
                    and any(
                        name != account
                        and isinstance(other, dict)
                        and other.get("key")
                        and other.get("key") != key
                        and other.get("exit_ip") == geo["ip"]
                        for name, other in self._state["assignments"].items()
                    )
                )
                changed = self._reconcile() if (not is_user_pinned and (duplicate or (key and not verified))) else set()
            else:
                changed = set()
        await self._notify(changed)
        self._schedule_geo_for_accounts(changed)

    async def _fetch_geo(
        self,
        cache_key: str,
        port: int | None,
        runtime_generation: int | None,
        *,
        direct_proxy: dict[str, Any] | None = None,
    ) -> dict[str, str | None]:
        def current_route() -> bool:
            if cache_key == "direct" or direct_proxy is not None:
                return True
            return self.runtime.active is not None and self.runtime.active.number == runtime_generation

        if port is not None:
            proxy = f"socks5://127.0.0.1:{port}"
        elif direct_proxy is not None:
            proxy = _direct_proxy_url(direct_proxy)
        else:
            proxy = None
        geo = {"ip": None, "country": None, "region": None}
        try:
            async with httpx.AsyncClient(proxy=proxy, trust_env=False, timeout=5.0) as client:
                for endpoint in (GEO_ENDPOINT, GEO_FALLBACK_ENDPOINT):
                    try:
                        response = await client.get(endpoint)
                        response.raise_for_status()
                        body = response.json()
                        if not isinstance(body, dict) or body.get("success") is False or body.get("error"):
                            raise ValueError("invalid geo response")
                        address = str(body.get("ip") or "")
                        if not ipaddress.ip_address(address).is_global:
                            raise ValueError("invalid geo exit")
                        geo = {
                            "ip": address,
                            "country": str(body.get("country_name") or body.get("country") or "")[:80] or None,
                            "region": str(body.get("region") or "")[:80] or None,
                        }
                        if geo["country"]:
                            break
                    except (httpx.HTTPError, ValueError, TypeError, AttributeError):
                        continue
        except (httpx.HTTPError, ValueError, TypeError, ImportError):
            pass
        if current_route():
            if geo["ip"] is None or cache_key == "direct" or self._state["health"].get(cache_key, {}).get("healthy") is True:
                self._geo_cache[cache_key] = (time.monotonic(), geo)
        return geo


_route_service: AccountRouteService | None = None


def get_route_service() -> AccountRouteService:
    global _route_service
    directory = get_settings().resolve_base_dir() / "xray"
    if _route_service is None or _route_service.directory != directory:
        _route_service = AccountRouteService(directory)
    return _route_service


def resolve_account_route(account_name: str) -> dict[str, Any] | None:
    return get_route_service().resolve_account_route(account_name)


def account_route_status(account_name: str) -> dict[str, Any]:
    return get_route_service().account_route_status(account_name)


async def refresh_account_exit(
    account_name: str, *, fresh_after: float | None = None,
) -> dict[str, Any]:
    return await get_route_service().refresh_account_exit(account_name, fresh_after=fresh_after)


def rename_account_route(old_name: str, new_name: str) -> None:
    get_route_service().rename_account_route(old_name, new_name)


def delete_account_route(account_name: str) -> None:
    get_route_service().delete_account_route(account_name)
