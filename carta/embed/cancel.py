"""Cooperative cancellation for a timed-out embed worker (#181).

``run_embed`` runs each file in a worker thread and abandons it when the per-file
timeout expires. Python cannot kill a thread, so the worker must stop itself: it
calls :func:`check_cancel` between stages and before every Qdrant write, and
raises :class:`EmbedCancelled` once the watchdog has set the event.

``EmbedCancelled`` derives from ``BaseException`` on purpose (like
``asyncio.CancelledError``): the embed path is full of fail-open
``except Exception`` blocks (vision, ColPali) that would otherwise swallow the
cancel and carry on writing.
"""
from __future__ import annotations

import threading
from typing import Optional


class EmbedCancelled(BaseException):
    """The embed of this file was cancelled (timed out); no further writes."""


def check_cancel(cancel_event: Optional[threading.Event]) -> None:
    """Raise :class:`EmbedCancelled` if ``cancel_event`` is set."""
    if cancel_event is not None and cancel_event.is_set():
        raise EmbedCancelled()
