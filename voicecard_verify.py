"""voicecard_verify -- self-checking test suite.

Exit status is non-zero if any check fails.
"""

import os
import random
import struct
import sys
import tempfile
import threading
import unittest

import voicecard
from voicecard.card import Faults, PowerLoss


def clip(seed):
    rng = random.Random(0xC0FFEE ^ seed)
    return struct.pack("<2048h", *[rng.randint(-32768, 32767) for _ in range(2048)])


CLIPS = {i: clip(i) for i in range(1, 60)}


def amp(raw):
    values = struct.unpack("<2048h", raw)
    return max(values) - min(values)


class CardTestBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = self._tmp.name

    def tearDown(self):
        self._tmp.cleanup()

    def seed(self, count=48):
        card = voicecard.open(self.dir)
        for i in range(1, count + 1):
            card.record(i, CLIPS[i])
        return card


class TestDevice(CardTestBase):
    def test_blank_and_full_page(self):
        card = voicecard.open(self.dir)
        dev = card._card
        for b in range(8):
            for p in range(8):
                self.assertIsNone(dev.read(b, p))
        card.record(7, CLIPS[7])
        found = [(b, p) for b in range(8) for p in range(8)
                 if isinstance(dev.read(b, p), tuple)]
        self.assertEqual(len(found), 1)
        b, p = found[0]
        rid, raw = dev.read(b, p)
        self.assertEqual(rid, 7)
        self.assertEqual(raw, CLIPS[7])

    def test_partial_page_reports_partial(self):
        card = voicecard.open(self.dir)
        card.record(1, CLIPS[1])
        b, p = [(b, p) for b in range(8) for p in range(8)
                if isinstance(card._card.read(b, p), tuple)][0]
        path = card._card._block_path(b)
        with open(path, "r+b") as fh:
            fh.seek(p * voicecard.PAGE_SIZE + 100)
            fh.write(b"\x00" * 5)
        self.assertEqual(card._card.read(b, p), "partial")

    def test_control_regions_start_erased(self):
        card = voicecard.open(self.dir)
        for i in range(2):
            self.assertEqual(card._card.read_ctl(i), b"\xff" * 512)

    def test_program_refuses_non_blank(self):
        card = voicecard.open(self.dir)
        card.record(1, CLIPS[1])
        b, p = [(b, p) for b in range(8) for p in range(8)
                if isinstance(card._card.read(b, p), tuple)][0]
        with self.assertRaises(ValueError):
            card._card.program(b, p, 2, CLIPS[2])


class TestRecordReview(CardTestBase):
    def test_review_order_repeat_and_amplitude(self):
        card = self.seed(5)
        out = card.review([3, 1, 3, 99])
        self.assertEqual(out[0][0], CLIPS[3])
        self.assertEqual(out[0][1], amp(CLIPS[3]))
        self.assertEqual(out[1][0], CLIPS[1])
        self.assertEqual(out[2], out[0])
        self.assertIsNone(out[3])

    def test_amplitude_is_spread(self):
        raw = struct.pack("<2048h", *([-5, 10] * 1024))
        card = voicecard.open(self.dir)
        card.record(1, raw)
        self.assertEqual(card.review([1])[0][1], 15)

    def test_record_validation(self):
        card = voicecard.open(self.dir)
        for bad_id in (0, -1, 1 << 32, True, "1"):
            with self.assertRaises(ValueError):
                card.record(bad_id, CLIPS[1])
        for bad_raw in (b"", b"x" * 4095, b"x" * 4097, "text"):
            with self.assertRaises(ValueError):
                card.record(1, bad_raw)
        card.record(1, CLIPS[1])
        with self.assertRaises(ValueError):
            card.record(1, CLIPS[2])
        self.assertEqual(card.review([1])[0][0], CLIPS[1])

    def test_max_u32_id(self):
        card = voicecard.open(self.dir)
        card.record((1 << 32) - 1, CLIPS[1])
        self.assertEqual(card.review([(1 << 32) - 1])[0][0], CLIPS[1])


class TestWithdrawValidation(CardTestBase):
    def test_bad_orders_leave_card_untouched(self):
        card = self.seed(5)
        before = {i: card.review([i])[0] for i in range(1, 6)}
        bad_orders = ([], list(range(1, 10)), [1, 1], [99], [1, 99],
                      [0], [-2, 1], [1, 2, 2, 3])
        for order in bad_orders:
            with self.assertRaises(ValueError):
                card.withdraw(order)
        after = {i: card.review([i])[0] for i in range(1, 6)}
        self.assertEqual(before, after)

    def test_eight_is_allowed(self):
        card = voicecard.open(self.dir)
        for i in range(1, 20):
            card.record(i, CLIPS[i])
        card.withdraw([1, 2, 3, 4, 5, 6, 7, 8])
        self.assertEqual(card.review([1, 8]), [None, None])
        self.assertEqual(card.review([9])[0][0], CLIPS[9])


