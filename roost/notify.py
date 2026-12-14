"""Envío de avisos a ntfy (https://ntfy.sh o un servidor propio)."""

from __future__ import annotations

import json
import re
import urllib.request

TOPIC_RE = re.compile(r"^[-_A-Za-z0-9]{1,64}$")
PRIORITIES = {"min": 1, "low": 2, "default": 3, "high": 4, "urgent": 5}


class NotifyError(Exception):
    pass


def validate_topic(topic: str) -> None:
    if not TOPIC_RE.match(topic or ""):
        raise NotifyError("El tema de ntfy solo admite letras, números, - y _ (máx. 64)")


def build_payload(topic: str, title: str, message: str, priority: str = "default",
                  tags: list[str] | None = None) -> dict:
    validate_topic(topic)
    return {
        "topic": topic,
        "title": title[:200],
        "message": message[:4000],
        "priority": PRIORITIES.get(priority, 3),
        "tags": tags or [],
    }


def publish(server: str, topic: str, title: str, message: str, priority: str = "default",
            tags: list[str] | None = None, token: str | None = None, timeout: int = 20) -> None:
    payload = build_payload(topic, title, message, priority, tags)
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(server.rstrip("/") + "/", data=json.dumps(payload).encode(),
                                 headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            if r.status >= 300:
                raise NotifyError(f"ntfy respondió {r.status}")
    except OSError as e:
        raise NotifyError(f"No se pudo contactar con ntfy: {e}") from e
