"""File-backed model of the interview recording card.

Layout: eight erase blocks of eight pages each, plus two 512-byte control
regions.  An audio page stores ``id (LE u32) | raw (4096) | crc32 (LE u32)``
so a torn program is recognisable as ``'partial'``.

Every read and write goes to the file on disk, so two processes opening the
same directory observe each other's durable changes -- that is what makes
the half-erased / reopen scenario demonstrable.

Durability:

* ``program`` / ``write_ctl`` either land completely or the card stops;
* ``erase`` rewrites the block low-to-high with 0xFF and may be halted
  after an arbitrary byte prefix (a fault) or suspended half way and
  resumed later (a pause);
* after the card has stopped every call raises :class:`PowerLoss`.
"""

import os
import struct
import threading
import zlib

BLOCK_COUNT = 8
PAGES_PER_BLOCK = 8
PAGE_DATA = 4096
PAGE_SIZE = 4 + PAGE_DATA + 4
BLOCK_BYTES = PAGES_PER_BLOCK * PAGE_SIZE
CTL_COUNT = 2
CTL_SIZE = 512

ERASED_BLOCK = b"\xff" * BLOCK_BYTES
ERASED_CTL = b"\xff" * CTL_SIZE


class PowerLoss(RuntimeError):
    """The card stopped; it must be reopened to be used again."""


class ErasePauseHandle(object):
    """Returned by :meth:`Faults.pause_erase` to observe and release a pause."""

    def __init__(self, after_bytes):
        self.after_bytes = after_bytes
        self.reached = threading.Event()
        self._release = threading.Event()

    def release(self):
        self._release.set()

    def wait_released(self, timeout=300):
        if not self._release.wait(timeout):
            raise RuntimeError("erase pause was never released")


class Faults(object):
    """Deterministic fault points matched by operation kind and occurrence.

    ``stop_after(kind, n)``   - the n-th op of this kind lands, then stops.
    ``stop_before(kind, n)``  - the n-th op never lands, then stops.
    ``tear_after(kind, n, k)``- the n-th op lands only its first ``k`` bytes.
    ``pause_erase(block, k)`` - ``erase(block)`` erases ``k`` bytes then
        suspends until the returned handle is released.
    """

    def __init__(self):
        self._events = []
        self._pauses = {}
        self._lock = threading.Lock()

    def _add(self, kind, n, mode, k=0):
        self._events.append({"kind": kind, "n": n, "mode": mode, "k": k})
        return self

    def stop_after(self, kind, n):
        return self._add(kind, n, "after")

    def stop_before(self, kind, n):
        return self._add(kind, n, "before")

    def tear_after(self, kind, n, k):
        return self._add(kind, n, "tear", k)

    def pause_erase(self, block, after_bytes):
        handle = ErasePauseHandle(after_bytes)
        with self._lock:
            self._pauses[block] = handle
        return handle

    def take_pause(self, block):
        with self._lock:
            return self._pauses.pop(block, None)

    def match(self, kind, n):
        with self._lock:
            for i, ev in enumerate(self._events):
                if ev["kind"] == kind and ev["n"] == n:
                    del self._events[i]
                    return ev
        return None


