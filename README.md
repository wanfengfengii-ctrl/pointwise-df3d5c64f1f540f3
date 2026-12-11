# voicecard

Transactional recording-card library for interview consent withdrawals.

```python
import voicecard
card = voicecard.open("/path/to/card-directory")   # empty or pre-recorded
card.record(77, raw)                               # 4096-byte signed-16 LE mono
card.review([9, 2, 1, 2])                          # [None, (raw2, spread2), None, ...]
card.withdraw([1, 9])                              # 1..8 distinct live ids
```

## Guarantees

* **Record** — an id is a never-reused positive u32; a clip is exactly
  4096 bytes of little-endian signed 16-bit mono. A confirmed recording
  is either wholly audible after a power stop or wholly absent.
* **Review** — returns a list in request order, repeats included; each
  item is `(raw, max_sample - min_sample)` or `None`. All items of one
  call come from a single point in time, so a reviewer sees either the
  state before a whole withdrawal or the state after it, never a mix.
* **Withdraw** — accepts 1 to 8 distinct live ids. When it returns, every
  audio byte of every withdrawn clip has been physically erased from the
  card, including copies left by relocations; the other clips in those
  blocks are preserved byte for byte. Invalid orders (empty, >8, repeated,
  non-live) raise `ValueError` and leave the card untouched.
* **Crash safety** — after a power stop and reopen, confirmed recordings
  are all audible, a lost reply for the last recording is all-present or
  all-missing, and a withdrawal is either entirely kept or entirely
  effective (finished before `open` returns). Reopening the same card
  gives the same review answers.

## Card model

* 8 erase blocks, 8 pages each, plus two 512-byte control regions.
* `card.read(b, p)` → `None` (blank), `'partial'` (torn page) or `(id, raw)`.
* `card.program(b, p, id, raw)` writes only into a blank page.
* `card.erase(b)` erases the block low address to high.
* `card.read_ctl(i)` / `card.write_ctl(i, data)` — whole 512-byte regions.
* Every change is persistent when the call returns; a change may land its
  arbitrary byte prefix and then stop. Other blocks stay usable while one
  block's erase is suspended.

The `voicecard.card` module exposes `Faults`, `ErasePauseHandle`, `FileCard`
and `PowerLoss` so a caller can reproduce power stops, torn writes and a
half-completed erase deterministically.

Capacity: with blocks 0–5 full of ids 1–48 and blocks 6–7 blank, the
sequence `withdraw([1, 9])` followed by recording ids 49–52 fits.

## Running

```
python3 -m voicecard_verify   # self-checking suite; non-zero exit on failure
python3 -m voicecard_demo     # file-card demo: half-erased pause, power stop, reopen
```

`.pointwise-runtime.json` registers these two entry points.
