"""Transactional recording library on top of the card device.

The two control regions hold a small, checksummed metadata record.  A
region write is atomic, so a power loss leaves at most one region newer
than the other; the newer wins and an in-flight *withdraw* is rolled
forward when the card is reopened.

Withdraw protocol (every write is durable once it returns):

1. find every block physically holding a withdrawn id -- live pages,
   stale copies and torn pages alike -- and persist one withdraw intent
   naming the targets and those blocks; from that instant the reader view
   is "after the withdraw";
2. for each listed block, low address first: evacuate every *other* live
   clip off that block (verbatim byte copy), erase the block low-to-high,
   then persist the intent with that block removed.  Only once a block
   has left the intent may new recordings use its freed pages, so a
   crash can never lose a clip that was recorded after the intent;
3. persist the record without the targets and with no intent.

Because the intent is the commit point, a lost withdraw is either kept
whole (crash before step 1's write landed) or effective whole (crash
after: step 2/3 are replayed before :func:`voicecard.open` returns).
"""

import struct
import threading
import zlib

from . import card as _card

PAGE_DATA = _card.PAGE_DATA
BLOCKS = _card.BLOCK_COUNT
PAGES = _card.PAGES_PER_BLOCK
CTL_SIZE = _card.CTL_SIZE

_MAGIC = b"VC1\x00"
_MAX_WITHDRAW = 8
_FF4 = b"\xff" * 4


class JournalError(RuntimeError):
    pass


def valid_id(rec_id):
    return (isinstance(rec_id, int) and not isinstance(rec_id, bool)
            and 0 < rec_id < (1 << 32))


def valid_raw(raw):
    return isinstance(raw, (bytes, bytearray)) and len(raw) == PAGE_DATA