class TestWithdraw(CardTestBase):
    def test_example_review_after_withdraw(self):
        card = self.seed(48)
        card.withdraw([1, 9])
        got = card.review([9, 2, 1, 2])
        self.assertIsNone(got[0])
        self.assertEqual(got[1][0], CLIPS[2])
        self.assertIsNone(got[2])
        self.assertEqual(got[3], got[1])

    def test_physical_erasure_of_targets(self):
        card = self.seed(48)
        card.withdraw([1, 9])
        residual = 0
        for b in range(8):
            blob = card._card.block_bytes(b)
            residual += blob.count(CLIPS[1]) + blob.count(CLIPS[9])
        self.assertEqual(residual, 0, "target audio still on the card")

    def test_other_clips_preserved_byte_for_byte(self):
        card = self.seed(48)
        before = {i: card.review([i])[0][0] for i in range(1, 49)}
        card.withdraw([1, 9])
        for i in range(1, 49):
            if i in (1, 9):
                continue
            self.assertEqual(card.review([i])[0][0], before[i], "clip %d changed" % i)

    def test_reopen_is_consistent(self):
        card = self.seed(48)
        card.withdraw([1, 9])
        first = card.review([9, 2, 1, 2])
        reopened = voicecard.open(self.dir)
        second = reopened.review([9, 2, 1, 2])
        self.assertEqual([None if x is None else x[1] for x in first],
                         [None if x is None else x[1] for x in second])
        again = voicecard.open(self.dir)
        self.assertEqual(again.review([2])[0][0], CLIPS[2])

    def test_capacity_scenario(self):
        card = self.seed(48)          # six full blocks, two blank
        card.withdraw([1, 9])
        for i in range(49, 53):
            card.record(i, CLIPS[i])
        reopened = voicecard.open(self.dir)
        self.assertIsNone(reopened.review([1])[0])
        self.assertIsNone(reopened.review([9])[0])
        for i in range(2, 49):
            if i in (9,):
                continue
            self.assertEqual(reopened.review([i])[0][0], CLIPS[i])
        for i in range(49, 53):
            self.assertEqual(reopened.review([i])[0][0], CLIPS[i])

    def test_withdraw_is_all_or_nothing_during_erase_pause(self):
        card = self.seed(48)
        block = card._state["records"][1][0]
        faults = Faults()
        handle = faults.pause_erase(block, 16400)
        card._card.faults = faults
        errors = []
        thread = threading.Thread(
            target=lambda: self._withdraw_capture(card, [1, 9], errors))
        thread.start()
        self.assertTrue(handle.reached.wait(10), "erase never paused")
        # A review taken while the erase is half done must see the whole
        # withdraw as already effective.
        self.assertEqual(card.review([1, 9]), [None, None])
        self.assertEqual(card.review([2])[0][0], CLIPS[2])
        # New recordings are confirmed and audible during the pause.
        for i in range(49, 53):
            card.record(i, CLIPS[i])
            self.assertEqual(card.review([i])[0][0], CLIPS[i])
        handle.release()
        thread.join(20)
        self.assertEqual(errors, [])
        for i in range(49, 53):
            self.assertEqual(card.review([i])[0][0], CLIPS[i])

    @staticmethod
    def _withdraw_capture(card, ids, errors):
        try:
            card.withdraw(ids)
        except BaseException as exc:  # pragma: no cover - failure path
            errors.append(exc)


