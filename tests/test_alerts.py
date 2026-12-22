"""Tests for scripts/send_alerts.py. Nothing here touches the network."""

import json
import re
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import detect_changes as dc  # noqa: E402
import send_alerts as sa  # noqa: E402

DISCORD = "https://discord.test/api/webhooks/1/DISCORD-SECRET"
SLACK = "https://slack.test/services/SLACK-SECRET"
REAL_CLIENT = httpx.Client


def price(model_id, field="input", old=2.0, new=1.0, percent=-50.0):
    return {
        "model_id": model_id,
        "change_type": "price_increase" if (new or 0) > (old or 0) else "price_decrease",
        "field": f"{field}_per_million",
        "old_value": old,
        "new_value": new,
        "percent_change": percent,
    }


def new_model(model_id, inp=1.0, out=2.0):
    return {
        "model_id": model_id, "change_type": "new_model", "field": "model",
        "new_value": {"input_per_million": inp, "output_per_million": out},
    }


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    """No real secrets, no real data directory, no sleeping."""
    for name in ("WEBHOOK_URL", "DISCORD_WEBHOOK_URL", "SLACK_WEBHOOK_URL", "BUTTONDOWN_API_KEY",
                 "BUTTONDOWN_SEND", "ALERT_MIN_PERCENT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(sa, "STATE_PATH", tmp_path / "alerts.json")
    monkeypatch.setattr(dc, "HISTORY_DIR", tmp_path / "history")

    def refuse(request):
        raise AssertionError("unexpected request")

    set_transport(monkeypatch, refuse)
    sleeps = []
    monkeypatch.setattr(sa.time, "sleep", sleeps.append)
    return sleeps


def set_transport(monkeypatch, handler):
    monkeypatch.setattr(
        sa.httpx, "Client",
        lambda **kwargs: REAL_CLIENT(transport=httpx.MockTransport(handler), **kwargs))


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def all_text(changelog):
    subject, body = sa.format_email(changelog)
    slack = [b["text"]["text"] for b in sa.format_slack_message(changelog)["blocks"] if "text" in b]
    return sa.format_discord_message(changelog)["embeds"][0]["description"], "\n".join(slack), body


@pytest.mark.parametrize("value,expected", [
    (None, "varies"), (-1000000, "varies"), (0, "free"), (0.005, "$0.0050"), (2.5, "$2.50")])
def test_format_price(value, expected):
    assert sa.format_price(value) == expected


def test_null_and_negative_values():
    changelog = {"changes": [
        new_model("a/variable", None, -1000000),
        new_model("a/free", 0, 0),
        price("a/zero", old=0, new=1.0, percent=None),
        price("a/sentinel", old=-1000000, new=1.0, percent=-100.0),
    ]}
    for text in all_text(changelog):
        assert "varies/varies" in text
        assert "free/free" in text
        assert "free → $1.00" in text and "%" not in text
        assert "sentinel" not in text and "Other changes: 1" in text
        assert "$-" not in text


def test_lines_combined_full_id_and_ordered():
    changelog = {"changes": [
        price("aws/claude", "input", percent=-10.0),
        price("aws/claude", "output", percent=-20.0),
        price("vertex/claude", percent=-60.0),
        {"model_id": "x/y", "change_type": "context_change", "field": "context_window"},
        {"model_id": "x/z", "change_type": "pricing_change", "field": "input_per_million"},
        {"model_id": "gone/model", "change_type": "removed_model", "old_value": {}},
    ]}
    for text in all_text(changelog):
        assert text.index("vertex/claude") < text.index("aws/claude")
        line = next(l for l in text.splitlines() if "aws/claude" in l)
        assert "input $2.00" in line and "output $2.00" in line
        assert "Other changes: 2" in text
        assert "gone/model" in text and "x/y" not in text


def test_discord_drops_whole_lines_and_counts():
    long = "provider/" + "m" * 120
    changelog = {"changes":
                 [price(f"{long}{i}") for i in range(30)]
                 + [price(f"{long}up{i}", old=1.0, new=2.0, percent=100.0) for i in range(30)]
                 + [new_model(f"{long}new{i}") for i in range(30)]}
    text = sa.format_discord_message(changelog)["embeds"][0]["description"]
    assert len(text) <= sa.DISCORD_LIMIT
    assert text.endswith("/api.html)")
    for block in text.split("\n\n")[1:-1]:
        lines = block.splitlines()[1:]
        shown = [l for l in lines if l.startswith("• ")]
        assert all(re.match(r"• \[.+\]\(https://\S+\): ", l) for l in shown)
        assert lines[-1] == f"...and {30 - len(shown)} more"


def test_slack_sections_within_limit():
    changelog = {"changes": [new_model("p/" + "&" * 200 + str(i)) for i in range(20)]}
    blocks = sa.format_slack_message(changelog)["blocks"]
    text = next(b["text"]["text"] for b in blocks if "New Models" in b.get("text", {}).get("text", ""))
    shown = text.count("• ")
    assert len(text) <= 3000 and 0 < shown < 8
    assert text.endswith(f"_...and {20 - shown} more_")
    assert all(l.endswith("per M tokens") for l in text.splitlines()[1:-1])
    assert blocks[-1]["elements"][0]["text"].startswith(f"<{sa.WEBSITE_URL}/changelog.html|")


def test_escaping():
    changelog = {"changes": [new_model("p/a[b](c)*_`~<d>&")]}
    discord, slack, email = all_text(changelog)
    assert r"[p/a\[b\]\(c\)\*\_\`\~<d>&](" in discord
    url = re.search(r"\]\((https://[^\s)]+calculator\.html\?model=[^\s)]+)\)", discord).group(1)
    assert not set("[]()*_`~") & set(url)
    assert httpx.URL(url).params["model"] == "p/a[b](c)*_`~<d>&"
    assert "&lt;d&gt;&amp;" in slack and "<d>" not in slack
    assert "&lt;d&gt;&amp;" in email and "<d>" not in email


@pytest.mark.parametrize("failure", ["status", "transport", "invalid_url"])
def test_secrets_never_printed(monkeypatch, capsys, failure):
    url = "https://discord.test:bad/SECRET" if failure == "invalid_url" else DISCORD
    monkeypatch.setenv("WEBHOOK_URL", url)

    def handler(request):
        if failure == "transport":
            raise httpx.ConnectError(f"cannot reach {request.url}")
        return httpx.Response(500, text=str(request.url))

    set_transport(monkeypatch, handler)
    assert sa.send_discord({}) is False
    output = capsys.readouterr()
    assert "Failed" in output.out
    assert "SECRET" not in output.out + output.err


@pytest.mark.parametrize("status,header,waits", [
    (429, "7", [7.0]), (429, "9999", [sa.MAX_RETRY_WAIT]), (502, None, [1.0])])
def test_retry(monkeypatch, isolated, status, header, waits):
    monkeypatch.setenv("WEBHOOK_URL", DISCORD)
    headers = {"Retry-After": header} if header else {}
    replies = [httpx.Response(status, headers=headers), httpx.Response(204)]
    set_transport(monkeypatch, lambda r: replies.pop(0))
    assert sa.send_discord({}) is True
    assert isolated == waits


def test_retry_gives_up(monkeypatch, isolated):
    monkeypatch.setenv("WEBHOOK_URL", DISCORD)
    set_transport(monkeypatch, lambda r: httpx.Response(503))
    assert sa.send_discord({}) is False
    assert isolated == [1.0, 2.0, 4.0]


def test_buttondown_request(monkeypatch):
    monkeypatch.setenv("BUTTONDOWN_API_KEY", "key")
    monkeypatch.setenv("BUTTONDOWN_SEND", "true")
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(201)

    set_transport(monkeypatch, handler)
    assert sa.send_email({"changes": [price("a/b")]}) is True
    assert str(seen[0].url) == "https://api.buttondown.com/v1/emails"
    assert seen[0].headers["X-Buttondown-Live-Dangerously"] == "true"
    assert json.loads(seen[0].content)["status"] == "about_to_send"


def test_test_mode_skips_email_and_writes_nothing(monkeypatch, tmp_path):
    monkeypatch.setenv("WEBHOOK_URL", DISCORD)
    monkeypatch.setenv("BUTTONDOWN_API_KEY", "key")
    monkeypatch.setenv("BUTTONDOWN_SEND", "true")
    hosts = []

    def handler(request):
        hosts.append(request.url.host)
        return httpx.Response(204)

    set_transport(monkeypatch, handler)
    assert sa.main(["--test"]) == 0
    assert hosts == ["discord.test"]
    assert not list(tmp_path.iterdir())


def move(model, percent, field="input"):
    return price(model, field, old=1.0, new=1.0 + (percent or 1) / 100, percent=percent)


def test_small_moves_are_only_counted(monkeypatch):
    changelog = {"changes": [
        move("big/a", 1.0), move("big/a", -5.0, "output"),
        move("small/b", 4.9), move("small/c", -0.5), move("from/zero", None),
    ]}
    for text in all_text(changelog):
        assert "big/a" in text and "input" in text and "output" in text
        assert "from/zero" in text
        assert "small/" not in text
        assert "2 smaller price changes under 5%" in text
    monkeypatch.setenv("ALERT_MIN_PERCENT", "0")
    for text in all_text(changelog):
        assert "small/b" in text and "small/c" in text and "smaller" not in text


@pytest.mark.parametrize("raw,expected,warns", [
    ("", 5.0, False), ("0", 0.0, False), ("12.5", 12.5, False),
    ("five", 5.0, True), ("-1", 5.0, True), ("nan", 5.0, True), ("inf", 5.0, True)])
def test_min_percent(monkeypatch, capsys, raw, expected, warns):
    monkeypatch.setenv("ALERT_MIN_PERCENT", raw)
    assert sa.min_percent() == expected
    assert ("ALERT_MIN_PERCENT" in capsys.readouterr().out) is warns


def test_new_models_grouped_across_hosts():
    changelog = {"changes": [
        new_model("aws/llama-9", 2.0, 4.0),
        new_model("bedrock/eu/llama-9", 1.0, 4.0),
        new_model("x/llama-9", None, 4.0),
        new_model("y/llama-9:free", 0, 0),
        new_model("fal/flux/v1.1"), new_model("fal/other/v1.1"),
        new_model("a/dev"), new_model("b/dev"),
    ]}
    for text in all_text(changelog):
        assert "3 hosts, input $1.00 to $2.00 or varies, output $4.00 per M tokens" in text
        for untouched in ("y/llama-9:free", "fal/flux/v1.1", "fal/other/v1.1", "a/dev", "b/dev"):
            assert untouched in text
    discord, slack, email = all_text(changelog)
    assert "• [llama-9](" in discord and "model=bedrock/eu/llama-9)" in discord
    assert "8 new models" in slack and "8 new models" in email
    assert ": 8 changes" in sa.format_email(changelog)[0]


# --- Daily summary -----------------------------------------------------------

TODAY = datetime.now(timezone.utc).date()


def ago(days):
    return TODAY - timedelta(days=days)


def snapshot(days_ago, **prices):
    """Write the snapshot of a day: model name -> input price."""
    dc.save_json(dc.HISTORY_DIR / f"{ago(days_ago):%Y/%m/%d}.json", {"models": {
        f"p/{name}": {"price_status": "x", "pricing": {"input_per_million": p, "output_per_million": 1.0}}
        for name, p in prices.items()}}, compact=True)


@pytest.fixture
def channels(monkeypatch):
    """Discord and Slack are configured; returns the sent bodies and per-host status."""
    monkeypatch.setenv("WEBHOOK_URL", DISCORD)
    monkeypatch.setenv("SLACK_WEBHOOK_URL", SLACK)
    sent, status = [], {}

    def handler(request):
        code = status.get(request.url.host, 200)
        if code == 200:
            sent.append((request.url.host.split(".")[0], json.loads(request.content)))
        return httpx.Response(code)

    set_transport(monkeypatch, handler)
    return sent, status


def state():
    return read(sa.STATE_PATH)["last_sent"]


def test_one_summary_per_day_with_net_changes(channels):
    sent, _ = channels
    snapshot(2, a=1.0, b=1.0)
    snapshot(1, a=2.0, b=1.0)
    snapshot(0, a=2.0, b=9.0)  # Today is not over: b is not reported yet
    assert sa.main([]) == 0
    assert [host for host, _ in sent] == ["discord", "slack"]
    text = sent[0][1]["embeds"][0]["description"]
    assert "p/a" in text and "p/b" not in text and str(ago(1).year) in text
    assert state() == {"discord": str(ago(1)), "slack": str(ago(1))}
    before = sa.STATE_PATH.read_bytes()
    assert sa.main([]) == 0
    assert len(sent) == 2 and sa.STATE_PATH.read_bytes() == before


def test_failed_channel_catches_up_with_net_changes(channels, monkeypatch, capsys):
    sent, status = channels
    snapshot(3, a=1.0, b=1.0)
    snapshot(2, a=2.0, b=5.0)
    snapshot(1, a=4.0, b=1.0)
    dc.save_json(sa.STATE_PATH, {"last_sent": {"discord": str(ago(3)), "slack": str(ago(2))}, "x": 1})
    status["discord.test"] = 404
    assert sa.main([]) == 1
    assert [host for host, _ in sent] == ["slack"]
    assert state() == {"discord": str(ago(3)), "slack": str(ago(1))}
    status.clear()
    assert sa.main([]) == 0
    assert [host for host, _ in sent] == ["slack", "discord"]
    text = sent[1][1]["embeds"][0]["description"]
    assert "$1.00 → $4.00" in text and "p/b" not in text  # b came back to its old price
    assert " to " in text.splitlines()[0]
    assert read(sa.STATE_PATH)["x"] == 1
    assert "SECRET" not in capsys.readouterr().out


@pytest.mark.parametrize("days,last,expected", [
    ([0], None, None), ([1, 0], None, None),        # Nothing to compare yet
    ([3, 2, 1, 0], None, (2, 1)),                   # New channel: one day only
    ([3, 2, 1, 0], 1, None), ([3, 2, 1, 0], 0, None),
    ([4, 2, 1], 3, (4, 1)),                         # No snapshot on the last day sent
    ([5, 4], 4, None),                              # Scraper down: nothing new
    ([30, 9, 8, 1], 30, (8, 1)),                    # Off for long: at most 7 days
    ([3, 2, 1], 5, (3, 1)),
])
def test_pick_days(days, last, expected):
    result = sa.pick_days([ago(d) for d in days], None if last is None else ago(last), TODAY)
    assert result == (expected and tuple(map(ago, expected)))


def test_period_text():
    assert sa.period_text(date(2026, 12, 21), date(2026, 12, 22)) == "December 22, 2026"
    assert sa.period_text(date(2026, 12, 30), date(2027, 1, 1)) == "December 31 to January 1, 2027"


def test_quiet_day_is_recorded_without_a_message(channels, capsys):
    sent, _ = channels
    snapshot(2, a=1.0)
    snapshot(1, a=1.01)
    assert sa.main([]) == 0
    assert not sent and state() == {"discord": str(ago(1)), "slack": str(ago(1))}
    out = capsys.readouterr().out
    assert "1 smaller price change under 5%" in out and "0 sent, 2 skipped, 0 failed" in out


def test_unreadable_state_sends_nothing(channels):
    sent, _ = channels
    snapshot(2, a=1.0)
    snapshot(1, a=2.0)
    sa.STATE_PATH.write_text("{", encoding="utf-8")
    with pytest.raises(json.JSONDecodeError):
        sa.main([])
    assert not sent


def test_nothing_is_recorded_without_a_channel_or_email_opt_in(monkeypatch):
    monkeypatch.setenv("BUTTONDOWN_API_KEY", "key")  # default transport refuses requests
    snapshot(2, a=1.0)
    snapshot(1, a=2.0)
    assert sa.main([]) == 0
    assert not sa.STATE_PATH.exists()


def test_dry_run_sends_and_writes_nothing(channels, capsys):
    sent, _ = channels
    snapshot(2, a=1.0)
    snapshot(1, a=2.0)
    assert sa.main(["--dry-run"]) == 0
    assert not sent and not sa.STATE_PATH.exists()
    out = capsys.readouterr().out
    assert "p/a" in out and "SECRET" not in out
