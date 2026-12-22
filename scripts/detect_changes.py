"""
LLM Price Tracker - Change Detection Module

Purpose: Compare current prices to previous snapshot and generate changelog.

Input:
- data/current/prices.json (new)
- data/history/YYYY/MM/DD.json (previous snapshots, one per day)

Output:
- data/changelog/latest.json: what this run changed since the previous run,
  used for alerts, written only when there are changes
- data/changelog/YYYY-MM-DD.json: net changes of the whole day, against the
  most recent snapshot of an earlier day
- Copies current prices to data/history/YYYY/MM/DD.json
- has_changes=true/false in the file named by $GITHUB_OUTPUT, if set

Exits nonzero only on failure, whether or not there are changes.
"""

import json
import os
import sys
from pathlib import Path
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional
from pydantic import BaseModel, Field
from enum import Enum


# Paths
PROJECT_ROOT = Path(__file__).parent.parent
DATA_DIR = PROJECT_ROOT / "data"
CURRENT_DIR = DATA_DIR / "current"
HISTORY_DIR = DATA_DIR / "history"
CHANGELOG_DIR = DATA_DIR / "changelog"

# Changes whose alert failed are kept for another attempt for this long
ALERT_RETRY_WINDOW = timedelta(hours=48)

# Snapshots from before price_status existed hold prices rounded to 4 decimals
LEGACY_ROUNDING_ERROR = 0.00005 + 1e-9


class ChangeType(str, Enum):
    """Types of changes that can be detected."""
    PRICE_INCREASE = "price_increase"
    PRICE_DECREASE = "price_decrease"
    NEW_MODEL = "new_model"
    REMOVED_MODEL = "removed_model"
    PRICING_CHANGE = "pricing_change"  # to or from a variable or time-of-day price
    CONTEXT_CHANGE = "context_change"
    CAPABILITY_CHANGE = "capability_change"


class Change(BaseModel):
    """A single price or model change."""
    model_id: str
    change_type: ChangeType
    field: Optional[str] = None
    old_value: Optional[Any] = None
    new_value: Optional[Any] = None
    percent_change: Optional[float] = None
    detected_at: str


class ChangelogSummary(BaseModel):
    """Summary statistics for a changelog."""
    price_increases: int = 0
    price_decreases: int = 0
    new_models: int = 0
    removed_models: int = 0
    other_changes: int = 0


class Changelog(BaseModel):
    """Complete changelog for a price update."""
    generated_at: str
    compared_to: Optional[str] = None
    changes: list[Change]
    summary: ChangelogSummary


def load_json(filepath: Path) -> dict[str, Any]:
    """Load a JSON file and return its contents."""
    if not filepath.exists():
        raise FileNotFoundError(f"File not found: {filepath}")
    
    with open(filepath, "r", encoding="utf-8") as f:
        return json.load(f)


def save_json(filepath: Path, data: Any, compact: bool = False) -> None:
    """Save data to a JSON file atomically, indented unless compact."""
    filepath.parent.mkdir(parents=True, exist_ok=True)
    style = {"separators": (",", ":")} if compact else {"indent": 2}
    tmp_path = filepath.with_name(filepath.name + ".tmp")
    try:
        with open(tmp_path, "w", encoding="utf-8", newline="\n") as f:
            json.dump(data, f, ensure_ascii=False, **style)
        tmp_path.replace(filepath)
    finally:
        tmp_path.unlink(missing_ok=True)
    print(f"✓ Saved: {filepath}")


def list_snapshots() -> list[tuple[date, Path]]:
    """List the data/history/YYYY/MM/DD.json snapshots, oldest first."""
    snapshots = []
    for path in HISTORY_DIR.glob("*/*/*.json"):
        year, month, day = path.with_suffix("").parts[-3:]
        try:
            snapshots.append((date(int(year), int(month), int(day)), path))
        except ValueError:
            print(f"⚠ Ignoring unexpected history file: {path}")
    return sorted(snapshots)


