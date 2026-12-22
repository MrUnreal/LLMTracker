"""
LLM Price Tracker - Alert Sender Module

Purpose: Send one summary of price changes per day to Discord, Slack, and Email.

Runs after every scrape, but only sends once a UTC day is over: the first run of
a new day compares the last snapshot of the day before with the snapshot each
channel was last told about. A missed or failed summary is therefore included in
the next one, and a price that moved and came back is not reported.

Input:
- data/history/YYYY/MM/DD.json (one snapshot per day)

Input and output:
- data/alerts.json: the last day each channel has been told about

Environment Variables:
- DISCORD_WEBHOOK_URL (or WEBHOOK_URL): Discord webhook for notifications
- SLACK_WEBHOOK_URL: Slack webhook for notifications  
- BUTTONDOWN_API_KEY: Buttondown API key for email alerts
- BUTTONDOWN_SEND: must be "true" before email goes out to all subscribers
- ALERT_MIN_PERCENT: price moves below this are only counted (default 5, 0 lists all)

Exit code is 1 if any configured channel failed. This script's output ends up in
public GitHub Actions logs: never print exception text or URLs (the webhook URL
is the secret).
"""

import argparse
import html
import json
import math
import os
import re
import sys
import time
import httpx
from pathlib import Path
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Callable, Optional
from urllib.parse import quote

from detect_changes import detect_price_changes, generate_changelog, list_snapshots, save_json


# Paths
PROJECT_ROOT = Path(__file__).parent.parent
DATA_DIR = PROJECT_ROOT / "data"
STATE_PATH = DATA_DIR / "alerts.json"

# Configuration
WEBSITE_URL = "https://mrunreal.github.io/LLMTracker"
REQUEST_TIMEOUT = 30.0
MAX_ATTEMPTS = 4
MAX_RETRY_WAIT = 30.0

# https://docs.buttondown.com/api-emails-create
BUTTONDOWN_URL = "https://api.buttondown.com/v1/emails"

# Size limits (Discord allows 4096, we keep a margin)
DISCORD_LIMIT = 4000
SLACK_SECTION_LIMIT = 3000

CHANNELS = ("discord", "slack", "email")
DEFAULT_MIN_PERCENT = 5.0

# A channel that was off for longer is not sent everything it missed
MAX_CATCH_UP = timedelta(days=7)


def load_json(filepath: Path) -> dict[str, Any]:
    """Load a JSON file and return its contents."""
    if not filepath.exists():
        raise FileNotFoundError(f"File not found: {filepath}")
    
    with open(filepath, "r", encoding="utf-8") as f:
        return json.load(f)


def is_price(value: Any) -> bool:
    """True for a real price. None and negatives (old sentinel) are not."""
    return isinstance(value, (int, float)) and value >= 0


def format_price(price: Optional[float]) -> str:
    """Format price for display."""
    if not is_price(price):
        return "varies"
    if price == 0:
        return "free"
    if price < 0.0001:
        return f"${price:.6f}"
    if price < 0.01:
        return f"${price:.4f}"
    if price < 1:
        return f"${price:.3f}"
    return f"${price:.2f}"


def format_percent(percent: Optional[float]) -> str:
    """Format percent change for display."""
    if percent is None:
        return ""
    sign = "+" if percent > 0 else ""
    return f"({sign}{percent:.1f}%)"


def escape_discord(text: str) -> str:
    """Backslash-escape characters that break Discord markdown or links."""
    return re.sub(r"([\\\[\]()*_`~|])", r"\\\1", text)


