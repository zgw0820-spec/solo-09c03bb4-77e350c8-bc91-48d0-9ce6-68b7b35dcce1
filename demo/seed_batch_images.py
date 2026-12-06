"""Seed 10 slots where every slot is retired-unique (stdlib only)."""

from __future__ import annotations

import hashlib
import json
import os
import sys

SLOT_SIZE = 4096
SLOTS = 10
RESCUE_SLOTS = list(range(SLOTS))


def record(seed: int, slot: int) -> bytes:
    text = f"waveform seed={seed} slot={slot};".encode()
    body = (text * (SLOT_SIZE // len(text) + 1))[: SLOT_SIZE - 8]
    return body + slot.to_bytes(4, "big") + seed.to_bytes(4, "big")


def main(out_dir: str) -> None:
    os.makedirs(out_dir, exist_ok=True)
    snapshot = [record(1, i) for i in range(SLOTS)]
    retired = [record(2, i) for i in range(SLOTS)]
    kept = [record(3, i) for i in range(SLOTS)]

    layout = {
        "snapshot": os.path.join(out_dir, "snapshot.bin"),
        "retired": os.path.join(out_dir, "retired.bin"),
        "kept": os.path.join(out_dir, "kept.bin"),
    }
    for name, records in (("snapshot", snapshot), ("retired", retired), ("kept", kept)):
        with open(layout[name], "wb") as handle:
            handle.write(b"".join(records))

    expected = {
        "slot_size": SLOT_SIZE,
        "slots": SLOTS,
        "rescue_slots": RESCUE_SLOTS,
        "paths": layout,
        "expected_sha256": {
            str(slot): hashlib.sha256(retired[slot]).hexdigest() for slot in RESCUE_SLOTS
        },
    }
    with open(os.path.join(out_dir, "expected.json"), "w", encoding="utf-8") as handle:
        json.dump(expected, handle, indent=2, sort_keys=True)
    print(json.dumps(expected, indent=2, sort_keys=True))


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "/work")
