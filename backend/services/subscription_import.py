"""Bounded, credential-safe import of proxy subscriptions and direct proxies.

Only audited Xray outbound shapes (or direct SOCKS4/5/HTTP proxy dicts) are
produced here. A subscription never provides an arbitrary Xray config or local
listener.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import re
import ssl
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs, unquote, urljoin, urlsplit

import httpx
import yaml
from yaml.tokens import AliasToken, AnchorToken

MAX_DOCUMENT_BYTES = 4 * 1024 * 1024
MAX_NODES = 256
MAX_REDIRECTS = 5
SUBSCRIPTION_USER_AGENT = "clash-verge/v2.2.3"

# Xray-core v26 natively supported Shadowsocks ciphers (lowercase).
ALLOWED_SS_METHODS = frozenset({
    "aes-128-gcm",
    "aes-256-gcm",
    "chacha20-poly1305",
    "chacha20-ietf-poly1305",
    "xchacha20-poly1305",
    "xchacha20-ietf-poly1305",
    "2022-blake3-aes-128-gcm",
    "2022-blake3-aes-256-gcm",
    "2022-blake3-chacha20-poly1305",
    "none",
    "plain",
})

ALLOWED_VMESS_SECURITIES = frozenset({
    "auto",
    "aes-128-gcm",
    "chacha20-poly1305",
    "none",
    "zero",
})

_PROXIES_KEY_RE = re.compile(r"(?m)^\s*proxies\s*:")


class SubscriptionError(ValueError):
    """Safe public error. Never include a subscription URL or node credential."""


@dataclass(frozen=True)
class ImportedNode:
    node_id: str
    label: str
    source: str
    outbound: dict[str, Any]
    direct_proxy: dict[str, Any] | None = None


@dataclass(frozen=True)
class ImportResult:
    nodes: tuple[ImportedNode, ...]
    unsupported_count: int


def _safe_b64(value: str) -> bytes:
    compact = re.sub(r"\s+", "", value).replace("-", "+").replace("_", "/")
    if not compact or len(compact) > MAX_DOCUMENT_BYTES * 2 or not re.fullmatch(r"[A-Za-z0-9+/=]+", compact):
        raise SubscriptionError("SUBSCRIPTION_FORMAT_INVALID")
    try:
        return base64.b64decode(compact + "=" * (-len(compact) % 4), validate=True)
    except (ValueError, base64.binascii.Error):
        raise SubscriptionError("SUBSCRIPTION_FORMAT_INVALID") from None


def _truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    return str(value or "").strip().lower() in ("1", "true", "yes", "on")


def _safe_token(value: Any, *, max_len: int = 255) -> str:
    text = str(value or "").strip()
    if len(text) > max_len or any(ord(c) < 32 or ord(c) == 127 for c in text):
        raise SubscriptionError("NODE_INVALID")
    return text


def _host(value: Any) -> str:
    """Validate a proxy/node host (public, LAN, Docker internal, or loopback)."""
    host = str(value or "").strip()
    if (
        not host
        or len(host) > 253
        or any(ord(c) <= 32 or ord(c) == 127 or c in "/@\\" for c in host)
    ):
        raise SubscriptionError("NODE_INVALID")
    bare = host[1:-1] if host.startswith("[") and host.endswith("]") else host
    if not bare:
        raise SubscriptionError("NODE_INVALID")
    return bare


def _port(value: Any) -> int:
    try:
        port = int(value)
    except (TypeError, ValueError):
        raise SubscriptionError("NODE_INVALID") from None
    if not 1 <= port <= 65535:
        raise SubscriptionError("NODE_INVALID")
    return port


def _nonempty(value: Any, *, max_len: int = 1024) -> str:
    result = str(value or "")
    if not result or len(result) > max_len:
        raise SubscriptionError("NODE_INVALID")
    return result


def _parse_alpn(raw: Any) -> list[str]:
    if isinstance(raw, list):
        items = raw
    elif isinstance(raw, str):
        items = [part.strip() for part in raw.split(",") if part.strip()]
    else:
        return []
    return [_safe_token(item, max_len=32) for item in items[:5] if str(item or "").strip()]


def _normalize_path(raw: Any) -> str:
    path = _safe_token(raw or "/", max_len=1024)
    if not path:
        return "/"
    return path if path.startswith("/") else f"/{path}"


def _stream(network: str, security: str, fields: dict[str, Any]) -> dict[str, Any]:
    net = (network or "tcp").strip().lower()
    if net == "raw":
        net = "tcp"
    elif net == "splithttp":
        net = "xhttp"
    elif net == "http":
        net = "h2"

    sec = (security or "none").strip().lower()
    if sec in ("", "0", "false"):
        sec = "none"
    elif sec in ("xtls", "1", "true"):
        sec = "tls"

    if net not in ("tcp", "ws", "grpc", "httpupgrade", "xhttp", "h2") or sec not in ("none", "tls", "reality"):
        raise SubscriptionError("NODE_UNSUPPORTED")

    settings: dict[str, Any] = {"network": net}
    if net == "tcp":
        header_type = _safe_token(fields.get("headerType") or "", max_len=32).lower()
        if header_type == "http":
            req_path = _normalize_path(fields.get("path") or "/")
            req_host = _safe_token(fields.get("host") or "", max_len=253)
            header: dict[str, Any] = {
                "type": "http",
                "request": {"path": [req_path]},
            }
            if req_host:
                header["request"]["headers"] = {"Host": [h.strip() for h in req_host.split(",") if h.strip()]}
            settings["tcpSettings"] = {"header": header}
    elif net == "ws":
        path = _normalize_path(fields.get("path") or "/")
        ws_host = _safe_token(fields.get("host") or "", max_len=253)
        ws_settings: dict[str, Any] = {"path": path}
        if ws_host:
            ws_settings["headers"] = {"Host": ws_host}
            ws_settings["host"] = ws_host
        else:
            ws_settings["headers"] = {"Host": ""}
        settings["wsSettings"] = ws_settings
    elif net == "grpc":
        service = _safe_token(fields.get("serviceName") or "", max_len=255)
        grpc_settings: dict[str, Any] = {"serviceName": service}
        mode = _safe_token(fields.get("mode") or "", max_len=32).lower()
        if mode == "multi":
            grpc_settings["multiMode"] = True
        settings["grpcSettings"] = grpc_settings
    elif net == "httpupgrade":
        hu_settings: dict[str, Any] = {"path": _normalize_path(fields.get("path") or "/")}
        hu_host = _safe_token(fields.get("host") or "", max_len=253)
        if hu_host:
            hu_settings["host"] = hu_host
        settings["httpupgradeSettings"] = hu_settings
    elif net == "xhttp":
        xh_settings: dict[str, Any] = {"path": _normalize_path(fields.get("path") or "/")}
        xh_host = _safe_token(fields.get("host") or "", max_len=253)
        if xh_host:
            xh_settings["host"] = xh_host
        mode = _safe_token(fields.get("mode") or "", max_len=32)
        if mode:
            xh_settings["mode"] = mode
        settings["xhttpSettings"] = xh_settings
    elif net == "h2":
        raw_hosts = fields.get("host")
        if isinstance(raw_hosts, list):
            hosts = [_safe_token(h, max_len=253) for h in raw_hosts if str(h or "").strip()]
        else:
            host_str = _safe_token(raw_hosts or "", max_len=512)
            hosts = [h.strip() for h in host_str.split(",") if h.strip()]
        h2_settings: dict[str, Any] = {"path": _normalize_path(fields.get("path") or "/")}
        if hosts:
            h2_settings["host"] = hosts
        settings["httpSettings"] = h2_settings

    if sec == "tls":
        settings["security"] = "tls"
        tls_settings: dict[str, Any] = {
            "serverName": _safe_token(fields.get("serverName") or "", max_len=253),
            "allowInsecure": _truthy(fields.get("allowInsecure")),
        }
        alpn = _parse_alpn(fields.get("alpn"))
        if alpn:
            tls_settings["alpn"] = alpn
        fp = _safe_token(fields.get("fingerprint") or "", max_len=64)
        if fp:
            tls_settings["fingerprint"] = fp
        settings["tlsSettings"] = tls_settings
    elif sec == "reality":
        settings["security"] = "reality"
        reality_settings: dict[str, Any] = {
            "serverName": _safe_token(_nonempty(fields.get("serverName")), max_len=253),
            "fingerprint": _safe_token(fields.get("fingerprint") or "chrome", max_len=64),
            "publicKey": _safe_token(_nonempty(fields.get("publicKey")), max_len=256),
            "shortId": _safe_token(fields.get("shortId") or "", max_len=64),
        }
        spider_x = _safe_token(fields.get("spiderX") or "", max_len=256)
        if spider_x:
            reality_settings["spiderX"] = spider_x
        settings["realitySettings"] = reality_settings

    return settings


def _source_prefix(source: str) -> str:
    return {
        "primary": "主订阅",
        "fallback": "兜底订阅",
        "manual": "手动代理",
        "custom": "专属代理",
    }.get(source, "代理")


def _node(
    outbound: dict[str, Any],
    source: str,
    ordinal: int,
    *,
    direct_proxy: dict[str, Any] | None = None,
) -> ImportedNode:
    canonical = json.dumps(
        {"outbound": outbound, "direct_proxy": direct_proxy},
        sort_keys=True,
        separators=(",", ":"),
    )
    digest = hashlib.sha256(canonical.encode()).hexdigest()[:24]
    prefix = _source_prefix(source)
    label = prefix if source == "custom" else f"{prefix}节点 {ordinal}"
    return ImportedNode(digest, label, source, outbound, direct_proxy)


def _build_socks_or_http_node(
    scheme: str,
    address: str,
    port: int,
    username: str | None,
    password: str | None,
    source: str,
    ordinal: int,
    *,
    tls: bool = False,
    sni: str = "",
    allow_insecure: bool = False,
) -> ImportedNode:
    user = str(username) if username is not None and username != "" else None
    pwd = str(password) if password is not None and password != "" else None
    if user is not None and len(user) > 512:
        raise SubscriptionError("NODE_INVALID")
    if pwd is not None and len(pwd) > 512:
        raise SubscriptionError("NODE_INVALID")

    if scheme in ("socks4", "socks4a"):
        # Xray's socks outbound speaks SOCKS5; keep SOCKS4 as direct proxy
        # (both Pyrogram and TeleBox support SOCKS4 natively).
        direct: dict[str, Any] = {"scheme": "socks4", "hostname": address, "port": port}
        if user:
            direct["username"] = user
        if pwd:
            direct["password"] = pwd
        return _node({}, source, ordinal, direct_proxy=direct)

    server_entry: dict[str, Any] = {"address": address, "port": port}
    if user is not None or pwd is not None:
        server_entry["users"] = [{"user": user or "", "pass": pwd or ""}]

    if scheme in ("socks", "socks5", "socks5h"):
        outbound: dict[str, Any] = {"protocol": "socks", "settings": {"servers": [server_entry]}}
        if tls:
            outbound["streamSettings"] = _stream(
                "tcp",
                "tls",
                {"serverName": sni or address, "allowInsecure": allow_insecure},
            )
            return _node(outbound, source, ordinal, direct_proxy=None)
        direct = {"scheme": "socks5", "hostname": address, "port": port}
        if user:
            direct["username"] = user
        if pwd:
            direct["password"] = pwd
        return _node(outbound, source, ordinal, direct_proxy=direct)

    if scheme in ("http", "https"):
        use_tls = tls or scheme == "https"
        outbound = {"protocol": "http", "settings": {"servers": [server_entry]}}
        if use_tls:
            outbound["streamSettings"] = _stream(
                "tcp",
                "tls",
                {"serverName": sni or address, "allowInsecure": allow_insecure},
            )
            return _node(outbound, source, ordinal, direct_proxy=None)
        direct = {"scheme": "http", "hostname": address, "port": port}
        if user:
            direct["username"] = user
        if pwd:
            direct["password"] = pwd
        return _node(outbound, source, ordinal, direct_proxy=direct)

    raise SubscriptionError("NODE_UNSUPPORTED")


def _parse_shorthand_proxy(line: str, source: str, ordinal: int) -> ImportedNode:
    """Parse bare host:port, host:port:user:pass, or user:pass@host:port lines."""
    raw = line.strip()
    if not raw or any(ord(c) <= 32 or ord(c) == 127 for c in raw):
        raise SubscriptionError("NODE_INVALID")
    if "@" in raw:
        return _from_uri(f"socks5://{raw}", source, ordinal)
    if raw.startswith("["):
        # IPv6 shorthand: [::1]:1080 or [::1]:1080:user:pass
        end_bracket = raw.find("]")
        if end_bracket <= 1 or end_bracket + 1 >= len(raw) or raw[end_bracket + 1] != ":":
            raise SubscriptionError("NODE_INVALID")
        host = _host(raw[1:end_bracket])
        rest = raw[end_bracket + 2:].split(":")
        if len(rest) == 1:
            return _build_socks_or_http_node("socks5", host, _port(rest[0]), None, None, source, ordinal)
        if len(rest) == 3:
            return _build_socks_or_http_node("socks5", host, _port(rest[0]), rest[1], rest[2], source, ordinal)
        raise SubscriptionError("NODE_INVALID")
    parts = raw.split(":")
    if len(parts) == 2:
        return _build_socks_or_http_node("socks5", _host(parts[0]), _port(parts[1]), None, None, source, ordinal)
    if len(parts) == 4:
        return _build_socks_or_http_node(
            "socks5", _host(parts[0]), _port(parts[1]), parts[2], parts[3], source, ordinal
        )
    raise SubscriptionError("NODE_INVALID")


def _from_ss_uri(line: str, source: str, ordinal: int) -> ImportedNode:
    body = line.strip()[5:]
    body, _, _fragment = body.partition("#")
    authority, _, raw_query = body.partition("?")
    q = parse_qs(raw_query, keep_blank_values=True)
    plugin_val = (q.get("plugin") or [""])[0].strip()
    if plugin_val:
        raise SubscriptionError("NODE_UNSUPPORTED")

    if "@" not in authority:
        authority = _safe_b64(unquote(authority)).decode("utf-8")
    auth, separator, endpoint = authority.rpartition("@")
    if not separator or not endpoint:
        raise SubscriptionError("NODE_INVALID")
    decoded_auth = unquote(auth)
    if ":" not in decoded_auth:
        decoded_auth = _safe_b64(decoded_auth).decode("utf-8")
    method, separator, password = decoded_auth.partition(":")
    method = method.strip().lower()
    if not separator or method not in ALLOWED_SS_METHODS:
        raise SubscriptionError("NODE_UNSUPPORTED")
    target = urlsplit(f"ss://{endpoint}")
    outbound = {
        "protocol": "shadowsocks",
        "settings": {
            "servers": [{
                "address": _host(target.hostname),
                "port": _port(target.port),
                "method": method,
                "password": _nonempty(password),
            }]
        },
    }
    return _node(outbound, source, ordinal)


def _from_socks_uri(parsed, source: str, ordinal: int) -> ImportedNode:
    scheme = parsed.scheme.lower()
    q = parse_qs(parsed.query, keep_blank_values=True)

    def first(key: str, default: str = "") -> str:
        return q.get(key, [default])[0]

    # Support Shadowrocket/v2rayN base64 socks://BASE64(user:pass@host:port)
    # and socks://BASE64(user:pass)@host:port forms.
    if parsed.port is None and scheme == "socks":
        raw_authority = (parsed.netloc + parsed.path).strip("/")
        if raw_authority and "@" not in raw_authority:
            decoded = _safe_b64(unquote(raw_authority)).decode("utf-8")
            parsed = urlsplit(f"socks5://{decoded}")
            scheme = "socks5"

    address, port = _host(parsed.hostname), _port(parsed.port)
    username = unquote(parsed.username) if parsed.username is not None else None
    password = unquote(parsed.password) if parsed.password is not None else None
    if username and password is None and "@" in parsed.netloc and ":" not in parsed.netloc.rpartition("@")[0]:
        try:
            decoded_auth = _safe_b64(username).decode("utf-8")
            if ":" in decoded_auth:
                username, password = decoded_auth.split(":", 1)
        except (SubscriptionError, UnicodeDecodeError):
            pass

    use_tls = _truthy(first("tls")) or first("security").lower() == "tls"
    allow_insecure = _truthy(first("allowInsecure") or first("insecure") or first("skip-cert-verify"))
    return _build_socks_or_http_node(
        scheme,
        address,
        port,
        username,
        password,
        source,
        ordinal,
        tls=use_tls,
        sni=first("sni") or first("peer") or address,
        allow_insecure=allow_insecure,
    )


def _from_uri(line: str, source: str, ordinal: int, *, allow_shorthand: bool = False) -> ImportedNode:
    stripped = line.strip()
    if "://" not in stripped:
        if allow_shorthand:
            return _parse_shorthand_proxy(stripped, source, ordinal)
        raise SubscriptionError("NODE_UNSUPPORTED")

    head_no_frag = stripped.partition("#")[0]
    if any(ord(c) <= 32 or ord(c) == 127 or c in '<>"\'' for c in head_no_frag):
        raise SubscriptionError("NODE_INVALID")

    parsed = urlsplit(stripped)
    protocol = parsed.scheme.lower()

    # Telegram native proxy links: tg://socks?... or https://t.me/socks?...
    if (protocol == "tg" and (parsed.hostname or "").lower() == "socks") or (
        protocol in ("http", "https")
        and (parsed.hostname or "").lower() in ("t.me", "telegram.me")
        and parsed.path.rstrip("/").lower() == "/socks"
    ):
        q = parse_qs(parsed.query, keep_blank_values=True)
        server = (q.get("server") or [""])[0]
        port = (q.get("port") or [""])[0]
        user = (q.get("user") or [None])[0]
        pwd = (q.get("pass") or [None])[0]
        return _build_socks_or_http_node(
            "socks5", _host(server), _port(port), user, pwd, source, ordinal
        )

    if protocol in ("socks", "socks5", "socks5h", "socks4", "socks4a"):
        return _from_socks_uri(parsed, source, ordinal)

    if protocol in ("http", "https"):
        # Require explicit port and root/empty path so ordinary web or subscription
        # URLs are never misparsed as HTTP/HTTPS proxy nodes.
        if parsed.port is None or parsed.path not in ("", "/"):
            raise SubscriptionError("NODE_UNSUPPORTED")
        q = parse_qs(parsed.query, keep_blank_values=True)

        def first(key: str, default: str = "") -> str:
            return q.get(key, [default])[0]

        address = _host(parsed.hostname)
        port = _port(parsed.port)
        username = unquote(parsed.username) if parsed.username is not None else None
        password = unquote(parsed.password) if parsed.password is not None else None
        allow_insecure = _truthy(first("allowInsecure") or first("insecure") or first("skip-cert-verify"))
        return _build_socks_or_http_node(
            protocol,
            address,
            port,
            username,
            password,
            source,
            ordinal,
            tls=protocol == "https",
            sni=first("sni") or first("peer") or address,
            allow_insecure=allow_insecure,
        )

    if protocol == "ss":
        return _from_ss_uri(stripped, source, ordinal)

    if protocol == "vmess":
        payload = json.loads(_safe_b64(parsed.netloc + parsed.path))
        if not isinstance(payload, dict):
            raise SubscriptionError("NODE_INVALID")
        address, port = _host(payload.get("add")), _port(payload.get("port"))
        # Tolerate legacy non-zero aid fields while emitting AEAD-compatible 0.
        try:
            aid = int(payload.get("aid") or 0)
        except (TypeError, ValueError):
            aid = 0
        if aid < 0:
            raise SubscriptionError("NODE_INVALID")
        scy = str(payload.get("scy") or "auto").strip().lower() or "auto"
        if scy not in ALLOWED_VMESS_SECURITIES:
            scy = "auto"
        user = {"id": _nonempty(payload.get("id")), "alterId": 0, "security": scy}
        network = str(payload.get("net") or "tcp").strip().lower()
        raw_tls = str(payload.get("tls") or "").strip().lower()
        security = "reality" if raw_tls == "reality" else "tls" if raw_tls in ("tls", "1", "true", "xtls") else "none"
        allow_insecure = _truthy(
            payload.get("allowInsecure")
            if payload.get("allowInsecure") is not None
            else payload.get("insecure")
            if payload.get("insecure") is not None
            else payload.get("skip-cert-verify")
        )
        fields = {
            "path": payload.get("path"),
            "host": payload.get("host"),
            "headerType": payload.get("type"),
            "serviceName": payload.get("path") if network == "grpc" else payload.get("serviceName"),
            "mode": payload.get("type") if network in ("grpc", "xhttp", "splithttp") else None,
            "serverName": payload.get("sni") or payload.get("host") or address,
            "alpn": payload.get("alpn"),
            "fingerprint": payload.get("fp"),
            "allowInsecure": allow_insecure,
        }
        outbound = {
            "protocol": "vmess",
            "settings": {"vnext": [{"address": address, "port": port, "users": [user]}]},
            "streamSettings": _stream(network, security, fields),
        }
        return _node(outbound, source, ordinal)

    if protocol in ("hysteria2", "hy2"):
        address = _host(parsed.hostname)
        port = _port(parsed.port if parsed.port is not None else 443)
        q = parse_qs(parsed.query, keep_blank_values=True)

        def first(key: str, default: str = "") -> str:
            return q.get(key, [default])[0]

        if first("obfs").strip():
            raise SubscriptionError("NODE_UNSUPPORTED")
        user_part = unquote(parsed.username or "")
        pass_part = unquote(parsed.password or "") if parsed.password is not None else None
        auth = f"{user_part}:{pass_part}" if pass_part is not None else user_part
        sni = _safe_token(first("sni") or first("peer") or address, max_len=253)
        allow_insecure = _truthy(first("insecure") or first("allowInsecure") or first("skip-cert-verify"))
        alpn = _parse_alpn(first("alpn")) or ["h3"]
        outbound = {
            "protocol": "hysteria",
            "settings": {"version": 2, "address": address, "port": port},
            "streamSettings": {
                "network": "hysteria",
                "security": "tls",
                "tlsSettings": {
                    "serverName": sni,
                    "alpn": alpn,
                    "allowInsecure": allow_insecure,
                },
                "hysteriaSettings": {
                    "version": 2,
                    "auth": _nonempty(auth),
                },
            },
        }
        return _node(outbound, source, ordinal)

    if protocol in ("vless", "trojan"):
        address, port = _host(parsed.hostname), _port(parsed.port)
        q = parse_qs(parsed.query, keep_blank_values=True)

        def first(key: str, default: str = "") -> str:
            return q.get(key, [default])[0]

        network = (first("type") or "tcp").strip().lower()
        default_sec = "tls" if protocol == "trojan" else "none"
        security = (first("security") or default_sec).strip().lower()
        allow_insecure = _truthy(first("allowInsecure") or first("insecure") or first("skip-cert-verify"))
        fields = {
            "path": first("path", "/"),
            "host": first("host"),
            "headerType": first("headerType"),
            "serviceName": first("serviceName"),
            "mode": first("mode"),
            "serverName": first("sni") or first("peer") or first("host") or address,
            "publicKey": first("pbk"),
            "shortId": first("sid"),
            "fingerprint": first("fp", "chrome" if security == "reality" else ""),
            "spiderX": first("spx"),
            "alpn": first("alpn"),
            "allowInsecure": allow_insecure,
        }
        if protocol == "vless":
            encryption = _safe_token(first("encryption") or "none", max_len=512) or "none"
            user: dict[str, Any] = {"id": _nonempty(unquote(parsed.username or "")), "encryption": encryption}
            flow = first("flow").strip()
            if flow:
                user["flow"] = _safe_token(flow, max_len=64)
            outbound = {
                "protocol": "vless",
                "settings": {"vnext": [{"address": address, "port": port, "users": [user]}]},
                "streamSettings": _stream(network, security, fields),
            }
        else:
            outbound = {
                "protocol": "trojan",
                "settings": {"servers": [{"address": address, "port": port, "password": _nonempty(unquote(parsed.username or ""))}]},
                "streamSettings": _stream(network, security, fields),
            }
        return _node(outbound, source, ordinal)

    raise SubscriptionError("NODE_UNSUPPORTED")


def _from_clash(item: dict[str, Any], source: str, ordinal: int) -> ImportedNode:
    kind = str(item.get("type") or "").strip().lower()
    address, port = _host(item.get("server")), _port(item.get("port"))
    allow_insecure = _truthy(
        item.get("skip-cert-verify")
        if item.get("skip-cert-verify") is not None
        else item.get("allow-insecure")
    )

    if kind in ("socks5", "socks", "socks4", "http", "https"):
        scheme = "socks5" if kind in ("socks5", "socks") else kind
        use_tls = kind == "https" or _truthy(item.get("tls"))
        sni = str(item.get("sni") or item.get("servername") or address)
        return _build_socks_or_http_node(
            scheme,
            address,
            port,
            item.get("username"),
            item.get("password"),
            source,
            ordinal,
            tls=use_tls,
            sni=sni,
            allow_insecure=allow_insecure,
        )

    if kind == "hysteria2":
        if str(item.get("obfs") or "").strip():
            raise SubscriptionError("NODE_UNSUPPORTED")
        sni = _safe_token(item.get("sni") or item.get("servername") or address, max_len=253)
        alpn = _parse_alpn(item.get("alpn")) or ["h3"]
        outbound = {
            "protocol": "hysteria",
            "settings": {"version": 2, "address": address, "port": port},
            "streamSettings": {
                "network": "hysteria",
                "security": "tls",
                "tlsSettings": {
                    "serverName": sni,
                    "alpn": alpn,
                    "allowInsecure": allow_insecure,
                },
                "hysteriaSettings": {
                    "version": 2,
                    "auth": _nonempty(item.get("password")),
                },
            },
        }
        return _node(outbound, source, ordinal)

    network = str(item.get("network") or "tcp").strip().lower()
    # Clash spec: Trojan uses TLS by default unless explicitly set to false.
    tls = True if (kind == "trojan" and item.get("tls") is None) else _truthy(item.get("tls"))
    reality = item.get("reality-opts") or {}
    ws = item.get("ws-opts") or {}
    grpc = item.get("grpc-opts") or {}
    h2 = item.get("h2-opts") or {}
    http_opts = item.get("http-opts") or {}
    xhttp = item.get("xhttp-opts") or {}
    if not all(isinstance(opt, dict) for opt in (ws, grpc, reality, h2, http_opts, xhttp)):
        raise SubscriptionError("NODE_INVALID")
    security = "reality" if reality else "tls" if tls else "none"

    ws_headers = ws.get("headers") or {}
    ws_host = ws_headers.get("Host") or ws_headers.get("host") if isinstance(ws_headers, dict) else ""
    http_path = http_opts.get("path")
    if isinstance(http_path, list):
        http_path = http_path[0] if http_path else "/"
    http_headers = http_opts.get("headers") or {}
    http_host = http_headers.get("Host") or http_headers.get("host") if isinstance(http_headers, dict) else ""
    if isinstance(http_host, list):
        http_host = ",".join(str(x) for x in http_host if x)

    path = ws.get("path") or xhttp.get("path") or h2.get("path") or http_path or "/"
    host = ws_host or xhttp.get("host") or h2.get("host") or http_host or ""
    fields = {
        "path": path,
        "host": host,
        "serviceName": grpc.get("grpc-service-name"),
        "mode": xhttp.get("mode"),
        "serverName": item.get("servername") or item.get("sni") or address,
        "publicKey": reality.get("public-key"),
        "shortId": reality.get("short-id"),
        "fingerprint": item.get("client-fingerprint") or ("chrome" if security == "reality" else ""),
        "alpn": item.get("alpn"),
        "allowInsecure": allow_insecure,
    }
    if kind in ("vless", "vmess"):
        user: dict[str, Any] = {"id": _nonempty(item.get("uuid"))}
        if kind == "vless":
            user["encryption"] = _safe_token(item.get("encryption") or "none", max_len=512) or "none"
            if item.get("flow"):
                user["flow"] = _safe_token(item["flow"], max_len=64)
        else:
            try:
                aid = int(item.get("alterId") or 0)
            except (TypeError, ValueError):
                aid = 0
            if aid < 0:
                raise SubscriptionError("NODE_INVALID")
            cipher = str(item.get("cipher") or "auto").strip().lower() or "auto"
            if cipher not in ALLOWED_VMESS_SECURITIES:
                cipher = "auto"
            user.update({"alterId": 0, "security": cipher})
        outbound = {
            "protocol": kind,
            "settings": {"vnext": [{"address": address, "port": port, "users": [user]}]},
            "streamSettings": _stream(network, security, fields),
        }
    elif kind == "trojan":
        outbound = {
            "protocol": "trojan",
            "settings": {"servers": [{"address": address, "port": port, "password": _nonempty(item.get("password"))}]},
            "streamSettings": _stream(network, security, fields),
        }
    elif kind == "ss":
        if str(item.get("plugin") or "").strip():
            raise SubscriptionError("NODE_UNSUPPORTED")
        method = str(item.get("cipher") or "").strip().lower()
        if method not in ALLOWED_SS_METHODS:
            raise SubscriptionError("NODE_UNSUPPORTED")
        outbound = {
            "protocol": "shadowsocks",
            "settings": {"servers": [{"address": address, "port": port, "method": method, "password": _nonempty(item.get("password"))}]},
        }
        if network != "tcp" or security != "none":
            outbound["streamSettings"] = _stream(network, security, fields)
    else:
        raise SubscriptionError("NODE_UNSUPPORTED")
    return _node(outbound, source, ordinal)


def _try_parse_clash_yaml(value: str) -> list[Any] | None:
    if not (_PROXIES_KEY_RE.search(value) or value.startswith(("---", "{"))):
        return None
    try:
        if any(isinstance(token, (AliasToken, AnchorToken)) for token in yaml.scan(value)):
            raise SubscriptionError("SUBSCRIPTION_FORMAT_INVALID")
        parsed = yaml.safe_load(value)
    except yaml.YAMLError:
        return None
    if isinstance(parsed, dict) and isinstance(parsed.get("proxies"), list):
        return parsed["proxies"]
    if isinstance(parsed, list) and all(isinstance(x, dict) for x in parsed):
        return parsed
    return None


def _looks_like_shorthand_line(line: str) -> bool:
    if "@" in line or ":" in line:
        return not any(c.isspace() for c in line)
    return False


def _extract_document_items(value: str, *, allow_shorthand: bool = False) -> tuple[bool, list[Any]]:
    clash_items = _try_parse_clash_yaml(value)
    if clash_items is not None:
        return True, clash_items

    lines = [
        part.strip()
        for part in value.splitlines()
        if part.strip() and not part.strip().startswith("#")
    ]
    if not lines:
        return False, []

    if any("://" in line for line in lines):
        return False, lines

    if allow_shorthand and any(_looks_like_shorthand_line(line) for line in lines):
        return False, lines

    # Otherwise attempt Base64 decode (may wrap either a URI list or Clash YAML).
    try:
        decoded = _safe_b64(value).decode("utf-8-sig").strip()
    except (UnicodeDecodeError, SubscriptionError):
        raise SubscriptionError("SUBSCRIPTION_FORMAT_INVALID") from None

    decoded_clash = _try_parse_clash_yaml(decoded)
    if decoded_clash is not None:
        return True, decoded_clash

    decoded_lines = [
        part.strip()
        for part in decoded.splitlines()
        if part.strip() and not part.strip().startswith("#")
    ]
    return False, decoded_lines


def parse_subscription(document: bytes, source: str, *, allow_shorthand: bool = False) -> ImportResult:
    if len(document) > MAX_DOCUMENT_BYTES:
        raise SubscriptionError("SUBSCRIPTION_TOO_LARGE")
    try:
        value = document.decode("utf-8-sig").strip()
    except UnicodeDecodeError:
        raise SubscriptionError("SUBSCRIPTION_FORMAT_INVALID") from None
    if not value:
        raise SubscriptionError("SUBSCRIPTION_EMPTY")

    clash, items = _extract_document_items(value, allow_shorthand=allow_shorthand)

    nodes: list[ImportedNode] = []
    seen: set[str] = set()
    unsupported = 0
    for ordinal, item in enumerate(items, 1):
        if len(nodes) >= MAX_NODES:
            break
        try:
            node = (
                _from_clash(item, source, ordinal)
                if clash and isinstance(item, dict)
                else _from_uri(item, source, ordinal, allow_shorthand=allow_shorthand)
                if isinstance(item, str)
                else None
            )
        except (SubscriptionError, ValueError, TypeError, KeyError, json.JSONDecodeError):
            node = None
        if node is None:
            unsupported += 1
        elif node.node_id not in seen:
            seen.add(node.node_id)
            nodes.append(node)
    return ImportResult(tuple(nodes), unsupported)


def parse_direct_proxies(text: str, source: str = "manual") -> ImportResult:
    """Parse user-pasted direct proxies (HTTP/SOCKS/shorthand/URI/Clash/Base64)."""
    return parse_subscription(text.encode("utf-8"), source, allow_shorthand=True)


def _format_proxy_preview(node: ImportedNode) -> str:
    """Build a credential-free host/port preview for display in account settings."""
    if node.direct_proxy:
        scheme = node.direct_proxy.get("scheme", "socks5")
        host = node.direct_proxy.get("hostname", "")
        port = node.direct_proxy.get("port", "")
        has_auth = bool(node.direct_proxy.get("username") or node.direct_proxy.get("password"))
        host_fmt = f"[{host}]" if ":" in str(host) else str(host)
        return f"{scheme}://{'***@' if has_auth else ''}{host_fmt}:{port}"

    outbound = node.outbound
    proto = str(outbound.get("protocol") or "proxy").lower()
    settings = outbound.get("settings") or {}
    stream = outbound.get("streamSettings") or {}
    if proto == "http" and stream.get("security") == "tls":
        proto = "https"
    elif proto == "shadowsocks":
        proto = "ss"
    elif proto == "hysteria":
        proto = "hy2"

    host = ""
    port = ""
    has_auth = False
    if "servers" in settings and settings["servers"]:
        srv = settings["servers"][0]
        host = str(srv.get("address") or "")
        port = str(srv.get("port") or "")
        has_auth = bool(srv.get("users"))
    elif "vnext" in settings and settings["vnext"]:
        srv = settings["vnext"][0]
        host = str(srv.get("address") or "")
        port = str(srv.get("port") or "")
    elif "address" in settings:
        host = str(settings.get("address") or "")
        port = str(settings.get("port") or "")

    host_fmt = f"[{host}]" if ":" in host else host
    return f"{proto}://{'***@' if has_auth else ''}{host_fmt}:{port}"


def parse_single_proxy_entry(raw: str) -> tuple[ImportedNode, str]:
    """Parse a single per-account proxy/node line and return (node, safe_preview)."""
    cleaned = str(raw or "").strip()
    if not cleaned or "\n" in cleaned or "\r" in cleaned:
        raise SubscriptionError("INVALID_ACCOUNT_PROXY")
    try:
        node = _from_uri(cleaned, "custom", 1, allow_shorthand=True)
    except (SubscriptionError, ValueError, TypeError, KeyError, json.JSONDecodeError):
        raise SubscriptionError("INVALID_ACCOUNT_PROXY") from None
    return node, _format_proxy_preview(node)


def validate_subscription_url(url: str) -> str:
    """Validate HTTP/HTTPS subscription URL with arbitrary port and host."""
    cleaned = str(url or "").strip()
    try:
        parsed = urlsplit(cleaned)
        hostname = parsed.hostname
        port = parsed.port
    except ValueError:
        raise SubscriptionError("SUBSCRIPTION_URL_INVALID") from None
    if parsed.scheme.lower() not in ("http", "https") or not hostname:
        raise SubscriptionError("SUBSCRIPTION_URL_INVALID")
    if port is not None and not (1 <= port <= 65535):
        raise SubscriptionError("SUBSCRIPTION_URL_INVALID")
    if len(cleaned) > 4096 or any(ord(char) <= 32 or ord(char) >= 127 for char in cleaned):
        raise SubscriptionError("SUBSCRIPTION_URL_INVALID")
    return cleaned


async def _validate_public_url(url: str) -> list[tuple[int, str]]:
    """Backward-compatible async validator; allows HTTP/HTTPS, custom ports, and local/LAN hosts."""
    cleaned = validate_subscription_url(url)
    parsed = urlsplit(cleaned)
    assert parsed.hostname is not None
    return [(0, parsed.hostname)]


def _is_cert_verify_error(exc: BaseException) -> bool:
    cur: BaseException | None = exc
    seen: set[int] = set()
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, ssl.SSLCertVerificationError):
            return True
        if isinstance(cur, ssl.SSLError) and "CERTIFICATE_VERIFY_FAILED" in str(cur):
            return True
        cur = cur.__cause__ or cur.__context__
    return False


async def _http_get_once(url: str, *, verify: bool) -> tuple[int, dict[str, str], bytes]:
    headers = {
        "User-Agent": SUBSCRIPTION_USER_AGENT,
        "Accept": "text/plain, application/yaml, application/x-yaml, */*",
    }
    async with httpx.AsyncClient(
        verify=verify,
        follow_redirects=False,
        trust_env=False,
        timeout=httpx.Timeout(connect=8.0, read=15.0, write=8.0, pool=8.0),
    ) as client:
        async with client.stream("GET", url, headers=headers) as response:
            status = response.status_code
            resp_headers = {k.lower(): v for k, v in response.headers.items()}
            if status in (301, 302, 303, 307, 308):
                return status, resp_headers, b""
            if status != 200:
                raise SubscriptionError("SUBSCRIPTION_FETCH_FAILED")
            body = bytearray()
            async for chunk in response.aiter_bytes(65536):
                body.extend(chunk)
                if len(body) > MAX_DOCUMENT_BYTES:
                    raise SubscriptionError("SUBSCRIPTION_TOO_LARGE")
            return status, resp_headers, bytes(body)


async def _request_url(url: str) -> tuple[int, dict[str, str], bytes]:
    """Fetch one HTTP/HTTPS hop; retry without cert verification on self-signed TLS."""
    try:
        return await _http_get_once(url, verify=True)
    except httpx.ConnectError as exc:
        if _is_cert_verify_error(exc):
            return await _http_get_once(url, verify=False)
        raise


async def fetch_subscription(url: str) -> bytes:
    """Fetch HTTP/HTTPS subscription with redirect and size bounds; safe fixed error codes."""
    current = url
    try:
        for _ in range(MAX_REDIRECTS + 1):
            await _validate_public_url(current)
            status, headers, body = await asyncio.wait_for(_request_url(current), timeout=25)
            if status in (301, 302, 303, 307, 308):
                target = headers.get("location")
                if not target:
                    raise SubscriptionError("SUBSCRIPTION_REDIRECT_INVALID")
                current = urljoin(current, target)
                continue
            return body
    except SubscriptionError:
        raise
    except (httpx.HTTPError, OSError, asyncio.TimeoutError, UnicodeError, ValueError):
        raise SubscriptionError("SUBSCRIPTION_FETCH_FAILED") from None
    raise SubscriptionError("SUBSCRIPTION_REDIRECT_LIMIT")
