"""Tests for scripts/generate_site.py. Tests of the inline JavaScript need node."""

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import generate_site as site  # noqa: E402

XSS = "<img src=x onerror=alert(1)>\"'&</script>"
XSS_ID = "evil/');alert(1);//<b>\"x"

needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")


def model(name, inp, out, **extra):
    """A model in today's (old) format, unless extra adds new fields."""
    pricing = {"input_per_million": inp, "output_per_million": out, "currency": "USD", **extra.pop("pricing", {})}
    return {
        "provider": "acme", "display_name": name, "pricing": pricing, "context_window": 128000,
        "model_type": "chat", "category": "standard", "supports_vision": False,
        "supports_function_calling": True, "supports_streaming": True,
        "sources": {"openrouter": {}}, **extra,
    }


def change(model_id, kind, field, old, new, pct=None):
    return {"model_id": model_id, "change_type": kind, "field": field,
            "old_value": old, "new_value": new, "percent_change": pct}


def both(inp, out):
    return {"input_per_million": inp, "output_per_million": out}


@pytest.fixture
def prices():
    return {
        "generated_at": "2026-12-22T13:13:42+00:00",
        "providers": {"acme": {}},
        "metadata": {"categories": {"standard": 3}},
        "models": {
            "acme/cheap-input": model("Cheap Input", 0.01, 10.0),
            "acme/balanced": model("Balanced", 0.1, 0.2, pricing={"cache_read_per_million": 0.01, "tiered": True, "time_varying": True},
                                   price_status="priced"),
            "acme/big": model("Big", 1.0, 1.0, context_window=1000000, category="flagship"),
            "acme/old-router": model("Old Router", -1000000.0, -1000000.0),
            "acme/new-router": model("New Router", None, None, price_status="variable"),
            "acme/free": model("Free One", 0.0, 0.0),
            "acme/draw": model("Draw", 0.001, 0.0, model_type="image"),
            "acme/gone": model("Gone", 0.05, 0.05, deprecation_date="2026-01-31"),
            "hostb/acme/big-2": model("Big 2", 1.0, 2.0, provider="hostb", sources={"litellm": {}}),
            "hostc/acme/Big-2": model("Big 2", 3.0, 6.0, provider="hostc", sources={"litellm": {}},
                                      deprecation_date="2099-05-01"),
            "acme/embed": model("Embed", 0.002, 0.0, model_type="embedding", category="embedding"),
            XSS_ID: model(XSS, 2.0, 3.0, provider=XSS),
        },
    }


