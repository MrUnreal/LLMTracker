"""Tests for the data pipeline. Nothing here touches the network or data/."""

import json
import sys
from datetime import datetime, timedelta, timezone

import httpx
import pytest

import backfill_changelog
import detect_changes as dc
import normalize
import scrape

REAL_CLIENT = httpx.Client
TODAY = datetime.now(timezone.utc).date()


# --- scrape.py ---------------------------------------------------------------

@pytest.fixture
def server(monkeypatch):
    """Serve queued responses (or raise queued errors) and record the sleeps."""
    queue, sleeps = [], []
    
    def handler(request):
        reply = queue.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply
    
    monkeypatch.setattr(
        scrape.httpx, "Client",
        lambda **kwargs: REAL_CLIENT(transport=httpx.MockTransport(handler), **kwargs)
    )
    monkeypatch.setattr(scrape.time, "sleep", sleeps.append)
    return queue, sleeps


def test_fetch_retries_transient_failures_with_backoff(server):
    queue, sleeps = server
    queue += [
        httpx.ConnectError("down"), httpx.Response(429), httpx.Response(503),
        httpx.Response(200, json={"ok": 1}),
    ]
    assert scrape.fetch_json("https://x.test") == {"ok": 1}
    assert sleeps == [2, 4, 8]


def test_fetch_gives_up_after_max_attempts(server):
    queue, sleeps = server
    queue += [httpx.Response(500)] * scrape.MAX_ATTEMPTS
    with pytest.raises(httpx.HTTPError, match="500"):
        scrape.fetch_json("https://x.test")
    assert not queue and len(sleeps) == scrape.MAX_ATTEMPTS - 1


def test_fetch_does_not_retry_client_errors(server):
    queue, sleeps = server
    queue += [httpx.Response(404)]
    with pytest.raises(httpx.HTTPError, match="404"):
        scrape.fetch_json("https://x.test")
    assert sleeps == []


@pytest.mark.parametrize("count", [0, 4])
def test_shrunken_response_does_not_replace_the_file(server, monkeypatch, tmp_path, count):
    queue, _ = server
    monkeypatch.setattr(scrape, "DATA_DIR", tmp_path)
    monkeypatch.setattr(scrape, "CURRENT_DIR", tmp_path / "current")
    scrape.ensure_directories()
    path = tmp_path / "current" / "openrouter.json"
    scrape.save_json(path, {"data": [{"id": str(i)} for i in range(10)]})
    before = path.read_bytes()
    
    queue += [httpx.Response(200, json={"data": [{"id": "a"}] * count})]
    with pytest.raises(ValueError, match="keeping"):
        scrape.main()
    assert path.read_bytes() == before


def test_half_of_the_models_is_accepted(tmp_path):
    path = tmp_path / "litellm.json"
    scrape.check_model_count(path, 1)  # no file yet
    scrape.save_json(path, {"data": {str(i): {} for i in range(10)}})
    scrape.check_model_count(path, 5)


@pytest.mark.parametrize("module", [scrape, normalize, dc])
def test_failed_save_keeps_the_old_file(module, tmp_path):
    path = tmp_path / "f.json"
    module.save_json(path, {"a": 1})
    with pytest.raises(TypeError):
        module.save_json(path, {"a": object()})
    assert json.loads(path.read_text()) == {"a": 1}
    assert [p.name for p in tmp_path.iterdir()] == ["f.json"]


# --- normalize.py ------------------------------------------------------------

def from_openrouter(model_id="x/chat", pricing=None, **fields):
    item = {"id": model_id, "pricing": pricing or {"prompt": "0.000001", "completion": "0.000002"}, **fields}
    return normalize.normalize_openrouter({"data": [item]}, "t")[model_id]


def from_litellm(model_id="chat", **fields):
    item = {"input_cost_per_token": 1e-6, "output_cost_per_token": 2e-6, **fields}
    return normalize.normalize_litellm({"data": {model_id: item}}, "t")[model_id]


def test_variable_price_is_null():
    model = from_openrouter(pricing={"prompt": "-1", "completion": "-1"})
    assert model.pricing.input_per_million is None
    assert model.pricing.output_per_million is None
    assert model.sources["openrouter"].price_input is None
    assert model.price_status == "variable"
    assert model.category == "standard"