def escape_slack(text: str) -> str:
    """Escape the three control characters of Slack mrkdwn."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def calculator_url(model_id: str) -> str:
    """Calculator deep link, safe to place inside a markdown link."""
    encoded = quote(model_id, safe="/").replace("_", "%5F").replace("~", "%7E")
    return f"{WEBSITE_URL}/calculator.html?model={encoded}"


def format_change_line(changes: list[dict[str, Any]], style: str = "plain") -> str:
    """
    Format all changes of one model as a single line (without bullet).

    Args:
        changes: One new/removed model change, or the price changes of one model
        style: "discord" (with calculator link), "slack", "html" or "plain"
    """
    first = changes[0]
    change_type = first.get("change_type", "")
    hosted = change_type == "new_model" and len(changes) > 1
    if hosted:  # One model on several hosts: link to the cheapest one
        first = min(changes, key=launch_cost)
    model_id = str(first.get("model_id", "unknown"))

    # The full id is shown: the same model is sold by several providers
    if hosted:
        model_id_shown = model_id.split("/")[-1]
    else:
        model_id_shown = model_id

    if style == "discord":
        name = escape_discord(model_id_shown)
        if change_type != "removed_model":  # No link for removed models
            name = f"[{name}]({calculator_url(model_id)})"
    elif style == "slack":
        name = escape_slack(model_id_shown)
    elif style == "html":
        name = html.escape(model_id_shown)
    else:
        name = model_id_shown

    if hosted:
        values = [c.get("new_value") if isinstance(c.get("new_value"), dict) else {} for c in changes]
        ranges = [price_range([v.get(f"{side}_per_million") for v in values])
                  for side in ("input", "output")]
        return (f"{name}: {len(changes)} hosts, input {ranges[0]}, "
                f"output {ranges[1]} per M tokens")

    if change_type == "removed_model":
        return name

    if change_type == "new_model":
        value = first.get("new_value")
        if not isinstance(value, dict):
            return name
        prices = [format_price(value.get(f"{side}_per_million")) for side in ("input", "output")]
        unit = " per M tokens" if any(p.startswith("$") for p in prices) else ""
        return f"{name}: {prices[0]}/{prices[1]}{unit}"

    parts = []
    for change in sorted(changes, key=lambda c: str(c.get("field", ""))):
        label = str(change.get("field", "")).replace("_per_million", "").replace("_", " ")
        part = (f"{label} {format_price(change.get('old_value'))} → "
                f"{format_price(change.get('new_value'))} "
                f"{format_percent(change.get('percent_change'))}")
        parts.append(part.rstrip())
    return f"{name}: {', '.join(parts)}"


def price_range(values: list) -> str:
    """Lowest to highest price of several hosts."""
    prices = [v for v in values if is_price(v)]
    if not prices:
        return "varies"
    low, high = format_price(min(prices)), format_price(max(prices))
    text = low if low == high else f"{low} to {high}"
    return text if len(prices) == len(values) else f"{text} or varies"


def launch_cost(change: dict[str, Any]) -> float:
    """Input plus output price of a new model; unknown prices sort last."""
    value = change.get("new_value")
    value = value if isinstance(value, dict) else {}
    prices = [value.get("input_per_million"), value.get("output_per_million")]
    return sum(prices) if all(map(is_price, prices)) else math.inf


def group_new_models(entries: list[list]) -> list[list]:
    """
    Merge launches of the same model on several hosts.

    Only an identical last id segment counts, and only if it looks like a model
    name with a version: "v1.1", "3.2" or "dev" say nothing on their own.
    """
    grouped: dict[str, list] = {}
    for entry in entries:
        model_id = str(entry[0].get("model_id", "unknown"))
        name = model_id.split("/")[-1]
        specific = re.search(r"\d", name) and re.search(r"[A-Za-z]{2}", name)
        grouped.setdefault(name if specific else model_id, []).extend(entry)
    return list(grouped.values())


def min_percent() -> float:
    """Smallest price move worth listing, from ALERT_MIN_PERCENT."""
    raw = os.environ.get("ALERT_MIN_PERCENT", "").strip()
    if not raw:
        return DEFAULT_MIN_PERCENT
    try:
        value = float(raw)
    except ValueError:
        value = -1.0
    if not math.isfinite(value) or value < 0:
        print(f"⚠ ALERT_MIN_PERCENT is not a number of 0 or more, using {DEFAULT_MIN_PERCENT:g}")
        return DEFAULT_MIN_PERCENT
    return value


def is_large(changes: list[dict[str, Any]], threshold: float) -> bool:
    """True if any price of a model moved enough. No percent (from 0) is large."""
    return any(c.get("percent_change") is None or abs(c["percent_change"]) >= threshold
               for c in changes)


def importance(change: dict[str, Any]) -> float:
    """Absolute percent change; unknown sorts last."""
    percent = change.get("percent_change")
    return abs(percent) if percent is not None else -1.0


def group_changes(changelog: dict[str, Any]) -> tuple[dict[str, list], list[str]]:
    """
    Group changes for display.

    Returns:
        (groups, counted). groups maps price_decrease / price_increase /
        new_model / removed_model to a list of change lists, one per line.
        Price changes of one model are merged and filed under the direction of
        its largest change; new models are merged across hosts. counted holds
        the lines for what is only counted: small price moves and the rest.
    """
    groups: dict[str, list] = {
        "price_decrease": [], "price_increase": [], "new_model": [], "removed_model": []
    }
    by_model: dict[str, list] = {}
    other = 0

    for change in changelog.get("changes", []):
        change_type = change.get("change_type")
        if change_type in ("new_model", "removed_model"):
            groups[change_type].append([change])
        elif (change_type in ("price_increase", "price_decrease")
              and is_price(change.get("old_value")) and is_price(change.get("new_value"))):
            by_model.setdefault(str(change.get("model_id")), []).append(change)
        else:
            other += 1

    ranked = sorted(
        by_model.items(),
        key=lambda item: (-max(map(importance, item[1])), item[0])
    )
    threshold = min_percent()
    small = 0
    for _, changes in ranked:
        if is_large(changes, threshold):
            groups[max(changes, key=importance)["change_type"]].append(changes)
        else:
            small += 1
    groups["new_model"] = group_new_models(groups["new_model"])

    counted = []
    if small:
        counted.append(f"{small} smaller price change{'' if small == 1 else 's'} "
                       f"under {threshold:g}%")
    if other:
        counted.append(f"Other changes: {other}")

    return groups, counted


SECTIONS = (
    ("price_decrease", "📉 Price Decreases"),
    ("price_increase", "📈 Price Increases"),
    ("new_model", "🆕 New Models"),
    ("removed_model", "🗑️ Removed Models"),
)


def heading(changelog: dict[str, Any]) -> str:
    """Title of the message, with the days it covers if known."""
    period = changelog.get("period")
    return f"LLM price changes, {period}" if period else "LLM price changes"


def summary_text(groups: dict[str, list]) -> str:
    """One-line summary, counted in models."""
    return (f"{len(groups['price_decrease'])} price decreases, "
            f"{len(groups['price_increase'])} price increases, "
            f"{sum(map(len, groups['new_model']))} new models, "
            f"{len(groups['removed_model'])} removed")


def render_section(header: str, lines: list[str], total: int, italic: str = "") -> str:
    """A header, whole lines, and a count of the lines that are not shown."""
    out = [header, *lines]
    if total > len(lines):
        out.append(f"{italic}...and {total - len(lines)} more{italic}")
    return "\n".join(out)


def format_discord_message(changelog: dict[str, Any]) -> dict[str, Any]:
    """
    Create Discord embed format.

    Uses Discord embeds with colors:
    - Green (0x00ff00) for price decreases
    - Red (0xff0000) for price increases
    - Blue (0x0099ff) otherwise

    Args:
        changelog: Changelog data

    Returns:
        Discord webhook payload
    """
    groups, counted = group_changes(changelog)
    decreases, increases = len(groups["price_decrease"]), len(groups["price_increase"])

    if decreases > increases:
        color, emoji = 0x00ff00, "📉"
    elif increases > 0:
        color, emoji = 0xff0000, "📈"
    else:
        color, emoji = 0x0099ff, "🔔"

    sections = []  # [header, shown lines, total]
    for key, title in SECTIONS:
        entries = groups[key]
        if entries:
            limit = 5 if key == "removed_model" else 10
            lines = ["• " + format_change_line(e, "discord") for e in entries[:limit]]
            sections.append([f"**{title}:**", lines, len(entries)])

    quick_links = (
        "**🔗 Quick Links:**\n"
        f"[📊 Compare Models]({WEBSITE_URL}/compare.html) • "
        f"[🧮 Calculator]({WEBSITE_URL}/calculator.html) • "
        f"[📁 Raw Data]({WEBSITE_URL}/api.html)"
    )

    def build() -> str:
        parts = [f"{emoji} **{heading(changelog)}**"]
        parts += [render_section(*section) for section in sections]
        parts += counted
        parts.append(quick_links)
        return "\n\n".join(parts)

    # Too long: drop whole lines (least important first) from the longest section
    description = build()
    while len(description) > DISCORD_LIMIT and any(s[1] for s in sections):
        max(reversed(sections), key=lambda s: len(s[1]))[1].pop()
        description = build()

    embed = {
        "title": "LLM Price Tracker: Daily Summary",
        "description": description,
        "url": f"{WEBSITE_URL}/changelog.html",
        "color": color,
        "footer": {
            "text": "Click title for full changelog • LLM Price Tracker"
        },
        "timestamp": changelog.get("generated_at", datetime.now(timezone.utc).isoformat())
    }

    return {
        "embeds": [embed]
    }


def format_slack_message(changelog: dict[str, Any]) -> dict[str, Any]:
    """
    Create Slack Block Kit format.

    Args:
        changelog: Changelog data

    Returns:
        Slack webhook payload
    """
    groups, counted = group_changes(changelog)

    def section(text: str) -> dict[str, Any]:
        return {"type": "section", "text": {"type": "mrkdwn", "text": text}}

    blocks = [
        {
            "type": "header",
            "text": {"type": "plain_text", "text": f"🔔 {heading(changelog)}", "emoji": True}
        },
        section(f"*Summary:* {summary_text(groups)}"),
        {"type": "divider"}
    ]

    for key, title in SECTIONS:
        entries = groups[key]
        if not entries:
            continue
        header = f"*{title}:*"
        lines = ["• " + format_change_line(e, "slack") for e in entries[:8]]
        text = render_section(header, lines, len(entries), "_")
        while len(text) > SLACK_SECTION_LIMIT and lines:
            lines.pop()
            text = render_section(header, lines, len(entries), "_")
        blocks.append(section(text))

    if counted:
        blocks.append(section("\n".join(counted)))

    blocks.append({"type": "divider"})
    blocks.append({
        "type": "context",
        "elements": [
            {
                "type": "mrkdwn",
                "text": f"<{WEBSITE_URL}/changelog.html|View full changelog>"
            }
        ]
    })

    return {"blocks": blocks}


def format_email(changelog: dict[str, Any]) -> tuple[str, str]:
    """
    Create HTML email body for Buttondown.

    Args:
        changelog: Changelog data

    Returns:
        Tuple of (subject, html_body)
    """
    groups, counted = group_changes(changelog)
    total = len({(c.get("model_id"), c.get("field")
                  if c.get("change_type") not in ("price_increase", "price_decrease") else "price")
                 for c in changelog.get("changes", [])})

    subject = f"🔔 {heading(changelog)}: {total} change{'' if total == 1 else 's'}"

    html_parts = [
        f"<h2>🔔 {heading(changelog)}</h2>",
        f"<p><strong>Summary:</strong> {summary_text(groups)}</p>",
        "<hr>"
    ]

    for key, title in SECTIONS:
        entries = groups[key]
        if not entries:
            continue
        html_parts.append(f"<h3>{title}</h3><ul>")
        html_parts += [f"<li>{format_change_line(e, 'html')}</li>" for e in entries[:15]]
        if len(entries) > 15:
            html_parts.append(f"<li><em>...and {len(entries) - 15} more</em></li>")
        html_parts.append("</ul>")

    html_parts += [f"<p>{line}</p>" for line in counted]

    html_parts.extend([
        "<hr>",
        f"<p><a href='{WEBSITE_URL}/changelog.html'>View full changelog</a></p>",
        "<p><small>You're receiving this because you subscribed to LLM Price Tracker alerts.</small></p>"
    ])

    return subject, "\n".join(html_parts)


def retry_delay(response: httpx.Response, attempt: int) -> float:
    """Seconds to wait: Retry-After if given, else exponential backoff; capped."""
    delay = float(2 ** (attempt - 1))
    header = response.headers.get("Retry-After")
    if header:
        try:
            delay = float(header)
        except ValueError:
            try:
                delay = (parsedate_to_datetime(header) - datetime.now(timezone.utc)).total_seconds()
            except (TypeError, ValueError):
                pass
    return min(max(delay, 0.0), MAX_RETRY_WAIT)


def error_code(response: httpx.Response) -> str:
    """The API's short machine-readable error code, if the body has one."""
    try:
        code = str(response.json()["code"])
    except (ValueError, KeyError, TypeError):
        return ""
    return f" ({code})" if re.fullmatch(r"[a-z_]{1,60}", code) else ""


