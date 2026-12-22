"""Tests for scripts/send_alerts.py. Nothing here touches the network."""

import json
import re
import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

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
    monkeypatch.setattr(sa, "CHANGELOG_DIR", tmp_path)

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


def write_latest(tmp_path, **extra):
    data = {"changes": [price("p/modèle")], "summary": {"price_decreases": 1}, **extra}
    path = tmp_path / "latest.json"
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return path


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


def test_nothing_configured_leaves_file_alone(tmp_path):
    path = write_latest(tmp_path)
    before = path.read_bytes()
    assert sa.main([]) == 0
    assert path.read_bytes() == before


def test_partial_failure_then_retry(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("WEBHOOK_URL", DISCORD)
    monkeypatch.setenv("SLACK_WEBHOOK_URL", SLACK)
    path = write_latest(tmp_path, custom="kept")
    calls, slack_up = [], False

    def handler(request):
        calls.append(request.url.host)
        ok = request.url.host == "discord.test" or slack_up
        return httpx.Response(204 if ok else 404)

    set_transport(monkeypatch, handler)
    assert sa.main([]) == 1
    data = read(path)
    assert data["notified_channels"] == ["discord"] and "notified" not in data

    calls.clear()
    slack_up = True
    assert sa.main([]) == 0
    assert calls == ["slack.test"]
    data = read(path)
    assert data["notified"] is True and data["notified_at"]
    assert data["notified_channels"] == ["discord", "slack"]
    assert data["custom"] == "kept"
    assert "modèle" in path.read_text(encoding="utf-8")
    assert "SECRET" not in capsys.readouterr().out


def test_first_channel_failing_does_not_stop_others(monkeypatch, tmp_path):
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", DISCORD)
    monkeypatch.setenv("SLACK_WEBHOOK_URL", SLACK)
    path = write_latest(tmp_path)
    set_transport(monkeypatch, lambda r: httpx.Response(400 if r.url.host == "discord.test" else 200))
    assert sa.main([]) == 1
    assert read(path)["notified_channels"] == ["slack"]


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


def test_dry_run_sends_and_writes_nothing(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("WEBHOOK_URL", DISCORD)
    path = write_latest(tmp_path, notified=True)
    before = path.read_bytes()
    assert sa.main(["--dry-run"]) == 0
    assert path.read_bytes() == before
    out = capsys.readouterr().out
    assert "p/modèle" in out and "SECRET" not in out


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


def test_email_needs_explicit_opt_in(monkeypatch, tmp_path):
    monkeypatch.setenv("BUTTONDOWN_API_KEY", "key")  # default transport refuses requests
    path = write_latest(tmp_path)
    before = path.read_bytes()
    assert sa.main([]) == 0
    assert path.read_bytes() == before


def test_undelivered_changes_are_added_per_channel():
    def move(model, old, new):
        kind = "price_increase" if new > old else "price_decrease"
        return {"model_id": model, "field": "input_per_million", "change_type": kind,
                "old_value": old, "new_value": new, "percent_change": 1}

    changelog = {
        "changes": [move("a", 2, 4), move("b", 5, 1)],
        "undelivered": [{"notified_channels": ["slack"], "changes": [move("a", 1, 2), move("b", 1, 5), move("c", 1, 2)]}],
    }
    discord = {c["model_id"]: c for c in sa.changes_for(changelog, "discord")["changes"]}
    assert set(discord) == {"a", "c"}  # b went back to its old price
    assert (discord["a"]["old_value"], discord["a"]["new_value"], discord["a"]["percent_change"]) == (1, 4, 300)
    assert sa.changes_for(changelog, "slack") is changelog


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


def test_alert_with_only_small_moves_is_skipped_and_marked(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("WEBHOOK_URL", DISCORD)  # default transport refuses requests
    monkeypatch.setenv("SLACK_WEBHOOK_URL", SLACK)
    changes = [move("a/b", 1.0), {"model_id": "c/d", "change_type": "context_change",
                                   "field": "context_window"}]
    path = write_latest(tmp_path)
    path.write_text(json.dumps({"changes": changes}), encoding="utf-8")
    assert sa.main([]) == 0
    data = read(path)
    assert data["notified"] is True and data["notified_channels"] == ["discord", "slack"]
    out = capsys.readouterr().out
    assert "1 smaller price change under 5%; Other changes: 1" in out
    assert "0 sent, 2 skipped, 0 failed" in out


def test_skip_is_decided_per_channel(monkeypatch, tmp_path):
    monkeypatch.setenv("WEBHOOK_URL", DISCORD)
    monkeypatch.setenv("SLACK_WEBHOOK_URL", SLACK)
    path = write_latest(tmp_path)
    path.write_text(json.dumps({
        "changes": [move("a/b", 1.0)],
        "undelivered": [{"notified_channels": ["discord"], "changes": [new_model("x/new-1")]}],
    }), encoding="utf-8")
    hosts = []

    def handler(request):
        hosts.append(request.url.host)
        return httpx.Response(200)

    set_transport(monkeypatch, handler)
    assert sa.main([]) == 0
    assert hosts == ["slack.test"]
    assert read(path)["notified"] is True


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
    assert "8 changes detected" in sa.format_email(changelog)[0]


def test_undelivered_changes_never_hide_a_real_move():
    def view(before, after):
        changelog = {"changes": [after], "undelivered": [{"notified_channels": [], "changes": [before]}]}
        return sa.changes_for(changelog, "discord")["changes"]

    base = {"model_id": "a", "field": "input_per_million"}
    drop = {**base, "change_type": "price_decrease", "old_value": 0.3, "new_value": 0.1, "percent_change": -66.67}
    schedule = {**base, "change_type": "pricing_change", "old_value": 0.1, "new_value": 0.3, "percent_change": None}
    assert view(schedule, drop) == [drop]

    removed = {"model_id": "a", "field": "model", "change_type": "removed_model", "old_value": {"input_per_million": 1}}
    added = {"model_id": "a", "field": "model", "change_type": "new_model", "new_value": {"input_per_million": 3}}
    assert view(removed, added) == [added]
    assert view(removed, {**added, "new_value": {"input_per_million": 1}}) == []
    assert view(added, removed) == []