def test_free_and_precise_prices():
    assert from_openrouter(pricing={"prompt": "0", "completion": "0"}).price_status == "free"
    model = from_openrouter(pricing={"prompt": "0.000000037512", "completion": "0.0000001"})
    assert model.pricing.input_per_million == 0.037512
    assert model.price_status == "priced"


def test_openrouter_capabilities_come_from_the_source():
    draws = from_openrouter(architecture={
        "modality": "text->text+image", "input_modalities": ["text"], "output_modalities": ["text", "image"]
    })
    assert not draws.supports_vision and not draws.supports_function_calling
    assert draws.model_type == "image_generation"
    
    sees = from_openrouter(
        architecture={"input_modalities": ["text", "image"], "output_modalities": ["text"]},
        supported_parameters=["tools"]
    )
    assert sees.supports_vision and sees.supports_function_calling and sees.model_type == "chat"


def test_model_type_is_canonical():
    assert from_litellm(mode="image_generation").model_type == "image_generation"
    assert from_litellm(mode="image_edit").model_type == "image_generation"
    assert from_litellm("black-forest/flux-pro").model_type == "image_generation"
    assert from_openrouter("x/flux-pro").model_type == "image_generation"
    assert from_openrouter("x/text-embedding-3").model_type == "embedding"
    assert from_litellm(mode="realtime").model_type == "realtime"


def test_openrouter_cache_and_tiers():
    base = {"prompt": "0.000001", "completion": "0.000002", "input_cache_read": "0.0000001", "input_cache_write": "0"}
    
    def pricing(**override):
        return from_openrouter(pricing={**base, "overrides": [override]}).pricing
    
    tiered = pricing(min_prompt_tokens=200000, prompt="0.000002", completion="0.000002")
    assert (tiered.cache_read_per_million, tiered.cache_write_per_million) == (0.1, 0.0)
    assert tiered.tiered
    assert not pricing(min_prompt_tokens=200000, prompt="0.000001", completion="0.000002").tiered
    assert not pricing(utc_start=100, utc_end=400, prompt="0.000009", completion="0.000009").tiered
    assert from_openrouter().pricing.cache_read_per_million is None


def test_litellm_cache_tiers_and_output_limit():
    model = from_litellm(
        cache_read_input_token_cost=1e-7, cache_creation_input_token_cost=1.25e-6,
        input_cost_per_token_above_200k_tokens=2e-6, max_tokens=999, max_output_tokens=64
    )
    assert model.pricing.cache_read_per_million == 0.1
    assert model.pricing.cache_write_per_million == 1.25
    assert model.pricing.tiered
    assert model.max_output_tokens == 64
    assert from_litellm(max_tokens=999).max_output_tokens == 999
    assert not from_litellm(input_cost_per_token_above_200k_tokens=1e-6).pricing.tiered
    assert not from_litellm(input_cost_per_token_priority=9e-6).pricing.tiered


def test_merge_fills_cache_prices_only_for_the_same_price():
    def merged(input_cost):
        litellm = from_litellm("x/chat", input_cost_per_token=input_cost, cache_read_input_token_cost=1e-7)
        return normalize.merge_sources({"x/chat": from_openrouter()}, {"x/chat": litellm})["x/chat"]
    
    assert merged(1e-6).pricing.cache_read_per_million == 0.1
    assert merged(3e-6).pricing.cache_read_per_million is None
    assert set(merged(1e-6).sources) == {"openrouter", "litellm"}


@pytest.mark.parametrize("model_id, prices, expected", [
    ("openai/gpt-4o", (2.5, 10), "standard"),       # 4.375, a flagship only by name
    ("a/b", (5, 5), "standard"),
    ("a/b", (5, 5.1), "flagship"),
    ("a/b", (0.75, 0.75), "budget"),
    ("a/b", (0.75, 0.76), "standard"),
    ("a/b", (0, 0), "budget"),
    ("mistral/codestral-embed", (1, 1), "embedding"),
    ("moonshotai/kimi-k2.7-code", (1, 1), "code"),
    ("openai/gpt-5.3-codex", (9, 9), "code"),
    ("fireworks_ai/models/starcoder2-7b", (1, 1), "code"),
    ("qwen/qwen3-coder:free", (0, 0), "code"),
    ("opencode_go/glm-5.3", (1, 1), "standard"),
    ("a/video-decoder-1", (1, 1), "standard"),
    ("a/barcode-reader", (1, 1), "standard"),
])
def test_categories(model_id, prices, expected):
    assert normalize.categorize_model(model_id, "chat", *prices) == expected