def post(name: str, url: str, payload: dict[str, Any],
         headers: Optional[dict[str, str]] = None) -> bool:
    """
    POST a payload, retrying on 429 and 5xx.

    Only status codes and exception class names are printed: httpx messages
    contain the URL, which for webhooks is the secret.
    """
    try:
        with httpx.Client(timeout=REQUEST_TIMEOUT) as client:
            for attempt in range(1, MAX_ATTEMPTS + 1):
                response = client.post(url, json=payload, headers=headers)
                status = response.status_code
                if response.is_success:
                    print(f"✓ {name} notification sent successfully")
                    return True
                if (status == 429 or status >= 500) and attempt < MAX_ATTEMPTS:
                    delay = retry_delay(response, attempt)
                    print(f"⚠ {name}: HTTP {status}, retrying in {delay:.0f}s")
                    time.sleep(delay)
                    continue
                print(f"❌ Failed to send {name} notification: HTTP {status}{error_code(response)}")
                return False
    except Exception as e:  # includes httpx.InvalidURL, which is not an HTTPError
        print(f"❌ Failed to send {name} notification: {type(e).__name__}")
    return False


def channel_secret(channel: str) -> str:
    """Webhook URL or API key of a channel; empty if not configured."""
    names = {
        # WEBHOOK_URL is the user's secret name, DISCORD_WEBHOOK_URL the spec name
        "discord": ("WEBHOOK_URL", "DISCORD_WEBHOOK_URL"),
        "slack": ("SLACK_WEBHOOK_URL",),
        "email": ("BUTTONDOWN_API_KEY",),
    }[channel]
    for name in names:
        value = os.environ.get(name, "").strip()
        if value:
            return value
    return ""


