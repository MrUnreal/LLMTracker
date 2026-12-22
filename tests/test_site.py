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
            "acme/embed": model("Embed", 0.002, 0.0, model_type="embedding", category="embedding"),
            XSS_ID: model(XSS, 2.0, 3.0, provider=XSS),
        },
    }


@pytest.fixture
def built(prices, tmp_path, monkeypatch):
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
    for path, data in {"current/prices.json": prices, "changelog/latest.json": {"changes": days["2026-12-20"][:3]},
                       **{f"changelog/{d}.json": {"changes": c} for d, c in days.items()}}.items():
        file = tmp_path / "data" / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(json.dumps(data), encoding="utf-8")
    site.main()
    return tmp_path / "website"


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
        const location = { search: '', pathname: '/' };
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
    ids = [model_id for model_id, _ in site.cheapest_models(prices["models"])]
    assert ids == ["acme/balanced", "acme/big", XSS_ID, "acme/cheap-input"]


def test_cheapest_lists_a_model_sold_by_many_hosts_once():
    models = {"a/x": model("Llama 3.1 8b Instruct", 1, 1), "b/x": model("Meta: Llama 3.1 8B Instruct (batch)", 2, 2),
              "c/x": model("Llama 3.1 70b Instruct", 3, 3)}
    assert [i for i, _ in site.cheapest_models(models)] == ["a/x", "c/x"]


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
    assert "October 1, 2026</h2>" not in html  # older than 30 days: loaded on demand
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
    assert descending[0] == 2 and descending[-2:] == [None, None]
    assert found == ["acme/balanced"]
    assert query == "q=acme+bal"
    assert all_types == "type=all"


@needs_node
def test_calculator_costs_and_alternatives(built):
    data = read(built, "data/models.json")
    code = f"""(models => {{
        const get = id => models.find(m => m.id === id);
        const usage = (input, output, cachedShare = 0) => ({{ input, output, cachedShare }});
        const names = (id, u) => findAlternatives(models, get(id), u, 6).map(a => a.model.name);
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
    assert everything == ["Balanced", "Big", XSS, "Cheap Input"]  # chat only, no variable prices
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
    assert [i for i, _ in site.cheapest_models(models)] == ["c/x"]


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