class FileCard(object):
    """One directory is the whole persistent medium."""

    def __init__(self, directory, faults=None, sync=False):
        self.directory = os.path.abspath(os.fspath(directory))
        self.faults = faults or Faults()
        self.sync = sync
        os.makedirs(self.directory, exist_ok=True)
        self._lock = threading.RLock()
        self._stopped = False
        self._counts = {}
        for b in range(BLOCK_COUNT):
            self._ensure(self._block_path(b), BLOCK_BYTES)
        for i in range(CTL_COUNT):
            self._ensure(self._ctl_path(i), CTL_SIZE)

    # -- paths -------------------------------------------------------------
    def _block_path(self, b):
        return os.path.join(self.directory, "block%d.bin" % b)

    def _ctl_path(self, i):
        return os.path.join(self.directory, "ctl%d.bin" % i)

    def _ensure(self, path, size):
        if not os.path.exists(path) or os.path.getsize(path) < size:
            with open(path, "r+b" if os.path.exists(path) else "wb") as fh:
                fh.seek(0, os.SEEK_END)
                have = fh.tell()
                if have < size:
                    fh.write(b"\xff" * (size - have))
                    fh.flush()
                    os.fsync(fh.fileno())

    def _read_at(self, path, offset, size):
        try:
            with open(path, "rb") as fh:
                fh.seek(offset)
                return fh.read(size)
        except FileNotFoundError:
            return b""

    def _write_at(self, path, offset, payload):
        with open(path, "r+b") as fh:
            fh.seek(offset)
            fh.write(payload)
            fh.flush()
            if self.sync:
                os.fsync(fh.fileno())

    # -- persistence -------------------------------------------------------
    def _land(self, kind, path, offset, payload, size):
        """Persist one change.  Caller holds ``self._lock``."""
        if self._stopped:
            raise PowerLoss("card is stopped")
        n = self._counts.get(kind, 0) + 1
        self._counts[kind] = n
        action = self.faults.match(kind, n)
        if action is not None and action["mode"] == "before":
            self._stopped = True
            raise PowerLoss("stopped before %s #%d" % (kind, n))
        self._ensure(path, size)
        if action is not None and action["mode"] == "tear":
            k = max(0, min(int(action["k"]), len(payload)))
            self._write_at(path, offset, payload[:k])
            self._stopped = True
            raise PowerLoss("stopped after %d bytes of %s #%d" % (k, kind, n))
        self._write_at(path, offset, payload)
        if action is not None and action["mode"] == "after":
            self._stopped = True
            raise PowerLoss("stopped after %s #%d" % (kind, n))

    # -- audio API ---------------------------------------------------------
    def read(self, block, page):
        with self._lock:
            self._check_addr(block, page)
            if self._stopped:
                raise PowerLoss("card is stopped")
            raw = self._read_at(self._block_path(block), page * PAGE_SIZE, PAGE_SIZE)
        return self._decode(raw)

    @staticmethod
    def _decode(page):
        if len(page) != PAGE_SIZE:
            return None if page == b"" else "partial"
        if page == b"\xff" * PAGE_SIZE:
            return None
        body, crc = page[:-4], page[-4:]
        if struct.unpack("<I", crc)[0] != (zlib.crc32(body) & 0xFFFFFFFF):
            return "partial"
        return (struct.unpack("<I", body[:4])[0], body[4:])

    def program(self, block, page, rec_id, raw):
        with self._lock:
            self._check_addr(block, page)
            if self._stopped:
                raise PowerLoss("card is stopped")
            if not isinstance(rec_id, int) or not 0 <= rec_id < (1 << 32):
                raise ValueError("id must be a u32")
            if not isinstance(raw, (bytes, bytearray)) or len(raw) != PAGE_DATA:
                raise ValueError("raw must be exactly 4096 bytes")
            if self.read(block, page) is not None:
                raise ValueError("page is not blank")
            body = struct.pack("<I", rec_id) + bytes(raw)
            payload = body + struct.pack("<I", zlib.crc32(body) & 0xFFFFFFFF)
            self._land("program", self._block_path(block), page * PAGE_SIZE,
                       payload, BLOCK_BYTES)

    def erase(self, block):
        self._check_block(block)
        handle = self.faults.take_pause(block)
        with self._lock:
            if self._stopped:
                raise PowerLoss("card is stopped")
            if handle is None:
                self._land("erase", self._block_path(block), 0, ERASED_BLOCK, BLOCK_BYTES)
                return
            k = max(0, min(int(handle.after_bytes), BLOCK_BYTES))
            self._land("erase", self._block_path(block), 0, b"\xff" * k, BLOCK_BYTES)
            handle.reached.set()
        handle.wait_released()
        with self._lock:
            if self._stopped:
                raise PowerLoss("card is stopped")
            self._land("erase", self._block_path(block), k,
                       b"\xff" * (BLOCK_BYTES - k), BLOCK_BYTES)

    # -- control API -------------------------------------------------------
    def read_ctl(self, index):
        with self._lock:
            self._check_ctl(index)
            if self._stopped:
                raise PowerLoss("card is stopped")
            return self._read_at(self._ctl_path(index), 0, CTL_SIZE).ljust(CTL_SIZE, b"\xff")

    def write_ctl(self, index, data):
        with self._lock:
            self._check_ctl(index)
            if self._stopped:
                raise PowerLoss("card is stopped")
            if not isinstance(data, (bytes, bytearray)) or len(data) != CTL_SIZE:
                raise ValueError("control region writes exactly 512 bytes")
            self._land("ctl", self._ctl_path(index), 0, bytes(data), CTL_SIZE)

    # -- helpers -----------------------------------------------------------
    def block_bytes(self, block):
        with self._lock:
            self._check_block(block)
            return self._read_at(self._block_path(block), 0, BLOCK_BYTES).ljust(BLOCK_BYTES, b"\xff")

    def _check_block(self, block):
        if (not isinstance(block, int) or isinstance(block, bool)
                or not 0 <= block < BLOCK_COUNT):
            raise ValueError("block out of range")

    def _check_addr(self, block, page):
        self._check_block(block)
        if (not isinstance(page, int) or isinstance(page, bool)
                or not 0 <= page < PAGES_PER_BLOCK):
            raise ValueError("page out of range")

    def _check_ctl(self, index):
        if (not isinstance(index, int) or isinstance(index, bool)
                or not 0 <= index < CTL_COUNT):
            raise ValueError("control region out of range")