@pytest.fixture
def built(prices, media, tmp_path, monkeypatch):
    """Generate a complete site and return its directory."""
    monkeypatch.setattr(site, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(site, "CURRENT_DIR", tmp_path / "data/current")
    monkeypatch.setattr(site, "CHANGELOG_DIR", tmp_path / "data/changelog")
    monkeypatch.setattr(site, "WEBSITE_DIR", tmp_path / "website")
    days = {
        "2026-10-01": [
            change("acme/balanced", "price_decrease", "input_per_million", 0.5, 0.3, -40.0),
            change("acme/balanced", "context_change", "context_window", 64000, 128000, 100.0),
            change("acme/old-router", "price_decrease", "input_per_million", 1.0, -1000000.0, -100000100.0),
            change("acme/gone", "removed_model", "model", both(0.00125, None), None),
        ],
        "2026-12-10": [],
        "2026-12-20": [
            change("acme/balanced", "price_decrease", "input_per_million", 0.3, 0.1, -66.67),
            change("acme/free", "price_increase", "output_per_million", 0, 0.5),
            change(XSS_ID, "new_model", "model", None, both(2.0, 3.0)),
        ] + [change(f"acme/n{i:02}", "new_model", "model", None, both(0.00125, None)) for i in range(20)],
    }
    for path, data in {"current/prices.json": prices, "current/media.json": media, "changelog/latest.json": {"changes": days["2026-12-20"][:3]},
                       **{f"changelog/{d}.json": {"changes": c} for d, c in days.items()}}.items():
        file = tmp_path / "data" / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(json.dumps(data), encoding="utf-8")
    site.main()
    return tmp_path / "website"


@pytest.fixture
def media():
    def entry(prices, **extra):
        return {"provider": "acme", "display_name": "Painter", "model_type": "image_generation", "prices": prices, **extra}

    def price(unit, value, side="output", variant=None):
        return {"unit": unit, "price": value, "side": side, "variant": variant}

    return {"generated_at": "2026-12-22T13:13:42+00:00", "models": {
        "acme/paint": entry([price("image", 0.04, variant="hd"), price("image", 0.02)]),
        "acme/film": entry([price("second", 0.000001)], display_name=XSS, model_type="video", deprecation_date="2026-01-31"),
        "acme/ears": entry([price("second", 0.0001, "input")], display_name="Ears", model_type="audio"),
        "acme/empty": entry([]),
    }}


def read(built, name):
    return (built / name).read_text(encoding="utf-8")


def inline_scripts(html):
    return re.findall(r"<script>(.*?)</script>", html, re.S)


def run_js(code, *scripts):
    """Run page scripts in node with a stub DOM, then print the JSON of an expression."""
    stub = """
        const stub = new Proxy(function () {}, {
            get: (t, k) => k === Symbol.toPrimitive ? () => '' : k === Symbol.iterator ? function* () {} : k === 'then' ? undefined : stub,
            set: () => true, apply: () => stub, construct: () => stub, has: () => true });
        const document = stub, window = stub, history = stub;
        const location = { search: '', pathname: '/', hash: '' };
        console.error = () => {};
        const fetch = () => Promise.reject(new Error('offline'));
    """
    source = stub + "const DATA_GENERATED_AT = null, DEFAULT_MODEL = '';\n" + site.COMMON_JS + "\n".join(scripts)
    source += f"\nconsole.log(JSON.stringify({code}));"
    result = subprocess.run(["node", "-"], input=source, capture_output=True, text=True, encoding="utf-8")
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


# ------------------------------------------------------------------- helpers

@pytest.mark.parametrize("value, text", [
    (None, "Varies"), (-1000000, "Varies"), (0, "Free"), (0.0, "Free"), (0.00125, "$0.00125"), (0.000001, "$0.000001"),
    (0.0375, "$0.0375"), (0.15, "$0.15"), (2, "$2.00"), (2.0625, "$2.0625"), (1234.5, "$1,234.50"),
])
def test_format_price(value, text):
    assert site.format_price(value) == text


@needs_node
def test_python_and_js_format_prices_alike():
    values = [None, -1, 0, 0.000001, 0.00125, 0.0099, 0.01, 0.0375, 0.15, 0.9999, 1, 2.0625, 12.5, 1234.5]
    assert run_js(f"{json.dumps(values)}.map(formatPrice)") == [site.format_price(v) for v in values]


def test_cheapest_ranks_by_blended_price(prices):
    ids = [model_id for model_id, _ in site.cheapest_models(prices)]
    assert ids == ["acme/balanced", "acme/big", "hostb/acme/big-2", XSS_ID, "acme/cheap-input"]  # not the one shut down


def test_cheapest_lists_a_model_sold_by_many_hosts_once():
    models = {"a/x": model("Llama 3.1 8b Instruct", 1, 1), "b/x": model("Meta: Llama 3.1 8B Instruct (batch)", 2, 2),
              "c/x": model("Llama 3.1 70b Instruct", 3, 3)}
    assert [i for i, _ in site.cheapest_models({"models": models})] == ["a/x", "c/x"]


def test_default_model_is_a_recent_mainstream_model(prices):
    history = {"models": {"acme/balanced": {"added": "2026-01-01"}, "acme/cheap-input": {"added": "2026-05-01"}}}
    assert site.pick_default_model(prices, history) == "acme/cheap-input"
    assert site.pick_default_model({}, {"models": {}}) == ""


# ---------------------------------------------------------------- data files

def test_models_json(built):
    data = json.loads(read(built, "data/models.json"))
    rows = {row[0]: dict(zip(data["fields"], row)) for row in data["models"]}
    assert rows["acme/old-router"]["input"] is None
    assert rows["acme/new-router"]["output"] is None
    assert rows["acme/draw"]["type"] == "image_generation"
    assert rows["acme/balanced"]["cache_read"] == 0.01
    assert rows["acme/balanced"]["flags"] & site.FLAG_TIERED
    assert rows["acme/balanced"]["flags"] & site.FLAG_TIME_VARYING
    assert not rows["acme/big"]["flags"] & (site.FLAG_TIERED | site.FLAG_TIME_VARYING)


def test_history(built):
    history = json.loads(read(built, "data/history.json"))
    assert history["first_date"] == "2026-10-01"
    models = history["models"]
    assert models["acme/balanced"] == {"input": [["2026-10-01", 0.5], ["2026-10-01", 0.3], ["2026-12-20", 0.1]]}
    assert models["acme/old-router"]["input"][-1] == ["2026-10-01", None]
    assert models[XSS_ID] == {"added": "2026-12-20"}
    # The changelog says 0.5, but the model is free now: that change was never recorded
    assert models["acme/free"]["output"][-1] == ["2026-12-22", 0]
    assert models["acme/free"]["partial"] is True


def test_public_data_is_minified_but_unchanged(built, prices):
    text = read(built, "data/prices.json")
    assert json.loads(text) == prices
    assert "\n" not in text


# ------------------------------------------------------------------ changelog

def test_changelog_page(built):
    html = read(built, "changelog.html")
    assert "December 20, 2026" in html
    assert "October 1, 2026</a>" not in html  # older than 30 days: loaded on demand
    assert "December 10, 2026" not in html     # nothing changed
    assert "$2.00 / $3.00" in html
    assert "$0.00125 / Varies" in html
    assert "Show all 21" in html
    assert "$0.00 / $0.00" not in html
    assert html.count("input / output per M</div>") - site.CHANGELOG_JS.count("input / output per M</div>") == site.CHANGELOG_GROUP_LIMIT


def test_change_to_variable_price_is_not_a_price_drop(built):
    archive = json.loads(read(built, "data/changelog-archive.json"))
    october = dict(archive["days"])["2026-10-01"]
    assert ["other", "acme/old-router", "input_per_million", 1, None, None] in october
    assert [day for day, _ in archive["days"]] == ["2026-12-20", "2026-10-01"]


@needs_node
def test_archive_renders_like_the_static_page(built, prices, monkeypatch):
    monkeypatch.setattr(site, "CHANGELOG_DIR", built.parent / "data/changelog")
    changelogs = site.load_changelogs()
    names = site.change_names(prices, changelogs)
    static = [site._render_day(day, names) for day in changelogs if day["changes"]]
    script = site.CHANGELOG_JS.replace("__GROUP_LIMIT__", str(site.CHANGELOG_GROUP_LIMIT)).replace("__OLDEST_SHOWN__", "''")
    archive = read(built, "data/changelog-archive.json")
    assert run_js(f"(a => a.days.map(d => renderDay(d, a.names)))({archive})", script) == static


# ---------------------------------------------------------------------- pages

def test_feed_text_is_escaped(built):
    for page in site.PAGES:
        html = read(built, page)
        assert "<img src=x" not in html
        assert "<b>\"x" not in html
        assert "selectModel('" not in html
    assert "&lt;img src=x onerror=alert(1)&gt;" in read(built, "index.html")


def test_pages_have_metadata(built):
    sitemap = read(built, "sitemap.xml")
    for page in site.PAGES:
        html = read(built, page)
        url = site._page_url(page)
        assert f'<link rel="canonical" href="{url}">' in html
        assert f"<loc>{url}</loc>" in sitemap
        assert "2000+" not in html
        assert 'const DATA_GENERATED_AT = "2026-12-22T13:13:42+00:00"' in html
    assert "sitemap.xml" in read(built, "robots.txt")


def test_labels_point_at_inputs(built):
    for page in site.PAGES:
        html = re.sub(r"<script>.*?</script>", "", read(built, page), flags=re.S)
        ids = re.findall(r'\bid="([^"]+)"', html)
        assert len(ids) == len(set(ids))
        targets = re.findall(r'<label for="([^"]+)"', html)
        assert set(targets) <= set(ids)
        for control in re.findall(r'<(?:select|input type="(?:text|number|range)") id="([^"]+)"', html):
            assert control in targets


def test_type_options_come_from_the_data(built):
    html = read(built, "compare.html")
    assert '<option value="image_generation">🖼️ Image (1)</option>' in html
    assert '<option value="chat" selected>' in html
    assert 'value="image"' not in html


def test_recent_changes_icons(prices):
    changes = [change("acme/a", "removed_model", "model", both(1, 1), None),
               change("acme/b", "context_change", "context_window", 1, 2),
               change("acme/c", "new_model", "model", None, both(1, 1))]
    html = [site._render_recent_change(c, {}) for c in changes]
    assert ["🆕" in h for h in html] == [False, False, True]
    assert "Removed" in html[0]


def test_api_examples_run(built, monkeypatch, capsys):
    compile(site.PYTHON_EXAMPLE, "example", "exec")
    html = read(built, "api.html")
    assert "https://.../" not in html

    class Requests:
        @staticmethod
        def get(url, timeout):
            assert url == site.RAW_URL + "current/prices.json"
            return type("R", (), {"json": lambda self: {"models": {"x": model("GPT", 1.5, 2, provider="openai")}}})()

    monkeypatch.setitem(sys.modules, "requests", Requests)
    exec(site.PYTHON_EXAMPLE, {})
    assert capsys.readouterr().out == "GPT: $1.5/M input tokens\n"


@needs_node
def test_inline_scripts_parse(built, tmp_path):
    for page in site.PAGES:
        for i, script in enumerate(inline_scripts(read(built, page))):
            file = tmp_path / f"{page}.{i}.js"
            file.write_text(script, encoding="utf-8")
            result = subprocess.run(["node", "--check", str(file)], capture_output=True, text=True, encoding="utf-8")
            assert result.returncode == 0, f"{page}: {result.stderr}"


# ----------------------------------------------------------------- page logic

@needs_node
def test_compare_sorting_and_filters(built):
    data = read(built, "data/models.json")
    code = f"""(models => {{
        const sorted = s => sortModels(models, s).map(m => m.input);
        const state = {{ ...DEFAULTS, q: 'acme bal' }};
        return [sorted('input_asc'), sorted('input_desc'), filterModels(models, state).map(m => m.id),
                stateToQuery(state), stateToQuery({{ ...DEFAULTS, type: '' }})];
    }})(decodeModels({data}))"""
    ascending, descending, found, query, all_types = run_js(code, site.COMPARE_JS)
    assert ascending[0] == 0 and ascending[-2:] == [None, None]
    assert descending[0] == 3 and descending[-2:] == [None, None]
    assert found == ["acme/balanced"]
    assert query == "q=acme+bal"
    assert all_types == "type=all"


@needs_node
def test_calculator_costs_and_alternatives(built):
    data = read(built, "data/models.json")
    code = f"""(models => {{
        const get = id => models.find(m => m.id === id);
        const usage = (input, output, cachedShare = 0) => ({{ input, output, cachedShare }});
        const names = (id, u) => findAlternatives(models, get(id), u, alternativeNeeds(get(id), u, {{ context: 'any', batch: '0' }}), 6).map(a => a.model.name);
        return {{
            variable: requestCost(get('acme/old-router'), usage(1000, 1000)),
            cached: requestCost(get('acme/balanced'), usage(1e6, 0, 0.5)).total,
            fromBig: names('acme/big', usage(2000, 500)),
            cheapInput: names('acme/big', usage(2000, 0)),
            tooLong: names({json.dumps(XSS_ID)}, usage(500000, 1000)),
            costs: [0, 0.000345, 0.05, 0.5, 1234.5].map(formatCost)
        }};
    }})(decodeModels({data}))"""
    result = run_js(code, site.CALCULATOR_JS)
    assert result["variable"] is None
    assert result["cached"] == pytest.approx(0.055)
    assert result["fromBig"] == ["Balanced"]  # Cheap Input has the lowest input price but costs more here
    assert result["cheapInput"] == ["Cheap Input", "Balanced"]
    assert result["tooLong"] == ["Big"]
    assert result["costs"] == ["$0.00", "$0.000345", "$0.05", "$0.50", "$1,234.50"]


@needs_node
def test_calculator_chart(built):
    code = """(() => {
        const m = { name: '<b>', input: 1, output: 4 };
        const entry = { input: [['2026-01-01', 2], ['2026-02-01', null], ['2026-03-01', 1]] };
        const series = historySeries(m, entry, '2026-01-01');
        const svg = chartSvg(m, series, '2026-04-01', 600).html;
        return [svg, valueAt(series[0].points, '2026-02-10'), valueAt(series[0].points, '2026-01-31')];
    })()"""
    svg, in_gap, before = run_js(code, site.CALCULATOR_JS)
    assert "NaN" not in svg and "<b>" not in svg
    assert svg.split("<path")[1].count("M") == 2  # the variable period is a gap
    assert (in_gap, before) == (None, 2)


@needs_node
def test_finder(built):
    data = read(built, "data/models.json")
    code = f"""(models => {{
        const need = {{ maxPrice: 50, minContext: 0, free: false, flags: 0, category: '' }};
        const names = extra => findModels(models, {{ ...need, ...extra }}).map(m => m.name);
        return [names({{}}), names({{ free: true }})[0], names({{ maxPrice: 1 }}), names({{ flags: FLAG.vision }})];
    }})(decodeModels({data}))"""
    everything, first_free, cheap, vision = run_js(code, site.FIND_JS)
    assert everything == ["Balanced", "Big", "Big 2", XSS, "Cheap Input", "Big 2"]  # chat only, no variable prices
    assert first_free == "Free One"
    assert cheap == ["Balanced", "Big"]
    assert vision == []


@needs_node
def test_stale_banner_text():
    code = """['2026-12-22T00:00:00Z', '2026-12-21T00:00:00Z', '2025-12-22T00:00:00Z', null]
        .map(t => staleMessage(t, Date.parse('2026-12-22T12:00:00Z')))"""
    fresh, day, year, unknown = run_js(code)
    assert fresh == "" and unknown == ""
    assert "36 hours old" in day
    assert "365 days old" in year


@needs_node
def test_html_escaping_in_js():
    assert run_js(f"esc({json.dumps(XSS)})") == site.escape(XSS)


def test_cheapest_skips_one_sided_prices():
    def chat(inp, out):
        return {"model_type": "chat", "pricing": {"input_per_million": inp, "output_per_million": out}}

    models = {"a/router": chat(0.01, 0), "b/video": chat(0, 0.01), "c/x": chat(1, 2), "d/varies": chat(None, None)}
    assert [i for i, _ in site.cheapest_models({"models": models})] == ["c/x"]


@needs_node
def test_long_prompts_use_the_tier_price():
    code = """(() => {
        const m = { type: 'chat', input: 1, output: 2, cache_read: 0.1, tiers: [[100000, 5, 10, 0.5]] };
        const cost = input => requestCost(m, { input, output: 1000, cachedShare: 0 }).total;
        return [cost(100000), cost(150000), hasFullPrice({ type: 'chat', input: 0, output: 7 }), hasFullPrice(m)];
    })()"""
    base, tier, one_sided, full = run_js(code, site.CALCULATOR_JS)
    assert base == pytest.approx(0.102) and tier == pytest.approx(0.76)
    assert (one_sided, full) == (False, True)


# ------------------------------------------------------- same model, other hosts

@pytest.mark.parametrize("model_id, key", [
    ("fireworks_ai/accounts/fireworks/models/glm-5p3", "glm-5-3"),
    ("us.anthropic.claude-haiku-4-5-20251001-v1:0", "claude-haiku-4-5-2025-10-01"),
    ("replicate/anthropic/claude-4.5-haiku", "claude-haiku-4-5"),
    ("bedrock/us-east-1/meta.llama3-1-8b-instruct-v1:0", "llama-3-1-8b-instruct"),
    ("databricks/databricks-meta-llama-3-1-8b-instruct", "llama-3-1-8b-instruct"),
    ("mistral.mistral-7b-instruct-v0:2", "mistral-7b-instruct-v0-2"),
    ("openai/gpt-oss-120b:batch", "gpt-oss-120b-batch"),
    ("lambda_ai/qwen3-32b-fp8", "qwen-3-32b-fp8"),
    ("deepseek-ai/DeepSeek-V3-0324", "deepseek-v3-0324"),
])
def test_underlying_model(model_id, key):
    assert site.underlying_model(model_id)[0] == key


@pytest.mark.parametrize("model_id", [
    "mistral/mistral-large-latest", "ft:gpt-4o-2024-08-06", "novita/mistral-7b-instruct", "vercel/command-r",
    "bedrock/us-east-1/1-month-commitment/anthropic.claude-v2:1",
])
def test_names_without_a_clear_version_are_not_matched(model_id):
    assert site.underlying_model(model_id) is None


def test_group_hosts():
    def at(provider, inp=1, **extra):
        return model("X", inp, 2, provider=provider, sources={"litellm": {}}, **extra)

    models = {
        "a/llama-3.1-8b-instruct": at("a"), "b/Llama-3.1-8B-Instruct": at("b"),
        "a/llama-3.1-8b": at("a"), "b/llama-3.1-8b": at("b"),                       # base or instruct?
        "a/llama-3.1-8b-instruct-turbo": at("a"), "b/llama-3.1-8b-instruct-turbo": at("b"),  # each host's own tier
        "a/glm-5.3-fp8": at("a"), "b/glm-5.3": at("b"),
        "a/gpt-5": at("a"), "b/gpt-5": at("b"), "a/gpt-5-chat": at("a"), "a/gpt-5-2025-08-07": at("a"),
        "bedrock/x/kimi-k9": at("bedrock"), "us.moonshotai.kimi-k9": at("bedrock_converse"),  # one host
        "a/glm-7": at("a"), "b/glm-7": at("b", inp=None),
    }
    groups = site.group_hosts(models)
    assert {i: g["group"] for i, g in groups.items()} == {
        "a/llama-3.1-8b-instruct": "llama-3-1-8b-instruct", "b/Llama-3.1-8B-Instruct": "llama-3-1-8b-instruct",
        "a/gpt-5": "gpt-5", "b/gpt-5": "gpt-5",
    }
    assert groups["a/gpt-5"]["undated"] and not groups["a/llama-3.1-8b-instruct"]["undated"]


def test_openrouter_listings_belong_to_openrouter():
    assert site.host_of({"provider": "z-ai", "sources": {"openrouter": {}}}) == "openrouter"
    assert site.host_of({"provider": "deepseek", "sources": {"openrouter": {}, "litellm": {}}}) == "openrouter"
    assert site.host_of({"provider": "vertex_ai-anthropic_models", "sources": {"litellm": {}}}) == "vertex_ai"


@needs_node
def test_far_off_prices_are_marked():
    code = """[[1, 2, 3, 40], [1, 6], [1, 4], [0.1, 1, 1]].map(prices =>
        cheapestPerHost(prices.map((p, i) => ({ host: 'h' + i, price: p })), m => m.price).map(r => r.odd))"""
    assert run_js(code, site.HOSTS_JS) == [[False, False, False, True], [True, True], [False, False], [True, False, False]]


@needs_node
def test_hosts_in_calculator_and_on_the_hosts_page(built):
    data = read(built, "data/models.json")
    calculator = f"""(models => {{
        const selected = models.find(m => m.id === 'hostc/acme/Big-2');
        const usage = {{ input: 1000000, output: 0, cachedShare: 0 }};
        return compareHosts(models, selected, usage).map(r => [r.host, r.price]);
    }})(decodeModels({data}))"""
    assert run_js(calculator, site.CALCULATOR_JS) == [["hostb", 1], ["hostc", 3]]
    page = f"""(groups => groups.map(g => [g.name, g.hosts, g.low.host, g.high.host, g.spread]))(
        findGroups(buildGroups(decodeModels({data}), '2026-12-22'), DEFAULTS))"""
    assert run_js(page, site.HOSTS_PAGE_JS) == [["Big 2", 2, "hostb", "hostc", 3]]
    later = f"buildGroups(decodeModels({data}), '2100-01-01').length"
    assert run_js(later, site.HOSTS_PAGE_JS) == 0  # one of the two hosts has shut it down


# ------------------------------------------------------------------ media prices

@needs_node
def test_media_prices_are_only_ordered_within_a_unit(built):
    data = read(built, "data/media.json")
    script = site.MEDIA_JS.replace("__DEFAULT_MEASURE__", "'image|output'").replace("__UNITS__", "{}")
    code = f"""(prices => {{
        const find = extra => findPrices(prices, {{ ...DEFAULTS, ...extra }}).map(p => p.price);
        return [prices.length, find({{}}), find({{ sort: 'price_desc' }}), find({{ measure: 'second|output' }}),
                find({{ measure: '', sort: 'price_asc' }}).length, commonMeasure(prices, 'audio', 'image|output'),
                formatUnitPrice(0.000001), formatUnitPrice(0.0375), measureLabel('second|input')];
    }})(decodeMedia({data}))"""
    count, cheap_first, dear_first, seconds, everything, audio, tiny, small, label = run_js(code, script)
    assert (count, everything) == (4, 4)
    assert cheap_first == [0.02, 0.04] and dear_first == [0.04, 0.02]
    assert seconds == [0.000001]  # input and output seconds are different measures
    assert audio == "second|input"
    assert (tiny, small, label) == ("$0.000001", "$0.0375", "per second of input")


def test_media_page(built):
    html = read(built, "media.html")
    assert '<option value="image|output" selected>Per image (2)</option>' in html
    assert '<option value="second|input">Per second of input (1)</option>' in html
    assert "3 models that charge" in html


def test_site_works_without_media_and_shutdown_dates(built, prices, tmp_path):
    (tmp_path / "data/current/media.json").unlink()
    for entry in prices["models"].values():
        entry.pop("deprecation_date", None)
    (tmp_path / "data/current/prices.json").write_text(json.dumps(prices), encoding="utf-8")
    site.main()
    assert json.loads(read(built, "data/media.json"))["models"] == []
    assert "0 models that charge" in read(built, "media.html")


# --------------------------------------------------------------- shutdown dates

def test_shutdown_dates_are_validated(built):
    data = json.loads(read(built, "data/models.json"))
    column = data["fields"].index("shutdown")
    shutdown = {row[0]: row[column] for row in data["models"]}
    assert shutdown["acme/gone"] == "2026-01-31"
    assert shutdown["acme/big"] == 0
    assert [site.valid_date(v) for v in ("2026-02-30", "soon", None, "<b>")] == [None] * 4


@needs_node
def test_shutdown_text():
    code = """['2026-12-21', '2026-12-22', '2027-01-05'].map(shutdown => shutdownText({ shutdown }, '2026-12-22'))"""
    assert run_js(code) == ["Shut down on Dec 21, 2026", "Shuts down on Dec 22, 2026", "Shuts down on Jan 5, 2027"]


def test_navigation_lists_every_page(built):
    for page in site.PAGES:
        html = read(built, page)
        for target in site.PAGES[1:]:
            assert html.count(f'href="{target}"') >= 3  # navigation, mobile menu, footer


# ----------------------------------------------------------------- stylesheet

# Classes that only mark elements for scripts and have no style of their own
HOOK_CLASSES = {"sort-arrow", "copy-btn", "example", "group"}


def css_classes():
    css = site.SITE_CSS.read_text(encoding="utf-8")
    return {re.sub(r"\\(.)", r"\1", name) for name in re.findall(r"\.((?:\\.|[\w-])+)", css)}


def used_classes(html):
    """Classes in the HTML and in the scripts, where they can sit in any string of utility classes."""
    page = re.sub(r"<script>.*?</script>", "", html, flags=re.S)
    script = "".join(inline_scripts(html))
    for dynamic in ("${color}", "${colors}"):  # one of a few colors: checked in the next test
        script = script.replace(dynamic, "")
    texts = re.findall(r'class="([^"]*)"', page)
    # In a template, class="a ${x ? 'b' : ''}": keep the a and the quoted parts
    for value in re.findall(r'class="((?:[^"$]|\$\{[^}]*\})*)"', script):
        texts.append(re.sub(r"\$\{[^}]*\}", " ", value))
    utility = r"(?:[a-z-]+:)*(?:bg|text|border|font|p[xytblr]?|m[xytblr]?)-[a-z0-9./\[\]-]+"
    texts += re.findall(rf"'((?:{utility})(?: {utility})*)'", script)
    return {name for text in texts for name in text.split() if re.search(r"[a-z]", name) and not re.search(r"-$|--", name)}


def test_every_class_is_in_the_stylesheet(built):
    known = css_classes() | HOOK_CLASSES
    for page in site.PAGES:
        used = used_classes(read(built, page))
        assert len(used) > 50
        assert not used - known, f"{page}: rebuild scripts/css/site.css, see the top of generate_site.py"


def test_dynamic_classes_are_in_the_stylesheet():
    known = css_classes()
    for _, _, color, _ in site.CHANGE_GROUPS:
        assert {f"text-{color}-700", f"bg-{color}-500"} <= known
    assert {"bg-green-50", "bg-red-50"} <= known


def test_missing_class_is_noticed():
    html = """<p class="mb-4 nope-1"></p><script>x = `<i class="p-4 nope-2 ${a ? 'bg-nope-3' : ''}">` + badge('text-nope-4 p-4')</script>"""
    assert used_classes(html) - css_classes() == {"nope-1", "nope-2", "bg-nope-3", "text-nope-4"}


def test_pages_use_the_static_stylesheet_and_small_icons(built):
    assert (built / "site.css").read_bytes() == site.SITE_CSS.read_bytes()
    for page in site.PAGES:
        html = read(built, page)
        assert f'href="site.css?v={site.css_version()}"' in html
        assert "cdn.tailwindcss.com" not in html
        assert 'src="images/logo-64.png" alt="" width="32" height="32"' in html
        assert html.count("images/icon.jpg") == 1  # og:image
        assert '<a href="#main"' in html and '<main id="main"' in html


def test_icons_are_small():
    images = Path(site.__file__).resolve().parent.parent / "images"
    assert all((images / name).stat().st_size < 30_000 for name in site.IMAGES if name != "icon.jpg")


# ------------------------------------------------------------- search and batch

@needs_node
def test_search_ignores_separators():
    models = ["claude-sonnet-5.6", "claude-sonnet-5-6", "gpt-4.1", "gpt-4-1106-preview", "llama-3.1-8b", "qwen-35b", "[odd"]
    code = f"""(models => ['sonnet 5.6', 'sonnet-5-6', 'claude_sonnet_5 6', 'gpt4.1', 'gpt41', 'gpt4', 'llama3 1 8B', '3.5', '[ODD', '']
        .map(q => models.filter(m => matchesSearch(m, q)).map(m => m.id)))({json.dumps(models)}.map(id => ({{ id, name: 'x', provider: 'y' }})))"""
    *spellings, dot, joined, family, llama, number, odd, everything = run_js(code)
    assert spellings == [models[:2]] * 3
    assert dot == joined == ["gpt-4.1"]
    assert family == ["gpt-4.1", "gpt-4-1106-preview"]
    assert (llama, number, odd, everything) == (["llama-3.1-8b"], [], ["[odd"], models)


def batch_prices(prices):
    prices["models"] = {
        "a/big": model("Big", 10, 10, supports_vision=True, context_window=1000000),
        "a/big:batch": model("Big (batch)", 5, 5, supports_vision=True, context_window=1000000),
        "a/small": model("Small", 1, 1, supports_vision=True, context_window=200000),
        "a/tiny": model("Tiny", 0.5, 0.5, supports_vision=True, context_window=32000),
        "a/blind": model("Blind", 0.1, 0.1, context_window=1000000),
        "a/mute": model("Mute", 0.1, 0.1, supports_vision=True, supports_function_calling=False, context_window=1000000),
    }
    return prices


@needs_node
def test_alternatives_keep_abilities_and_context(prices):
    data = json.dumps(site.build_models_data(batch_prices(prices)))
    code = f"""(models => {{
        const usage = {{ input: 2000, output: 500, cachedShare: 0 }}, big = models[0];
        const run = (context, batch = '0', m = big) => {{
            const need = alternativeNeeds(m, usage, {{ context, batch }});
            return [findAlternatives(models, m, usage, need, 6).map(a => a.model.name), needsText(m, usage, need)];
        }};
        return [run('half'), run('same'), run('any'), run('half', '1'), run('any', '0', models[1])];
    }})(decodeModels({data}))"""
    half, same, anything, batch, from_batch = run_js(code, site.CALCULATOR_JS)
    assert half == [["Small"], "Required: chat model, vision, function calling, at least 200k context, answers in real time."]
    assert same[0] == []
    assert anything == [["Tiny", "Small"], "Required: chat model, vision, function calling, room for 2,500 tokens, answers in real time."]
    assert batch[0] == ["Small", "Big (batch)"]
    assert from_batch[0] == ["Tiny", "Small"]


@needs_node
def test_batch_is_opt_in(prices):
    data = json.dumps(site.build_models_data(batch_prices(prices)))
    assert "a/big:batch" not in [i for i, _ in site.cheapest_models(prices)]
    code = f"""(models => ['0', '1'].map(batch => findModels(models, readNeed({{ ...DEFAULTS, streaming: '0', price: '50', batch }}))
        .some(m => m.id === 'a/big:batch')))(decodeModels({data}))"""
    assert run_js(code, site.FIND_JS) == [False, True]


# ------------------------------------------------------- state, side by side, days

@needs_node
def test_calculator_and_finder_state_in_the_url():
    code = "stateToQuery({ ...DEFAULTS, in: '5000', cached: '20' }, [['model', 'a/b:batch']])"
    assert run_js(code, site.CALCULATOR_JS) == "model=a%2Fb%3Abatch&in=5000&cached=20"
    assert run_js("stateToQuery({ ...DEFAULTS, vision: '1', streaming: '0', category: 'code' })", site.FIND_JS) == "vision=1&streaming=0&category=code"


@needs_node
def test_side_by_side_table(built):
    data = read(built, "data/models.json")
    html = run_js(f"comparisonHtml(decodeModels({data}).filter(m => ['Balanced', 'Big', 'Old Router'].includes(m.name) || m.id.startsWith('evil')))", site.COMPARE_JS)
    assert html.count('scope="col"') == 4
    assert html.count("lowest") == 3  # input, output and blended; only one cached price is known
    assert "Varies" in html and "<img src=x" not in html


@needs_node
def test_changes_of_one_model(built):
    script = site.CHANGELOG_JS.replace("__GROUP_LIMIT__", "8").replace("__OLDEST_SHOWN__", "''")
    archive = read(built, "data/changelog-archive.json")
    found = run_js(f"findChanges({archive}, 'balanced').map(d => [d[0], d[1].length])", script)
    assert found == [["2026-12-20", 1], ["2026-10-01", 2]]


def test_days_have_anchors(built):
    html = read(built, "changelog.html")
    assert '<div id="2026-12-20" class="timeline-item' in html and '<a href="#2026-12-20"' in html
    assert 'id="day" min="2026-10-01" max="2026-12-20"' in html


def test_incomparable_hosts_are_left_out():
    def at(provider, inp=1, out=2):
        return model("X", inp, out, provider=provider, sources={"litellm": {}})

    models = {f"{host}/glm-5.3": at(host) for host in ("a", "b", "github_copilot", "refuseless")}
    models["hyperbolic/glm-5.3"] = at("hyperbolic", 0.12, 0.3)
    models |= {"a/mistral-medium-3": at("a"), "b/mistral-medium-3": at("b")}
    assert set(site.group_hosts(models)) == {"a/glm-5.3", "b/glm-5.3"}
