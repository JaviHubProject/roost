"""Sesiones, CSRF, limitación de intentos y control de red del panel. Solo stdlib."""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import secrets
import threading
import time


def ip_allowed(ip: str, networks: list[str]) -> bool:
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
        addr = addr.ipv4_mapped
    return any(addr in ipaddress.ip_network(n, strict=False) for n in networks)


class Sessions:
    """Cookie firmada con HMAC-SHA256: base64(json{exp, nonce}).firma"""

    def __init__(self, secret: bytes, hours: int):
        self.secret = secret
        self.ttl = hours * 3600

    def _sign(self, data: bytes) -> str:
        return hmac.new(self.secret, data, hashlib.sha256).hexdigest()

    def issue(self, now: float | None = None) -> str:
        payload = json.dumps({"exp": int((now or time.time()) + self.ttl),
                              "n": secrets.token_hex(16)}).encode()
        b = base64.urlsafe_b64encode(payload).decode().rstrip("=")
        return f"{b}.{self._sign(b.encode())}"

    def verify(self, cookie: str | None, now: float | None = None) -> str | None:
        """Devuelve el nonce de la sesión si es válida."""
        if not cookie or cookie.count(".") != 1:
            return None
        b, sig = cookie.split(".")
        if not hmac.compare_digest(sig, self._sign(b.encode())):
            return None
        try:
            data = json.loads(base64.urlsafe_b64decode(b + "=" * (-len(b) % 4)))
        except ValueError:
            return None
        if not isinstance(data, dict) or data.get("exp", 0) < (now or time.time()):
            return None
        return data.get("n")

    def csrf(self, nonce: str) -> str:
        return self._sign(b"csrf:" + nonce.encode())

    def check_csrf(self, nonce: str, token: str | None) -> bool:
        return bool(token) and hmac.compare_digest(self.csrf(nonce), token)


class Throttle:
    """Tras `limit` fallos desde una IP, bloquea esa IP `lock_seconds`."""

    def __init__(self, limit: int = 5, lock_seconds: int = 300):
        self.limit, self.lock = limit, lock_seconds
        self.fails: dict[str, list[float]] = {}
        self.mu = threading.Lock()

    def blocked(self, ip: str, now: float | None = None) -> bool:
        now = now or time.time()
        with self.mu:
            recent = [t for t in self.fails.get(ip, []) if now - t < self.lock]
            self.fails[ip] = recent
            return len(recent) >= self.limit

    def fail(self, ip: str, now: float | None = None) -> None:
        with self.mu:
            self.fails.setdefault(ip, []).append(now or time.time())

    def reset(self, ip: str) -> None:
        with self.mu:
            self.fails.pop(ip, None)