def calculate_percent_change(old_value: Optional[float], new_value: Optional[float]) -> Optional[float]:
    """
    Calculate percent change between two values.
    
    Returns:
        Percent change (positive = increase, negative = decrease), or None
        when it is undefined because the old value is 0 or a side is unknown
    """
    if old_value is None or new_value is None or old_value == 0:
        return None
    
    return round(((new_value - old_value) / old_value) * 100, 2)


def get_price(model: dict[str, Any], field: str) -> Optional[float]:
    """Read a price. Old snapshots stored variable prices as -1000000."""
    price = model.get("pricing", {}).get(field)
    return None if price is None or price < 0 else price


def is_same_price(old_model: dict[str, Any], new_model: dict[str, Any], field: str) -> bool:
    """
    Compare a price between two snapshots of a model.
    
    Two snapshots of the same format are compared exactly. Across the change
    from 4 to 6 decimals, prices are the same if the old one can be the rounded
    form of the new one.
    """
    old_price = get_price(old_model, field)
    new_price = get_price(new_model, field)
    
    if old_price == new_price:
        return True
    if old_price is None or new_price is None:
        return False
    
    # Old snapshots hold whichever time-of-day price applied at that moment
    if new_model["pricing"].get("time_varying") and "time_varying" not in old_model["pricing"]:
        return True
    
    is_format_change = ("price_status" in old_model) != ("price_status" in new_model)
    return is_format_change and abs(new_price - old_price) <= LEGACY_ROUNDING_ERROR


def has_schedule_switch(old_model: dict[str, Any], new_model: dict[str, Any]) -> bool:
    """Check if a model gained or lost time-of-day prices (we list the peak)."""
    old_value = old_model.get("pricing", {}).get("time_varying")
    new_value = new_model.get("pricing", {}).get("time_varying")
    return old_value is not None and new_value is not None and old_value != new_value


def sort_key(change: Change) -> tuple:
    """Order: price changes by size, then new, removed and other changes."""
    is_price = change.change_type in (ChangeType.PRICE_INCREASE, ChangeType.PRICE_DECREASE)
    group = 0 if is_price else {
        ChangeType.NEW_MODEL: 1,
        ChangeType.REMOVED_MODEL: 2
    }.get(change.change_type, 3)
    
    size = abs(change.percent_change) if is_price and change.percent_change is not None else -1
    return (group, -size, change.model_id, change.field or "")


def detect_price_changes(
    old_data: dict[str, Any],
    new_data: dict[str, Any],
    detected_at: Optional[str] = None
) -> list[Change]:
    """
    Compare each model's pricing between old and new data.
    
    Detects:
    - price_increase / price_decrease: Input or output price moved
    - pricing_change: A price became variable, or stopped being variable
    - new_model: Model exists in new but not old
    - removed_model: Model exists in old but not new
    - context_change: Context window changed
    
    Args:
        old_data: Previous prices.json content
        new_data: Current prices.json content
        detected_at: ISO timestamp for the changes, defaults to now
        
    Returns:
        List of detected changes in a deterministic order
    """
    changes: list[Change] = []
    now = detected_at or datetime.now(timezone.utc).isoformat()
    price_fields = ("input_per_million", "output_per_million")
    
    old_models = old_data.get("models", {})
    new_models = new_data.get("models", {})
    
    # Detect new models
    for model_id in new_models.keys() - old_models.keys():
        changes.append(Change(
            model_id=model_id,
            change_type=ChangeType.NEW_MODEL,
            field="model",
            new_value={field: get_price(new_models[model_id], field) for field in price_fields},
            detected_at=now
        ))
    
    # Detect removed models
    for model_id in old_models.keys() - new_models.keys():
        changes.append(Change(
            model_id=model_id,
            change_type=ChangeType.REMOVED_MODEL,
            field="model",
            old_value={field: get_price(old_models[model_id], field) for field in price_fields},
            detected_at=now
        ))
    
    # Detect changes of existing models
    for model_id in old_models.keys() & new_models.keys():
        old_model = old_models[model_id]
        new_model = new_models[model_id]
        
        for field in price_fields:
            if is_same_price(old_model, new_model, field):
                continue
            
            old_price = get_price(old_model, field)
            new_price = get_price(new_model, field)
            percent = calculate_percent_change(old_price, new_price)
            if old_price is None or new_price is None:
                change_type = ChangeType.PRICING_CHANGE
            elif has_schedule_switch(old_model, new_model):
                # Peak price against all-day price: not comparable
                change_type, percent = ChangeType.PRICING_CHANGE, None
            elif new_price > old_price:
                change_type = ChangeType.PRICE_INCREASE
            else:
                change_type = ChangeType.PRICE_DECREASE
            
            changes.append(Change(
                model_id=model_id,
                change_type=change_type,
                field=field,
                old_value=old_price,
                new_value=new_price,
                percent_change=percent,
                detected_at=now
            ))
        
        # Check context window changes
        old_context = old_model.get("context_window") or 0
        new_context = new_model.get("context_window") or 0
        
        if old_context != new_context:
            changes.append(Change(
                model_id=model_id,
                change_type=ChangeType.CONTEXT_CHANGE,
                field="context_window",
                old_value=old_context,
                new_value=new_context,
                percent_change=calculate_percent_change(old_context, new_context),
                detected_at=now
            ))
    
    return sorted(changes, key=sort_key)