def amplitude(raw):
    """max sample - min sample across the 2048 little-endian signed samples."""
    values = struct.unpack("<%dh" % (PAGE_DATA // 2), bytes(raw))
    return max(values) - min(values)


# ---------------------------------------------------------------------------
# metadata serialisation
# ---------------------------------------------------------------------------
def _encode(state, intent):
    records = sorted(state["records"].items())
    targets = sorted(intent["targets"]) if intent else []
    blocks = sorted(intent["blocks"]) if intent else []
    flags = 1 if intent else 0
    head = _MAGIC + struct.pack("<QBBHH", state["seq"], flags,
                                len(blocks), len(targets), len(records))
    body = bytearray(head)
    for rec_id, (b, p) in records:
        body += struct.pack("<IBB", rec_id, b, p)
    for b in blocks:
        body += struct.pack("<B", b)
    for t in targets:
        body += struct.pack("<I", t)
    body += struct.pack("<I", zlib.crc32(bytes(body)) & 0xFFFFFFFF)
    if len(body) > CTL_SIZE:
        raise JournalError("metadata region overflow (%d bytes)" % len(body))
    return bytes(body) + b"\xff" * (CTL_SIZE - len(body))


def _decode(blob):
    if blob is None or len(blob) != CTL_SIZE or not blob.startswith(_MAGIC):
        return None
    try:
        seq, flags, nblk, ntgt, nrec = struct.unpack_from("<QBBHH", blob, 4)
        off = 4 + 8 + 6
        end = off + 6 * nrec + nblk + 4 * ntgt
        if end + 4 > CTL_SIZE:
            return None
        if struct.unpack_from("<I", blob, end)[0] != (
                zlib.crc32(blob[:end]) & 0xFFFFFFFF):
            return None
        records = {}
        for _ in range(nrec):
            rid, b, p = struct.unpack_from("<IBB", blob, off)
            off += 6
            if not (0 <= b < BLOCKS and 0 <= p < PAGES):
                return None
            records[rid] = (b, p)
        blocks = []
        for _ in range(nblk):
            b = struct.unpack_from("<B", blob, off)[0]
            off += 1
            if b >= BLOCKS:
                return None
            blocks.append(b)
        targets = [struct.unpack_from("<I", blob, off + 4 * i)[0]
                   for i in range(ntgt)]
    except struct.error:
        return None
    intent = {"targets": targets, "blocks": blocks} if flags else None
    return {"seq": seq, "records": records, "intent": intent}


def _fold_intent(state, intent):
    if intent:
        for t in intent["targets"]:
            state["records"].pop(t, None)
    return state


class VoiceCard(object):
    """Public recording-card API: :meth:`record`, :meth:`review`, :meth:`withdraw`."""

    def __init__(self, device):
        self._card = device
        self._lock = threading.RLock()
        self._wd_lock = threading.Lock()
        self._slot = 0
        self._state = {"seq": 0, "records": {}, "intent": None}
        # Blocks named by the live withdraw intent.  They will be erased,
        # so no new recording may be placed there until the intent drops
        # them; this is what keeps post-intent recordings crash-safe.
        self._reserved = set()
        self._erasing = set()
        self._load()

    # -- metadata plumbing -------------------------------------------------
    def _read_region(self, index):
        return _decode(self._card.read_ctl(index))

    def _put(self, state, intent):
        """Persist ``state`` (plus ``intent``) into the inactive region."""
        with self._lock:
            slot = self._slot
            prev = self._read_region(1 - slot)
            st = {"records": dict(state["records"]), "seq":
                  max(state["seq"], prev["seq"] if prev else 0) + 1}
            # Never let a still-live intent's targets leak back into view.
            if prev and prev["intent"]:
                _fold_intent(st, prev["intent"])
            self._card.write_ctl(slot, _encode(st, intent))
            self._state = {"seq": st["seq"], "records": st["records"],
                           "intent": intent}
            self._slot = 1 - slot
            return self._state

    def _load(self):
        regions = [self._read_region(0), self._read_region(1)]
        valid = [(i, r) for i, r in enumerate(regions) if r is not None]
        if not valid:
            self._state = {"seq": 0, "records": {}, "intent": None}
            self._slot = 0
            return
        idx, best = max(valid, key=lambda ir: ir[1]["seq"])
        state = {"seq": best["seq"], "records": dict(best["records"])}
        if best["intent"]:
            _fold_intent(state, best["intent"])
            state["intent"] = best["intent"]
        else:
            state["intent"] = None
        self._state = state
        self._slot = 1 - idx
        if best["intent"]:
            self._reserved = set(best["intent"]["blocks"])
            self._complete_withdraw(best["intent"])

    # -- withdraw completion / recovery -----------------------------------
    def _complete_withdraw(self, intent):
        for b in sorted(set(intent["blocks"])):
            if self._block_has_bytes(b):
                self._evacuate_block(b)
                with self._lock:
                    self._erasing.add(b)
                self._card.erase(b)
                with self._lock:
                    self._erasing.discard(b)
            with self._lock:
                remaining = [x for x in intent["blocks"] if x != b]
                intent = {"targets": intent["targets"], "blocks": remaining}
                self._reserved = set(remaining)
                self._state = self._put(
                    self._state, intent if remaining else None)
        with self._lock:
            self._reserved = set()
            self._erasing = set()
            self._state = self._put(self._state, None)

    def _evacuate_block(self, block):
        """Copy every live clip off ``block`` to a safe page, byte for byte."""
        with self._lock:
            for rid, (b, p) in list(self._state["records"].items()):
                if b != block:
                    continue
                # An earlier, interrupted evacuation may already have left a
                # valid copy off the doomed block; reuse it rather than
                # spending more capacity on a duplicate.
                found = self._find_copy(rid, exclude=self._reserved | {block})
                if found is not None:
                    self._state["records"][rid] = found
                    continue
                raw = self._read_raw(b, p)
                if raw is None:
                    raise JournalError("live clip %d is unreadable" % rid)
                dest = self._alloc(exclude={block})
                self._card.program(dest[0], dest[1], rid, raw)
                self._state["records"][rid] = dest
            self._state = self._put(self._state, self._state["intent"])

    def _find_copy(self, rid, exclude):
        """Find a readable page holding ``rid`` outside ``exclude``."""
        for b in range(BLOCKS):
            if b in exclude:
                continue
            for p in range(PAGES):
                value = self._card.read(b, p)
                if isinstance(value, tuple) and value[0] == rid:
                    return (b, p)
        return None

    # -- page helpers ------------------------------------------------------
    def _read_raw(self, b, p):
        value = self._card.read(b, p)
        return value[1] if isinstance(value, tuple) else None

    def _block_has_bytes(self, b):
        for p in range(PAGES):
            if self._card.read(b, p) is not None:
                return True
        return False

    def _page_ids(self, b):
        """Ids of complete pages in a block.

        A torn page cannot be a live clip's copy: every relocation copy is
        a full program, so scanning complete pages finds every physical
        copy that can hold withdrawn audio.
        """
        ids = set()
        for p in range(PAGES):
            value = self._card.read(b, p)
            if isinstance(value, tuple):
                ids.add(value[0])
        return ids

    # -- allocation --------------------------------------------------------
    def _alloc(self, exclude):
        """First-fit lowest-address blank page; never into a reserved block."""
        exclude = set(exclude) | self._reserved | self._erasing
        live = set(self._state["records"].values())
        blank_pages, reclaim = [], []
        for b in range(BLOCKS):
            if b in exclude:
                continue
            has_live = any((b, p) in live for p in range(PAGES))
            blanks = [p for p in range(PAGES) if self._card.read(b, p) is None]
            if blanks:
                # Fill blocks that already hold live clips first to keep
                # whole blocks free for evacuations.
                blank_pages.append((not has_live, b, blanks[0]))
            elif not has_live:
                reclaim.append(b)
        if blank_pages:
            blank_pages.sort()
            return (blank_pages[0][1], blank_pages[0][2])
        if reclaim:
            b = reclaim[0]
            self._card.erase(b)
            return (b, 0)
        raise ValueError("card is full")

    # -- record ------------------------------------------------------------
    def record(self, rec_id, raw):
        if not valid_id(rec_id):
            raise ValueError("recording id must be a positive u32")
        if not valid_raw(raw):
            raise ValueError("raw clip must be exactly 4096 bytes")
        raw = bytes(raw)
        with self._lock:
            if rec_id in self._state["records"]:
                raise ValueError("recording id %d is already live" % rec_id)
            b, p = self._alloc(exclude=set())
            self._card.program(b, p, rec_id, raw)
            state = {"records": dict(self._state["records"]),
                     "seq": self._state["seq"]}
            state["records"][rec_id] = (b, p)
            self._put(state, self._state["intent"])

    # -- review ------------------------------------------------------------
    def review(self, ids):
        ids = list(ids)
        with self._lock:
            records = self._state["records"]
            out = []
            for rec_id in ids:
                loc = records.get(rec_id)
                if loc is None:
                    out.append(None)
                    continue
                value = self._card.read(loc[0], loc[1])
                if not isinstance(value, tuple) or value[0] != rec_id:
                    out.append(None)
                    continue
                raw = value[1]
                out.append((raw, amplitude(raw)))
            return out

    # -- withdraw ----------------------------------------------------------
    def withdraw(self, ids):
        ids = list(ids)
        if not 1 <= len(ids) <= _MAX_WITHDRAW:
            raise ValueError("withdraw takes 1 to %d ids" % _MAX_WITHDRAW)
        if any(not valid_id(i) for i in ids):
            raise ValueError("withdraw ids must be positive u32 values")
        if len(set(ids)) != len(ids):
            raise ValueError("withdraw ids must be distinct")
        with self._wd_lock:
            with self._lock:
                for i in ids:
                    if i not in self._state["records"]:
                        raise ValueError("id %d is not live" % i)
                targets = set(ids)
                erase_blocks = self._target_blocks(targets)
                intent = {"targets": sorted(targets),
                          "blocks": sorted(erase_blocks)}
                # Commit point: after this write the withdraw is effective.
                self._reserved = set(erase_blocks)
                state = {"records": dict(self._state["records"]),
                         "seq": self._state["seq"]}
                _fold_intent(state, intent)
                self._state = self._put(state, intent)
            self._complete_withdraw(intent)

    def _target_blocks(self, targets):
        """Every block that physically holds a withdrawn id.

        Considers the live locations, stale copies and the id field of
        torn pages, so a copy left by an interrupted move is erased too.
        """
        blocks = set()
        for b in range(BLOCKS):
            if self._page_ids(b) & targets:
                blocks.add(b)
        for t in targets:
            loc = self._state["records"].get(t)
            if loc is not None:
                blocks.add(loc[0])
        return blocks
