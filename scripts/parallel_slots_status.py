"""Read-only inspection of candidate host slots; never frees a reservation."""
from __future__ import annotations

import argparse
import json
import sqlite3
from pathlib import Path

from opencode_pipeline.parallel_slots import SlotError, SlotPolicy, Slots


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--directory', required=True, type=Path)
    parser.add_argument('--tracker', required=True)
    parser.add_argument('--repo', required=True, action='append')
    parser.add_argument('--max-runs', type=int, default=1)
    parser.add_argument('--max-attempts', type=int, default=1)
    args = parser.parse_args()
    try:
        slots = Slots(args.directory, SlotPolicy(args.tracker, tuple(args.repo), args.max_runs, args.max_attempts))
        print(json.dumps({'active': slots.active_inventory(), 'reconciliations': slots.reconciliation_log()}, ensure_ascii=False))
        return 0
    except (SlotError, OSError, sqlite3.Error):
        print('Registre absent ou politique non confirmée.')
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