# --- detect_changes.py -------------------------------------------------------

def model(input_price, output_price=1.0, context=1000, legacy=False):
    result = {
        "pricing": {"input_per_million": input_price, "output_per_million": output_price},
        "context_window": context,
    }
    return result if legacy else {**result, "price_status": "priced"}


def snapshot(**models):
    return {"generated_at": f"{TODAY}T00:00:00+00:00", "models": models}


def diff(old, new):
    return dc.detect_price_changes(snapshot(m=old), snapshot(m=new))


@pytest.mark.parametrize("old, new", [
    (0.0375, 0.037512), (0.1235, 0.12345), (0.1234, 0.12345), (0.0, 0.00004), (2.5, 2.5),
    (-1000000.0, None),
])
def test_format_upgrade_is_not_a_change(old, new):
    assert diff(model(old, legacy=True), model(new)) == []


@pytest.mark.parametrize("old, new, legacy", [
    (0.0375, 0.0376, True),      # more than rounding
    (0.037512, 0.037513, False), # tiny, but both sides are precise
])
def test_real_changes_are_detected(old, new, legacy):
    [change] = diff(model(old, legacy=legacy), model(new))
    assert change.change_type == "price_increase"
    assert (change.old_value, change.new_value) == (old, new)


def test_old_snapshots_are_compared_exactly():
    [change] = diff(model(0.0001, legacy=True), model(0.0002, legacy=True))
    assert change.percent_change == 100


def test_variable_price_changes():
    [change] = diff(model(-1000000.0, legacy=True), model(2.0))
    assert (change.change_type, change.old_value, change.new_value) == ("pricing_change", None, 2.0)
    assert change.percent_change is None
    assert dc.generate_changelog([change])["summary"]["other_changes"] == 1
    
    [new] = dc.detect_price_changes(snapshot(), snapshot(m=model(-1000000.0)))
    assert new.new_value["input_per_million"] is None


def test_percent_is_null_from_zero():
    [change] = diff(model(0.0), model(3.0))
    assert (change.change_type, change.percent_change) == ("price_increase", None)


def test_order_is_deterministic():
    old = snapshot(a=model(1.0), b=model(1.0), c=model(0.0), d=model(1.0), e=model(1.0), gone=model(1.0), ctx=model(1.0))
    new = snapshot(a=model(1.1), b=model(0.1), c=model(1.0), d=model(1.1), e=model(None), new=model(1.0), ctx=model(1.0, context=5))
    order = [c.model_id for c in dc.detect_price_changes(old, new)]
    assert order == ["b", "a", "d", "c", "new", "gone", "ctx", "e"]


@pytest.fixture
def repo(monkeypatch, tmp_path):
    """An empty data directory, with helpers to run the detection on it."""
    class Repo:
        root = tmp_path
        output = tmp_path / "github_output"
        
        def path(self, day):
            return tmp_path / "history" / f"{day:%Y/%m/%d}.json"
        
        def history(self, days_ago, **models):
            dc.save_json(self.path(TODAY - timedelta(days=days_ago)), snapshot(**models))
        
        def run(self, **models):
            dc.save_json(tmp_path / "current" / "prices.json", snapshot(**models))
            return dc.main()
        
        def log(self, name=str(TODAY)):
            path = tmp_path / "changelog" / f"{name}.json"
            return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None
    
    for name in ("current", "history", "changelog"):
        monkeypatch.setattr(dc, f"{name.upper()}_DIR", tmp_path / name)
    monkeypatch.setattr(backfill_changelog, "CHANGELOG_DIR", tmp_path / "changelog")
    monkeypatch.setenv("GITHUB_OUTPUT", str(Repo.output))
    return Repo()


def ids(changelog):
    return [c["model_id"] for c in changelog["changes"]]


def test_daily_file_is_the_net_diff_of_all_runs(repo):
    repo.history(5, a=model(9.0), b=model(9.0))
    repo.history(2, a=model(1.0), b=model(1.0))
    
    assert repo.run(a=model(2.0), b=model(1.0))
    assert repo.run(a=model(2.0), b=model(3.0))
    
    assert ids(repo.log("latest")) == ["b"]
    assert "compared_to" not in repo.log("latest")
    assert ids(repo.log()) == ["b", "a"]
    assert repo.log()["compared_to"] == str(TODAY - timedelta(days=2))
    assert repo.output.read_text() == "has_changes=true\nhas_changes=true\n"