class TestCrashRecovery(CardTestBase):
    def test_half_erased_pause_then_power_stop(self):
        card = self.seed(48)
        block = card._state["records"][1][0]
        faults = Faults()
        handle = faults.pause_erase(block, 16400)
        card._card.faults = faults
        errors = []

        def run():
            try:
                card.withdraw([1, 9])
            except BaseException as exc:
                errors.append(exc)

        thread = threading.Thread(target=run)
        thread.start()
        self.assertTrue(handle.reached.wait(10))
        for i in range(49, 53):
            card.record(i, CLIPS[i])
        # Hard power stop while the erase is suspended.
        card._card._stopped = True
        handle.release()
        thread.join(20)
        self.assertTrue(errors)
        self.assertIsInstance(errors[0], PowerLoss)

        reopened = voicecard.open(self.dir)
        for i in range(49, 53):
            self.assertEqual(reopened.review([i])[0][0], CLIPS[i],
                             "confirmed recording %d lost" % i)
        self.assertEqual(reopened.review([1, 9]), [None, None])
        self.assertEqual(reopened.review([2])[0][0], CLIPS[2])
        residual = sum(reopened._card.block_bytes(b).count(CLIPS[1])
                       + reopened._card.block_bytes(b).count(CLIPS[9])
                       for b in range(8))
        self.assertEqual(residual, 0)

    def test_withdraw_is_all_or_nothing_at_every_stop_point(self):
        card = self.seed(48)
        card.withdraw([1, 9])
        total = sum(card._card._counts.values())
        self.assertGreater(total, 0)
        walk = list(range(1, total + 1, 3)) + [total - 1, total]
        for kind in ("ctl", "program", "erase"):
            for n in walk:
                if n < 1:
                    continue
                for mode in ("stop_before", "stop_after"):
                    with self.subTest(kind=kind, n=n, mode=mode):
                        self._check_stop(kind, n, mode)

    def _check_stop(self, kind, n, mode):
        with tempfile.TemporaryDirectory() as d:
            card = voicecard.open(d)
            for i in range(1, 49):
                card.record(i, CLIPS[i])
            faults = Faults()
            getattr(faults, mode)(kind, n)
            card._card.faults = faults
            try:
                card.withdraw([1, 9])
            except PowerLoss:
                pass
            reopened = voicecard.open(d)
            r = reopened.review([1, 9, 2, 10, 17, 48])
            gone = r[0] is None and r[1] is None
            live = r[0] is not None and r[1] is not None
            self.assertTrue(gone or live, "withdraw half applied")
            if live:
                self.assertEqual(r[0][0], CLIPS[1])
                self.assertEqual(r[1][0], CLIPS[9])
            for idx, name in ((2, 2), (3, 10), (4, 17), (5, 48)):
                self.assertIsNotNone(r[idx], "bystander %d lost (%s %d %s)"
                                     % (name, kind, n, mode))

    def test_record_is_all_or_nothing_at_stop_points(self):
        for kind, n in (("program", 1), ("program", 2), ("ctl", 1), ("ctl", 2)):
            for mode in ("stop_before", "stop_after"):
                with self.subTest(kind=kind, n=n, mode=mode):
                    with tempfile.TemporaryDirectory() as d:
                        card = voicecard.open(d)
                        for i in range(1, 6):
                            card.record(i, CLIPS[i])
                        faults = Faults()
                        getattr(faults, mode)(kind, n)
                        card._card.faults = faults
                        try:
                            card.record(6, CLIPS[6])
                        except PowerLoss:
                            pass
                        reopened = voicecard.open(d)
                        for i in range(1, 6):
                            self.assertEqual(reopened.review([i])[0][0], CLIPS[i])
                        got = reopened.review([6])[0]
                        self.assertIn(got, (None, (CLIPS[6], amp(CLIPS[6]))))

    def test_torn_program_never_exposes_half_a_clip(self):
        with tempfile.TemporaryDirectory() as d:
            card = voicecard.open(d)
            card.record(1, CLIPS[1])
            card.record(2, CLIPS[2])
            faults = Faults()
            faults.tear_after("program", 3, 500)
            card._card.faults = faults
            try:
                card.record(3, CLIPS[3])
            except PowerLoss:
                pass
            reopened = voicecard.open(d)
            self.assertEqual(reopened.review([1])[0][0], CLIPS[1])
            self.assertEqual(reopened.review([2])[0][0], CLIPS[2])
            self.assertIsNone(reopened.review([3])[0])
            # The card is still usable after the torn page.
            reopened.record(4, CLIPS[4])
            self.assertEqual(reopened.review([4])[0][0], CLIPS[4])


class TestReopenStability(CardTestBase):
    def test_repeated_opens_do_not_change_answers(self):
        card = self.seed(48)
        card.withdraw([1, 9])
        for i in range(49, 53):
            card.record(i, CLIPS[i])
        expected = [None if x is None else x[1] for x in card.review([9, 2, 1, 2])]
        for _ in range(3):
            opened = voicecard.open(self.dir)
            got = [None if x is None else x[1] for x in opened.review([9, 2, 1, 2])]
            self.assertEqual(got, expected)


def main():
    loader = unittest.TestLoader()
    suite = loader.loadTestsFromModule(sys.modules[__name__])
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main())
