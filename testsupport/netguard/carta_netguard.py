"""Test-only network guard (#186): refuse every connection a test should not make.

Installed in the pytest process by the root ``conftest.py``, and in every Python
subprocess a test starts through ``sitecustomize.py`` in this directory (the
conftest puts the directory on ``PYTHONPATH`` and sets ``CARTA_TEST_NETGUARD=1``).

Refused, with a ``ConnectionRefusedError`` that names the guard:
  * any host that is not loopback (pypi.org, a LAN Qdrant, ``*.invalid``), and
  * loopback on the Qdrant and Ollama ports, so a developer's running services
    are never read or written by a test.

Other loopback ports and Unix sockets stay open: tests run their own local
servers. ``ConnectionRefusedError`` is what code sees when a service is down, so
product code takes its ordinary "backend unreachable" path at once rather than
waiting out a timeout. Name resolution of non-loopback hosts fails the same way
(``socket.gaierror``), so there is no DNS round trip either.

Not shipped: this directory is outside the ``carta`` package.
"""
from __future__ import annotations

import ipaddress
import socket

ENV_FLAG = "CARTA_TEST_NETGUARD"
# Qdrant REST + gRPC, Ollama.
BLOCKED_LOOPBACK_PORTS = frozenset({6333, 6334, 11434})
_LOOPBACK_NAMES = frozenset({"localhost", "localhost.localdomain", "ip6-localhost"})

_installed = False
_orig_connect = socket.socket.connect
_orig_connect_ex = socket.socket.connect_ex
_orig_getaddrinfo = socket.getaddrinfo


class BlockedNetworkError(ConnectionRefusedError):
    """A test tried to reach a real network service."""


def _is_loopback(host) -> bool:
    if host is None:
        return True
    if isinstance(host, bytes):
        host = host.decode("ascii", "replace")
    host = str(host).strip("[]").lower()
    if host in _LOOPBACK_NAMES or host == "":
        return True
    try:
        return ipaddress.ip_address(host.split("%", 1)[0]).is_loopback
    except ValueError:
        return False


def _is_ip_literal(host) -> bool:
    if isinstance(host, bytes):
        host = host.decode("ascii", "replace")
    try:
        ipaddress.ip_address(str(host).strip("[]").split("%", 1)[0])
        return True
    except ValueError:
        return False


def check_address(family, address) -> None:
    """Raise BlockedNetworkError when a connect to ``address`` is not allowed."""
    if family not in (socket.AF_INET, socket.AF_INET6):
        return  # AF_UNIX and friends: local IPC, always allowed
    if not isinstance(address, tuple) or len(address) < 2:
        return
    host, port = address[0], address[1]
    if not _is_loopback(host):
        raise BlockedNetworkError(
            f"carta test netguard: connection to {host}:{port} refused "
            "(tests must not use the network; mock it)")
    if port in BLOCKED_LOOPBACK_PORTS:
        raise BlockedNetworkError(
            f"carta test netguard: connection to {host}:{port} refused "
            "(a real Qdrant/Ollama port; mock the client)")


def _guarded_connect(self, address):
    check_address(self.family, address)
    return _orig_connect(self, address)


def _guarded_connect_ex(self, address):
    check_address(self.family, address)
    return _orig_connect_ex(self, address)


def _guarded_getaddrinfo(host, *args, **kwargs):
    if not _is_loopback(host) and not _is_ip_literal(host):
        raise socket.gaierror(
            socket.EAI_NONAME,
            f"carta test netguard: name resolution of {host!r} refused")
    return _orig_getaddrinfo(host, *args, **kwargs)


def install() -> None:
    """Patch the socket module for the life of this interpreter. Idempotent."""
    global _installed
    if _installed:
        return
    socket.socket.connect = _guarded_connect
    socket.socket.connect_ex = _guarded_connect_ex
    socket.getaddrinfo = _guarded_getaddrinfo
    _installed = True
