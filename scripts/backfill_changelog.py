"""
LLM Price Tracker - Changelog Backfill

Purpose: Rebuild the dated changelog files from the history snapshots.

Each data/changelog/YYYY-MM-DD.json becomes the difference between that day's
snapshot and the one before it, using the same code as detect_changes.py.
Only days that have a snapshot and a predecessor are written. The first day,
latest.json and any other file stay as they are, and nothing is deleted.

Usage:
    python scripts/backfill_changelog.py [--out DIR] [--dry-run]
"""

import argparse
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from datetime import date
from pathlib import Path

from detect_changes import (
    CHANGELOG_DIR,
    detect_price_changes,
    generate_changelog,
    list_snapshots,
    load_json,
    save_json,
)


MAX_WORKERS = 4


def rebuild_chunk(snapshots: list[tuple[date, Path]], out_dir: Path, dry_run: bool) -> Counter:
    """
    Rebuild the changelogs of consecutive snapshots.
    
    The first snapshot is only compared against. At most two snapshots are in
    memory at any time.
    
    Returns:
        Number of changes by type
    """
    totals: Counter = Counter()
    previous_day, path = snapshots[0]
    previous_data = load_json(path)
    
    for day, path in snapshots[1:]:
        data = load_json(path)
        generated_at = data["generated_at"]
        changelog = generate_changelog(
            detect_price_changes(previous_data, data, generated_at),
            generated_at,
            str(previous_day)
        )
        
        totals.update(changelog["summary"])
        day_path = out_dir / f"{day}.json"
        in_changelog = (CHANGELOG_DIR / day_path.name).exists() or day_path.exists()
        # Same rule as the daily run: an empty file only replaces an existing one
        if not dry_run and (changelog["changes"] or in_changelog):
            save_json(day_path, changelog)
        
        previous_day, previous_data = day, data
    
    return totals


def main() -> None:
    """Rebuild the changelogs in parallel and print the totals."""
    parser = argparse.ArgumentParser(description="Rebuild dated changelogs from the history snapshots")
    parser.add_argument("--out", type=Path, default=CHANGELOG_DIR, help="output directory")
    parser.add_argument("--dry-run", action="store_true", help="only print the totals")
    args = parser.parse_args()
    
    snapshots = list_snapshots()
    if len(snapshots) < 2:
        print("ℹ Fewer than two snapshots - nothing to rebuild")
        return
    
    # Read the totals before any file is replaced
    before: Counter = Counter()
    for day, _ in snapshots[1:]:
        path = CHANGELOG_DIR / f"{day}.json"
        if path.exists():
            before.update(load_json(path)["summary"])
    
    # Chunks share their boundary snapshot, so that no pair is missed
    pairs = len(snapshots) - 1
    workers = min(MAX_WORKERS, pairs)
    bounds = [pairs * i // workers for i in range(workers + 1)]
    
    after: Counter = Counter()
    with ProcessPoolExecutor(max_workers=workers) as pool:
        futures = [
            pool.submit(rebuild_chunk, snapshots[start:end + 1], args.out, args.dry_run)
            for start, end in zip(bounds, bounds[1:])
        ]
        for future in futures:
            after.update(future.result())
    
    print(f"\n{'Dry run' if args.dry_run else 'Rebuilt'}: {pairs} days, {snapshots[1][0]} to {snapshots[-1][0]}")
    print(f"{'':<18}{'before':>8}{'after':>8}")
    for key in after:
        print(f"{key:<18}{before[key]:>8}{after[key]:>8}")
    print(f"{'total':<18}{before.total():>8}{after.total():>8}")


if __name__ == "__main__":
    main()