def generate_changelog(
    changes: list[Change],
    generated_at: Optional[str] = None,
    compared_to: Optional[str] = None
) -> dict[str, Any]:
    """
    Create the JSON-ready changelog with summary statistics.
    
    Args:
        changes: List of detected changes
        generated_at: ISO timestamp, defaults to now
        compared_to: Date of the older snapshot, for daily changelogs
        
    Returns:
        Complete changelog with summary
    """
    summary = ChangelogSummary()
    
    for change in changes:
        if change.change_type == ChangeType.PRICE_INCREASE:
            summary.price_increases += 1
        elif change.change_type == ChangeType.PRICE_DECREASE:
            summary.price_decreases += 1
        elif change.change_type == ChangeType.NEW_MODEL:
            summary.new_models += 1
        elif change.change_type == ChangeType.REMOVED_MODEL:
            summary.removed_models += 1
        else:
            summary.other_changes += 1
    
    changelog = Changelog(
        generated_at=generated_at or datetime.now(timezone.utc).isoformat(),
        compared_to=compared_to,
        changes=changes,
        summary=summary
    ).model_dump(mode="json")
    
    if compared_to is None:
        del changelog["compared_to"]
    return changelog


def collect_undelivered(now: datetime) -> list[dict[str, Any]]:
    """
    Collect changes that some alert channel has not received yet.
    
    latest.json is about to be replaced, so its changes would be lost to every
    channel that failed. Entries are oldest first and name the channels that
    already have them.
    """
    latest_path = CHANGELOG_DIR / "latest.json"
    if not latest_path.exists():
        return []
    
    latest = load_json(latest_path)
    if latest.get("notified") is True:
        return []
    
    sent = latest.get("notified_channels", [])
    entries = [
        {**entry, "notified_channels": sorted({*entry.get("notified_channels", []), *sent})}
        for entry in latest.get("undelivered", [])
    ]
    entries.append({
        "generated_at": latest["generated_at"],
        "changes": latest.get("changes", []),
        "notified_channels": sorted(sent)
    })
    return [
        entry for entry in entries
        if entry["changes"] and now - datetime.fromisoformat(entry["generated_at"]) <= ALERT_RETRY_WINDOW
    ]


def has_unsent_changes(now: datetime) -> bool:
    """Check if latest.json holds recent changes whose alert never went out."""
    latest_path = CHANGELOG_DIR / "latest.json"
    if not latest_path.exists():
        return False
    
    latest = load_json(latest_path)
    if not latest.get("changes") or latest.get("notified") is True:
        return False
    
    return now - datetime.fromisoformat(latest["generated_at"]) <= ALERT_RETRY_WINDOW


