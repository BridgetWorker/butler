"""Connectivity probe: both api.anthropic.com and discord.com must accept a TCP connection."""
from __future__ import annotations

import socket

DEFAULT_HOSTS = (('api.anthropic.com', 443), ('discord.com', 443))


def online(hosts=DEFAULT_HOSTS, timeout: float = 5, connect=socket.create_connection) -> bool:
    for host, port in hosts:
        try:
            conn = connect((host, port), timeout)
        except (OSError, ValueError):
            return False
        try:
            conn.close()
        except Exception:
            pass
    return True