def email_enabled() -> bool:
    """Email reaches every subscriber, so it is opt-in."""
    return os.environ.get("BUTTONDOWN_SEND", "").strip().lower() == "true"


def send_discord(message: dict[str, Any]) -> bool:
    """Send message to Discord webhook. Returns True if successful."""
    return post("Discord", channel_secret("discord"), message)


def send_slack(message: dict[str, Any]) -> bool:
    """Send message to Slack webhook. Returns True if successful."""
    return post("Slack", channel_secret("slack"), message)


def send_email(changelog: dict[str, Any]) -> bool:
    """Send email via Buttondown API. Returns True if successful."""
    subject, body = format_email(changelog)
    return post(
        "Email",
        BUTTONDOWN_URL,
        {
            "subject": subject,
            "body": body,
            "status": "about_to_send"  # Sends to all subscribers
        },
        headers={
            "Authorization": f"Token {channel_secret('email')}",
            # Required by Buttondown to confirm that a key really may send:
            # https://buttondown.com/changelog/safer-email-api-defaults
            "X-Buttondown-Live-Dangerously": "true",
        },
    )


def create_test_changelog() -> dict[str, Any]:
    """
    Create a dummy changelog for testing Discord webhook.
    
    Returns:
        Test changelog with sample price changes
    """
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "period": "test message",
        "changes": [
            {
                "model_id": "openai/gpt-4o",
                "change_type": "price_decrease",
                "field": "input_per_million",
                "old_value": 5.00,
                "new_value": 2.50,
                "percent_change": -50.0,
                "detected_at": datetime.now(timezone.utc).isoformat()
            },
            {
                "model_id": "anthropic/claude-3-5-sonnet",
                "change_type": "price_decrease",
                "field": "output_per_million",
                "old_value": 15.00,
                "new_value": 12.00,
                "percent_change": -20.0,
                "detected_at": datetime.now(timezone.utc).isoformat()
            },
            {
                "model_id": "google/gemini-2-pro",
                "change_type": "new_model",
                "new_value": {
                    "input_per_million": 1.25,
                    "output_per_million": 5.00
                },
                "detected_at": datetime.now(timezone.utc).isoformat()
            }
        ],
        "summary": {
            "price_increases": 0,
            "price_decreases": 2,
            "new_models": 1,
            "removed_models": 0
        }
    }


