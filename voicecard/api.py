"""Entry point: :func:`open` creates a card handle.

``voicecard.open(card)`` accepts either

* a directory path (a fresh medium is created when it does not exist), or
* any object exposing the documented card API: ``read(b, p)``,
  ``program(b, p, id, raw)``, ``erase(b)``, ``read_ctl(i)`` and
  ``write_ctl(i, data)``.
"""

import os

from .card import FileCard
from .store import VoiceCard

__all__ = ["open"]


def open(card, faults=None):
    """Open an empty or pre-recorded card."""
    if isinstance(card, FileCard):
        device = card
    elif isinstance(card, (str, bytes, os.PathLike)):
        device = FileCard(os.fspath(card), faults=faults)
    elif hasattr(card, "read_ctl") and hasattr(card, "read"):
        device = card
    else:
        raise TypeError("open() needs a directory path or a card object")
    return VoiceCard(device)
