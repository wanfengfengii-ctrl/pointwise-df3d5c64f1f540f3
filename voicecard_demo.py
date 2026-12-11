"""voicecard_demo -- live demonstration with a file-backed card.

Scenario, exactly as in the brief:

* eight blocks; six are full with clips 1..48, two are blank;
* a withdraw of [1, 9] starts and is suspended half way through an erase;
* while the erase is suspended, four new clips 49..52 are actually
  recorded, confirmed and reviewed -- and reviewing the withdrawn pair
  already returns None (the withdraw is all-or-nothing for listeners);
* the process is then hard-killed (``os._exit``) with the erase still
  suspended -- a real power stop of a real child process;
* the same directory is reopened and the truth is printed: which ids are
  audible, each clip's SHA-256 digest and amplitude spread, and how many
  physical bytes of the withdrawn clips remain anywhere on the card.
"""

import hashlib
import json
import os
import random
import struct
import subprocess
import sys
import tempfile
import textwrap

import voicecard

CHILD = r"""
import json, os, random, struct, sys, threading, hashlib
sys.path.insert(0, sys.argv[2])
import voicecard
from voicecard.card import FileCard, Faults

directory = sys.argv[1]
block = int(sys.argv[3])
pause_at = int(sys.argv[4])

def clip(seed):
    rng = random.Random(0x5EED ^ seed)
    return struct.pack("<2048h", *[rng.randint(-32768, 32767) for _ in range(2048)])

def spread(raw):
    v = struct.unpack("<2048h", raw)
    return max(v) - min(v)

def digest(raw):
    return hashlib.sha256(raw).hexdigest()[:16]

faults = Faults()
handle = faults.pause_erase(block, pause_at)
card = voicecard.open(FileCard(directory, faults=faults))

def run():
    card.withdraw([1, 9])

thread = threading.Thread(target=run, daemon=True)
thread.start()
if not handle.reached.wait(30):
    print(json.dumps({"error": "erase never paused"}), flush=True)
    os._exit(3)

prefix = card._card.block_bytes(block)[:pause_at]
resume = card._card.block_bytes(block)[pause_at:pause_at + 16]
evidence = {
    "block": block,
    "erased_prefix_all_ff": prefix == b"\xff" * pause_at,
    "intact_suffix_non_ff": any(b != 0xFF for b in resume),
    "review_targets_during_pause": card.review([1, 9]),
    "bystander_2_during_pause": [x is not None for x in card.review([2])],
}
# Record, confirm and review four new clips during the suspended erase.
fresh = []
for i in range(49, 53):
    card.record(i, clip(i))
    got = card.review([i])[0]
    fresh.append({"id": i, "audible": got is not None,
                  "sha256_16": digest(got[0]) if got else None,
                  "amplitude_spread": got[1] if got else None})
replay = card.review([9, 2, 1, 2])
evidence["fresh"] = fresh
evidence["replay_9_2_1_2"] = [None if x is None else spread(x[0]) for x in replay]
print("EVIDENCE " + json.dumps(evidence), flush=True)
print("READY", flush=True)

# Hard power stop with the erase still suspended and its files open.
os._exit(0)
"""


def clip(seed):
    rng = random.Random(0x5EED ^ seed)
    return struct.pack("<2048h", *[rng.randint(-32768, 32767) for _ in range(2048)])


def digest(raw):
    return hashlib.sha256(raw).hexdigest()[:16]


def main():
    directory = tempfile.mkdtemp(prefix="voicecard-demo-")
    print("card directory:", directory)

    card = voicecard.open(directory)
    for i in range(1, 49):
        card.record(i, clip(i))
    used = [sum(1 for p in range(8) if card._card.read(b, p) is not None)
            for b in range(8)]
    print("pages used per block after seeding:", used)
    block = card._state["records"][1][0]
    pause_at = voicecard.BLOCK_BYTES // 2
    print("withdraw [1, 9]; erase of block %d pauses after %d/%d bytes"
          % (block, pause_at, voicecard.BLOCK_BYTES))

    child = subprocess.run(
        [sys.executable, "-c", CHILD, directory,
         os.path.dirname(os.path.abspath(__file__)),
         str(block), str(pause_at)],
        capture_output=True, text=True, timeout=180)
    print("child exit code:", child.returncode)
    for line in child.stdout.splitlines():
        if line.startswith("EVIDENCE "):
            evidence = json.loads(line[len("EVIDENCE "):])
            print("live evidence during the half-erased pause:")
            print(json.dumps(evidence, indent=2, sort_keys=True))
    if child.stderr.strip():
        print("child stderr:", child.stderr.strip())
    if child.returncode != 0:
        print("child did not power-stop cleanly")
        return 1

    reopened = voicecard.open(directory)
    print("\nreopened the same directory:")
    rows = []
    for rid in (1, 9, 2, 10, 17, 48, 49, 50, 51, 52):
        entry = reopened.review([rid])[0]
        if entry is None:
            rows.append({"id": rid, "present": False, "sha256_16": None,
                         "amplitude_spread": None})
        else:
            rows.append({"id": rid, "present": True,
                         "sha256_16": digest(entry[0]),
                         "amplitude_spread": entry[1]})
        print("  " + json.dumps(rows[-1], sort_keys=True))

    residue = 0
    for b in range(8):
        blob = reopened._card.block_bytes(b)
        for target in (clip(1), clip(9)):
            residue += blob.count(target)
    print("physical bytes of withdrawn audio still on the card:", residue)

    checks = {
        "confirmed_49_52_audible": all(reopened.review([i])[0] is not None
                                       for i in range(49, 53)),
        "withdraw_effective": reopened.review([1, 9]) == [None, None],
        "bystanders_intact": all(reopened.review([i])[0][0] == clip(i)
                                 for i in (2, 10, 17, 48)),
        "zero_target_residue": residue == 0,
    }
    print("demo checks:", json.dumps(checks, sort_keys=True))
    return 0 if all(checks.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