def has_news(changelog: dict[str, Any]) -> bool:
    """False if nothing would be listed; prints why the alert is skipped."""
    groups, counted = group_changes(changelog)
    if any(groups.values()):
        return True
    reason = "; ".join(counted) or "the changes cancelled each other out"
    print(f"ℹ Nothing worth an alert ({reason}), not sending")
    return False


def print_payloads(changelog: dict[str, Any]) -> None:
    """Show what would be sent, without sending anything."""
    if not has_news(changelog):
        return
    subject, body = format_email(changelog)
    for title, payload in (("Discord", format_discord_message(changelog)),
                           ("Slack", format_slack_message(changelog))):
        print(f"\n----- {title} -----")
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    print(f"\n----- Email -----\nSubject: {subject}\n{body}")


def period_text(base: date, end: date) -> str:
    """The days covered by the changes from the end of base to the end of end."""
    first = base + timedelta(days=1)
    last_text = f"{end:%B} {end.day}, {end.year}"
    return last_text if first >= end else f"{first:%B} {first.day} to {last_text}"


def pick_days(days: list[date], last_sent: Optional[date], today: date) -> Optional[tuple[date, date]]:
    """
    Choose the two snapshots to compare for a channel.

    Args:
        days: Days that have a snapshot, oldest first
        last_sent: Last day the channel was told about, None for a new channel
        today: Still running, so never summarized

    Returns:
        (base, end), or None if there is no finished day the channel is missing
    """
    finished = [day for day in days if day < today]
    if len(finished) < 2:
        return None
    end = finished[-1]
    if last_sent is None:
        return finished[-2], end
    if last_sent >= end:
        return None
    start = max(last_sent, end - MAX_CATCH_UP)
    return max((day for day in finished if day <= start), default=finished[0]), end