def write_github_output(has_changes: bool) -> None:
    """Tell later GitHub Actions steps whether there is something to alert on."""
    output_path = os.environ.get("GITHUB_OUTPUT")
    if output_path:
        with open(output_path, "a", encoding="utf-8") as f:
            f.write(f"has_changes={str(has_changes).lower()}\n")


def main() -> bool:
    """
    Main entry point for change detection.
    
    Workflow:
    1. Load current prices.json
    2. Compare with the newest snapshot: latest.json, if anything changed
    3. Compare with the newest snapshot of an earlier day: today's changelog
    4. Save current prices to history, replacing today's earlier snapshot
    5. Report has_changes to GitHub Actions
    
    Returns:
        True if there are changes to alert on, False otherwise
        
    Raises:
        FileNotFoundError: If prices.json is missing
        ValueError: If prices.json contains no models
    """
    now = datetime.now(timezone.utc)
    today = now.date()
    
    print("=" * 60)
    print("LLM Price Tracker - Change Detection")
    print(f"Started at: {now.isoformat()}")
    print("=" * 60)
    
    # Load current data
    print("\n📂 Loading current prices...")
    current_data = load_json(CURRENT_DIR / "prices.json")
    if not current_data.get("models"):
        raise ValueError("prices.json contains no models")
    print(f"✓ Loaded current prices: {len(current_data['models'])} models")
    
    # Find the snapshots to compare with
    print("\n🔍 Looking for previous snapshots...")
    snapshots = [(day, path) for day, path in list_snapshots() if day <= today]
    earlier_days = [(day, path) for day, path in snapshots if day < today]
    
    run_changes: list[Change] = []
    
    if not snapshots:
        print("ℹ First run detected - no changes to compare")
    else:
        # Changes since the previous run, for alerts
        previous_path = snapshots[-1][1]
        print(f"✓ Previous run: {previous_path}")
        run_changes = detect_price_changes(load_json(previous_path), current_data, now.isoformat())
        
        if run_changes:
            changelog = generate_changelog(run_changes, now.isoformat())
            print(f"📊 Changes since the previous run: {changelog['summary']}")
            undelivered = collect_undelivered(now)
            if undelivered:
                print(f"ℹ Keeping {len(undelivered)} earlier alert(s) that were not delivered everywhere")
                changelog["undelivered"] = undelivered
            save_json(CHANGELOG_DIR / "latest.json", changelog)
        else:
            print("✓ No changes since the previous run")
    
    if earlier_days:
        # Net changes of the day, recomputed on every run
        baseline_day, baseline_path = earlier_days[-1]
        if baseline_path == snapshots[-1][1]:
            day_changes = run_changes
        else:
            day_changes = detect_price_changes(load_json(baseline_path), current_data, now.isoformat())
        
        day_path = CHANGELOG_DIR / f"{today}.json"
        # An empty file is only needed to clear changes that were reverted today
        if day_changes or day_path.exists():
            changelog = generate_changelog(day_changes, now.isoformat(), str(baseline_day))
            print(f"📊 Net changes today since {baseline_day}: {changelog['summary']}")
            save_json(day_path, changelog)
    
    # Save current to history
    print("\n📁 Saving to history...")
    save_json(HISTORY_DIR / f"{today:%Y/%m/%d}.json", current_data, compact=True)
    
    has_changes = bool(run_changes)
    if not has_changes and has_unsent_changes(now):
        print("ℹ The last alert was not sent - asking for a retry")
        has_changes = True
    write_github_output(has_changes)
    
    print("\n" + "=" * 60)
    print(f"✅ Change detection completed - has_changes={str(has_changes).lower()}")
    print("=" * 60)
    
    return has_changes


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(f"❌ Change detection failed: {e!r}")
        sys.exit(1)