def test_reverted_change_empties_the_daily_file(repo):
    repo.history(1, a=model(1.0))
    repo.run(a=model(2.0))
    repo.run(a=model(1.0))
    assert repo.log()["changes"] == []
    assert repo.log()["summary"]["price_increases"] == 0
    assert ids(repo.log("latest")) == ["a"]


def test_quiet_run_writes_no_changelog(repo):
    repo.history(1, a=model(1.0))
    assert not repo.run(a=model(1.0))
    assert repo.log() is None and repo.log("latest") is None
    assert repo.output.read_text() == "has_changes=false\n"


def test_history_is_compact_and_current_is_indented(repo):
    assert not repo.run(a=model(1.0))
    text = repo.path(TODAY).read_text(encoding="utf-8")
    assert "\n" not in text and ": " not in text
    assert json.loads(text) == snapshot(a=model(1.0))


@pytest.mark.parametrize("hours, notified, expected", [(1, None, True), (47, False, True), (49, None, False), (1, True, False)])
def test_failed_alert_is_retried(repo, hours, notified, expected):
    repo.history(0, a=model(1.0))
    latest = {
        "generated_at": (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat(),
        "changes": [{"model_id": "a"}],
    }
    if notified is not None:
        latest["notified"] = notified
    dc.save_json(repo.root / "changelog" / "latest.json", latest)
    assert repo.run(a=model(1.0)) is expected


def test_missing_or_empty_prices_fail(repo):
    with pytest.raises(FileNotFoundError):
        dc.main()
    with pytest.raises(ValueError):
        repo.run()
    assert not repo.output.exists()


# --- backfill_changelog.py ---------------------------------------------------

@pytest.fixture
def backfill(repo, monkeypatch):
    """Run the backfill in this process, so that the patched paths apply."""
    class Pool:
        def __init__(self, max_workers):
            pass
        
        def __enter__(self):
            return self
        
        def __exit__(self, *args):
            pass
        
        def submit(self, function, *args):
            result = function(*args)
            return type("Future", (), {"result": lambda self: result})()
    
    def run(*args):
        monkeypatch.setattr(sys, "argv", ["backfill", "--out", str(repo.root / "changelog"), *args])
        backfill_changelog.main()
    
    monkeypatch.setattr(backfill_changelog, "ProcessPoolExecutor", Pool)
    return run


def test_backfill_covers_every_pair_and_spares_other_files(repo, backfill):
    days = 11
    for ago in range(days):
        repo.history(ago, a=model(float(max(ago, 2))))  # nothing changes in the last two days
    kept = {"generated_at": "old", "changes": [], "summary": {}}
    first, quiet, yesterday = (str(TODAY - timedelta(days=n)) for n in (days - 1, 0, 1))
    for name in ("latest", first):
        dc.save_json(repo.root / "changelog" / f"{name}.json", kept)
    dc.save_json(repo.root / "changelog" / f"{quiet}.json", {**kept, "changes": ["stale"]})
    
    backfill("--dry-run")
    assert repo.log(quiet)["changes"] == ["stale"]
    
    backfill()
    for ago in range(2, days - 1):
        day = TODAY - timedelta(days=ago)
        assert ids(repo.log(str(day))) == ["a"]
        assert repo.log(str(day))["compared_to"] == str(day - timedelta(days=1))
    assert repo.log("latest") == repo.log(first) == kept
    assert repo.log(quiet)["changes"] == []  # existed, so it is emptied
    assert repo.log(yesterday) is None  # did not exist, so it is not created


def test_time_of_day_prices_track_the_peak():
    peak = {"prompt": "0.000002", "completion": "0.000004", "input_cache_read": "0.0000002"}
    low = {"prompt": "0.000001", "completion": "0.000002", "input_cache_read": "0.0000001"}
    windows = [{"utc_start": 0, "utc_end": 1200, **low}, {"utc_start": 1200, "utc_end": 0, **peak}]
    
    by_day = from_openrouter(pricing={**peak, "overrides": windows}).pricing
    by_night = from_openrouter(pricing={**low, "overrides": windows}).pricing
    
    assert by_day == by_night
    assert (by_day.input_per_million, by_day.output_per_million, by_day.cache_read_per_million) == (2, 4, 0.2)
    assert by_day.time_varying and not by_day.tiered
    assert not from_openrouter(pricing=low).pricing.time_varying


def test_switch_to_peak_price_is_not_a_change():
    old, new = model(1.0, legacy=True), model(2.0)
    new["pricing"]["time_varying"] = True
    assert diff(old, new) == []


@pytest.mark.parametrize("before, after", [(False, True), (True, False)])
def test_gaining_or_losing_a_schedule_is_not_a_price_move(before, after):
    old, new = model(1.0), model(9.0)
    old["pricing"]["time_varying"], new["pricing"]["time_varying"] = before, after
    [change] = diff(old, new)
    assert (change.change_type, change.percent_change) == ("pricing_change", None)


def test_tier_prices():
    openrouter = from_openrouter(pricing={
        "prompt": "0.000001", "completion": "0.000002",
        "overrides": [{"min_prompt_tokens": 100000, "prompt": "0.000005", "completion": "0.000003"}]
    }).pricing.tiers
    assert [t.model_dump() for t in openrouter] == [{
        "above_tokens": 100000, "input_per_million": 5, "output_per_million": 3, "cache_read_per_million": None}]
    
    litellm = from_litellm(input_cost_per_token_above_200k_tokens=4e-6, cache_read_input_token_cost_above_200k_tokens=2e-7)
    [tier] = litellm.pricing.tiers
    assert (tier.above_tokens, tier.input_per_million, tier.cache_read_per_million) == (200000, 4, 0.2)
    assert tier.output_per_million == litellm.pricing.output_per_million


def test_undelivered_alerts_survive_new_changes(repo):
    def latest():
        return dc.load_json(repo.root / "changelog" / "latest.json")
    
    repo.history(0, a=model(1.0), b=model(1.0))
    repo.run(a=model(2.0), b=model(1.0))
    dc.save_json(repo.root / "changelog" / "latest.json", {**latest(), "notified_channels": ["slack"]})
    repo.run(a=model(2.0), b=model(3.0))
    
    assert [c["model_id"] for c in latest()["changes"]] == ["b"]
    [entry] = latest()["undelivered"]
    assert [c["model_id"] for c in entry["changes"]] == ["a"] and entry["notified_channels"] == ["slack"]
    
    repo.run(a=model(2.0), b=model(4.0))
    assert [e["notified_channels"] for e in latest()["undelivered"]] == [["slack"], []]
    
    dc.save_json(repo.root / "changelog" / "latest.json", {**latest(), "notified": True})
    repo.run(a=model(2.0), b=model(5.0))
    assert "undelivered" not in latest()


# --- media.json and deprecation dates ----------------------------------------

def media(model_id="x/m", **fields):
    models, skipped, unknown = normalize.normalize_media({"data": {model_id: fields}}, set())
    return models.get(model_id), dict(skipped), dict(unknown)


def media_prices(model_id="x/m", **fields):
    return {(p.unit, p.side, p.variant): p.price for p in media(model_id, **fields)[0].prices}


@pytest.mark.parametrize("fields, expected", [
    ({"output_cost_per_image": 0.04, "output_cost_per_image_4K": 0.1},
     {("image", "output", None): 0.04, ("image", "output", "4k"): 0.1}),
    ({"mode": "video_generation", "output_cost_per_second": 0.1, "output_cost_per_second_1080p": 0.2},
     {("second", "output", None): 0.1, ("second", "output", "1080p"): 0.2}),
    ({"output_cost_per_video_clip": {"5s": {"720p": 0.2, "1080p": 0}}}, {("video", "output", "5s/720p"): 0.2}),
    ({"input_cost_per_character": 1.5e-05}, {("character_million", "input", None): 15}),
    ({"input_cost_per_pixel": 1e-09, "output_cost_per_pixel": 1.5e-08},
     {("megapixel", "input", None): 0.001, ("megapixel", "output", None): 0.015}),
    ({"ocr_cost_per_page": 0.002, "annotation_cost_per_page_batches": 0.001},
     {("page", "input", None): 0.002, ("page", "input", "annotation/batch"): 0.001}),
    # Transcription is one price per second of audio, whichever field holds it
    ({"mode": "audio_transcription", "input_cost_per_second": 0.0001, "output_cost_per_second": 0.0001},
     {("second", "input", None): 0.0001}),
    ({"mode": "audio_transcription", "output_cost_per_second": 0.0001}, {("second", "input", None): 0.0001}),
    # A generated image filed under "input", unless there is an output price too
    ({"mode": "image_generation", "input_cost_per_image": 0.02, "output_cost_per_pixel": 0.0},
     {("image", "output", None): 0.02}),
    ({"mode": "image_generation", "input_cost_per_image": 0.01, "output_cost_per_image": 0.03},
     {("image", "input", None): 0.01, ("image", "output", None): 0.03}),
    ({"mode": "embedding", "input_cost_per_image": 0.0001}, {("image", "input", None): 0.0001}),
    ({"tiered_pricing": [{"input_cost_per_query": 0.005, "max_results_range": [0, 25]},
                         {"input_cost_per_query": 0.025, "max_results_range": [26, 100]}]},
     {("query", "input", "0-25 results"): 0.005, ("query", "input", "26-100 results"): 0.025}),
    # Songs and meshes are not images
    ({"output_cost_per_image": 0.08, "supported_output_modalities": ["audio"]}, {("generation", "output", None): 0.08}),
    ({"output_cost_per_image": 0.02, "metadata": {"comment": "returns a GLB mesh"}}, {("generation", "output", None): 0.02}),
    ({"output_cost_per_billable_unit": 0.8, "metadata": {"comment": "fal bills $0.8 per generation and"}},
     {("generation", "output", None): 0.8}),
])
def test_media_units(fields, expected):
    assert media_prices(**fields) == expected


@pytest.mark.parametrize("model_id, variant, name", [
    ("azure/hd/1024-x-1024/dall-e-3", "hd/1024-x-1024", "Dall E 3"),
    ("1024-x-1024/50-steps/stable-diffusion", "1024-x-1024/50-steps", "Stable Diffusion"),
    ("azure/fal-ai/kling/standard/text-to-video", None, "Kling / Standard / Text To Video"),
])
def test_media_variant_comes_from_the_id_prefix(model_id, variant, name):
    model, _, _ = media(model_id, litellm_provider="azure", output_cost_per_image=0.1)
    assert (model.prices[0].variant, model.display_name) == (variant, name)


def test_media_types():
    def kind(model_id="x/m", **fields):
        return media(model_id, **fields)[0].model_type
    
    assert kind("x/flux-3/edit-video", mode="video_generation", output_cost_per_second=1) == "video"
    assert kind(mode="image_edit", output_cost_per_image=1) == "image_generation"
    assert kind("deepgram/aura", input_cost_per_character=1e-5) == "audio"
    assert kind(mode="chat", input_cost_per_character=1e-5) == "chat"


@pytest.mark.parametrize("fields, reason", [
    ({}, "no price in the source"),
    ({"output_cost_per_image": 0.0}, "all prices are zero"),
    ({"tiered_pricing": [{"input_cost_per_token": 1e-6}]}, "tiered prices that could not be read"),
    ({"cost_per_second": 0.01, "input_cost_per_second": 0.01}, "reserved capacity"),
    ({"ocr_cost_per_credit": 0.015}, "only cost fields without a known unit"),
    ({"output_cost_per_billable_unit": 0.01, "metadata": {"comment": "fal bills $0.01 per credit"}},
     "only cost fields without a known unit"),
    ({"output_cost_per_video_clip": {"5s": 0.2}}, "malformed price"),
])
def test_skipped_media_entries_are_counted(fields, reason):
    model, skipped, _ = media(**fields)
    assert model is None and skipped == {reason: 1}


def test_unknown_cost_fields_are_reported():
    model, _, unknown = media(output_cost_per_image=1, output_cost_per_hologram=2)
    assert len(model.prices) == 1 and unknown == {"output_cost_per_hologram": 1}


def test_main_puts_every_litellm_entry_in_one_place(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(normalize, "DATA_DIR", tmp_path)
    monkeypatch.setattr(normalize, "CURRENT_DIR", tmp_path)
    entries = {
        "tokens": {"input_cost_per_token": 1e-6, "output_cost_per_image": 1},
        "picture": {"mode": "image_generation", "output_cost_per_image": 1, "deprecation_date": "2027-01-31"},
        "nothing": {},
    }
    normalize.save_json(tmp_path / "openrouter.json", {"data": []})
    normalize.save_json(tmp_path / "litellm.json", {"data": entries})
    normalize.save_json(tmp_path / "affiliates.json", {})
    normalize.main()
    
    result = json.loads((tmp_path / "media.json").read_text(encoding="utf-8"))
    assert result["metadata"] == {"total_models": 1, "types": {"image_generation": 1}}
    assert result["models"]["picture"]["deprecation_date"] == "2027-01-31"
    assert list(json.loads((tmp_path / "prices.json").read_text(encoding="utf-8"))["models"]) == ["tokens"]
    assert "neither file: 1" in capsys.readouterr().out


@pytest.mark.parametrize("value, expected", [
    ("2027-01-31", "2027-01-31"), ("2027-02-30", None), ("2027-1-31", None), ("20270131", None),
    ("soon", None), (None, None), (20270131, None),
])
def test_deprecation_date_is_validated(value, expected):
    assert from_litellm(deprecation_date=value).deprecation_date == expected
    assert from_openrouter(expiration_date=value).deprecation_date == expected


def test_only_openrouter_dates_apply_to_its_listings():
    def merged(own):
        litellm = from_litellm("x/chat", deprecation_date="2027-01-01")
        return normalize.merge_sources({"x/chat": from_openrouter(expiration_date=own)}, {"x/chat": litellm})["x/chat"]
    
    assert merged("2028-01-01").deprecation_date == "2028-01-01"
    assert merged(None).deprecation_date is None


def test_deprecation_date_is_not_a_change():
    assert diff(model(1.0), {**model(1.0), "deprecation_date": "2027-01-01"}) == []


# --- LiteLLM tiered_pricing --------------------------------------------------

def tier(start, end, input_cost, output_cost, **fields):
    return {"range": [start, end], "input_cost_per_token": input_cost, "output_cost_per_token": output_cost, **fields}


def tiered_model(tiers, **fields):
    return normalize.normalize_litellm({"data": {"m": {"tiered_pricing": tiers, **fields}}}, "t").get("m")


TWO_TIERS = [
    tier(0, 32000.0, 1e-6, 2e-6, cache_read_input_token_cost=1e-7, cache_creation_input_token_cost=1.25e-6),
    tier(32000.0, 128000.0, 3e-6, 6e-6, cache_read_input_token_cost=3e-7),
]


@pytest.mark.parametrize("tiers", [TWO_TIERS, TWO_TIERS[::-1]])
def test_tiered_pricing_gives_base_price_and_tiers(tiers):
    result = tiered_model(tiers)
    pricing = result.pricing
    assert (pricing.input_per_million, pricing.output_per_million) == (1, 2)
    assert (pricing.cache_read_per_million, pricing.cache_write_per_million) == (0.1, 1.25)
    assert result.sources["litellm"].price_input == 1 and result.price_status == "priced"
    assert pricing.tiered and [t.model_dump() for t in pricing.tiers] == [
        {"above_tokens": 32000, "input_per_million": 3, "output_per_million": 6, "cache_read_per_million": 0.3}]


def test_tiered_pricing_adds_tiers_but_never_changes_a_base_price():
    same = tiered_model(TWO_TIERS, input_cost_per_token=1.0000000000000001e-06, output_cost_per_token=2e-6).pricing
    assert (same.input_per_million, [t.above_tokens for t in same.tiers]) == (1, [32000])
    
    other = tiered_model(TWO_TIERS, input_cost_per_token=5e-6, output_cost_per_token=2e-6).pricing
    assert (other.input_per_million, other.tiers) == (5, [])


def test_flat_tier_fields_win_over_tiered_pricing():
    pricing = tiered_model(TWO_TIERS, input_cost_per_token_above_32k_tokens=4e-6).pricing
    assert [t.input_per_million for t in pricing.tiers] == [4]


@pytest.mark.parametrize("tiers", [
    [tier(1000, 2000, 1e-6, 2e-6)],                              # does not start at 0
    [tier(0, 1000, 1e-6, 2e-6), tier(2000, 3000, 2e-6, 3e-6)],   # gap
    [{"input_cost_per_token": 1e-6, "output_cost_per_token": 2e-6}],
    [{"range": [0, 1000], "input_cost_per_token": 1e-6}],
    [tier(0, 1000, -1, 2e-6)],
    "text",
])
def test_unreadable_tiers_are_skipped(tiers):
    assert tiered_model(tiers) is None


def test_batch_models_do_not_stream():
    assert not from_openrouter("x/chat:batch").supports_streaming
    assert from_openrouter("x/chat:free").supports_streaming and from_litellm().supports_streaming
    assert diff({**model(1.0), "supports_streaming": True}, {**model(1.0), "supports_streaming": False}) == []