def build_digest(snapshots: dict[date, Path], base: date, end: date) -> dict[str, Any]:
    """Net changes between two daily snapshots, as a changelog."""
    changes = detect_price_changes(load_json(snapshots[base]), load_json(snapshots[end]))
    return {**generate_changelog(changes), "period": period_text(base, end)}


def deliver(changelogs: dict[str, dict[str, Any]],
            on_done: Callable[[str], None]) -> dict[str, str]:
    """
    Send each channel its changelog; one failure never stops the others.

    Returns "sent", "skipped" (nothing worth sending: handled) or "failed".
    """
    senders = {
        "discord": lambda changelog: send_discord(format_discord_message(changelog)),
        "slack": lambda changelog: send_slack(format_slack_message(changelog)),
        "email": send_email,
    }
    results = {}
    for channel, changelog in changelogs.items():
        try:
            if not has_news(changelog):
                results[channel] = "skipped"
            else:
                results[channel] = "sent" if senders[channel](changelog) else "failed"
        except Exception as e:
            print(f"❌ Failed to build {channel} notification: {type(e).__name__}")
            results[channel] = "failed"
        if results[channel] != "failed":
            on_done(channel)
    return results


def main(argv: Optional[list[str]] = None) -> int:
    """
    Main entry point for the alert sender.

    Workflow:
    1. Find the finished days each configured channel has not been told about
    2. Send it one summary of them (or test data with --test)
    3. Record the last day sent per channel in data/alerts.json

    Usage:
        python send_alerts.py                       # Send the summaries that are due
        python send_alerts.py --test                # Send dummy test notification
        python send_alerts.py --dry-run             # Print the last finished day, send nothing
        python send_alerts.py --dry-run --file X    # Same, for a changelog file

    Returns:
        1 if any configured channel failed, else 0
    """
    parser = argparse.ArgumentParser(
        description="Send LLM Price Tracker alerts to Discord, Slack, and Email"
    )
    parser.add_argument(
        "--test",
        action="store_true",
        help="Send a dummy test notification to verify webhook configuration"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the payloads without sending or writing anything"
    )
    parser.add_argument(
        "--file",
        type=Path,
        help="Changelog to preview (only with --dry-run)"
    )
    args = parser.parse_args(argv)
    if args.file and not args.dry_run:
        parser.error("--file can only be used with --dry-run")

    print("=" * 60)
    print("LLM Price Tracker - Alert Sender")
    if args.test:
        print("🧪 TEST MODE - Using dummy changelog data")
    print(f"Started at: {datetime.now(timezone.utc).isoformat()}")
    print("=" * 60)

    now = datetime.now(timezone.utc)
    snapshots = dict(list_snapshots())
    days = sorted(snapshots)

    if args.dry_run:
        if args.file:
            changelog = load_json(args.file)
        else:
            span = pick_days(days, None, now.date())
            if span is None:
                print("\n⚠ No finished day to summarize yet")
                return 0
            changelog = build_digest(snapshots, *span)
        print(f"✓ {heading(changelog)}: {changelog.get('summary', {})}")
        print_payloads(changelog)
        print("\n✓ Dry run: nothing was sent")
        return 0

    configured = []
    for channel in CHANNELS:
        if args.test and channel == "email":
            print("⚠ Skipping email in test mode to avoid spamming subscribers")
        elif channel == "email" and channel_secret(channel) and not email_enabled():
            print("⚠ email: key is set, but BUTTONDOWN_SEND is not \"true\", skipping")
        elif channel_secret(channel):
            configured.append(channel)
        else:
            print(f"⚠ {channel}: not configured")

    if not configured:
        print("\n⚠ No notification channel configured, nothing sent")
        return 0

    # {"last_sent": {"discord": "2026-12-22"}}. An unreadable file fails the run
    # on purpose: starting over could send a summary twice.
    state = load_json(STATE_PATH) if STATE_PATH.exists() else {}
    last_sent = state.setdefault("last_sent", {})

    changelogs, ends = {}, {}
    if args.test:
        changelogs = {channel: create_test_changelog() for channel in configured}
    else:
        digests = {}
        for channel in configured:
            last = last_sent.get(channel)
            span = pick_days(days, date.fromisoformat(last) if last else None, now.date())
            if span is None:
                print(f"✓ {channel}: up to date (last summary: {last or 'none'})")
                continue
            if span not in digests:
                digests[span] = build_digest(snapshots, *span)
                print(f"✓ {heading(digests[span])}: {digests[span]['summary']}")
            changelogs[channel], ends[channel] = digests[span], span[1]
        if not changelogs:
            print("\n✓ No summary is due")
            return 0

    def record(channel: str) -> None:
        if not args.test:
            # Saved after each send, so a later crash cannot cause a re-send
            last_sent[channel] = ends[channel].isoformat()
            save_json(STATE_PATH, state)

    print("\n📤 Sending notifications...")
    results = deliver(changelogs, record)

    failed = [c for c, result in results.items() if result == "failed"]
    skipped = sum(result == "skipped" for result in results.values())

    print("\n" + "=" * 60)
    print(f"Alert sending completed: {len(results) - len(failed) - skipped} sent, "
          f"{skipped} skipped, {len(failed)} failed")
    if failed:
        print(f"❌ Failed channels: {', '.join(failed)}")
    if args.test:
        print("🧪 This was a TEST notification with dummy data")
    print("=" * 60)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
