"""
LLM Price Tracker - Static Site Generator

Purpose: Build static website from pricing data with professional branding.

Input:
- data/current/prices.json
- data/current/media.json (optional, prices per image, second and so on)
- data/changelog/latest.json
- data/changelog/YYYY-MM-DD.json

Output:
- website/*.html (index, compare, calculator, hosts, find, media, changelog, api)
- website/data/prices.json (full data, minified, public URL)
- website/data/changelog.json (latest changes, minified, public URL)
- website/data/models.json (slim data the pages load)
- website/data/media.json (prices per unit, loaded by the media page)
- website/data/history.json (price change points per model)
- website/data/changelog-archive.json (all days, loaded on demand)
- website/site.css, website/images/* (copied from scripts/css/site.css and images/)
- website/sitemap.xml, website/robots.txt

Styles: scripts/css/site.css is built by Tailwind and committed, so that generating the
site needs Python only. After using a class for the first time, rebuild it from the
project root (needs node; tests/test_site.py fails when a class is missing):

    npx --yes tailwindcss@3.4.17 -c scripts/css/tailwind.config.js -i scripts/css/input.css -o scripts/css/site.css --minify
"""

import hashlib
import json
import re
import shutil
from collections import Counter
from datetime import datetime, timedelta, timezone
from html import escape
from pathlib import Path
from typing import Any


# Paths
PROJECT_ROOT = Path(__file__).parent.parent
DATA_DIR = PROJECT_ROOT / "data"
CURRENT_DIR = DATA_DIR / "current"
CHANGELOG_DIR = DATA_DIR / "changelog"
WEBSITE_DIR = PROJECT_ROOT / "website"
SITE_CSS = Path(__file__).parent / "css" / "site.css"
IMAGES = ["icon.jpg", "logo-64.png", "favicon-32.png", "apple-touch-icon.png"]

BASE_URL = "https://mrunreal.github.io/LLMTracker/"
RAW_URL = "https://raw.githubusercontent.com/MrUnreal/LLMTracker/main/data/"
PAGES = ["index.html", "compare.html", "calculator.html", "hosts.html", "find.html", "media.html",
         "changelog.html", "api.html"]

CHANGELOG_DAYS = 30        # days rendered statically on the changelog page
CHANGELOG_GROUP_LIMIT = 8  # rows per group before "Show all"

PRICE_FIELDS = ("input_per_million", "output_per_million")

# Order of the columns in website/data/models.json
MODEL_FIELDS = ["id", "name", "provider", "input", "output", "cache_read",
                "context", "type", "category", "flags", "tiers",
                "shutdown", "group", "host", "region"]
FLAG_VISION, FLAG_FUNCTIONS, FLAG_STREAMING, FLAG_OPENROUTER, FLAG_TIERED, FLAG_TIME_VARYING = 1, 2, 4, 8, 16, 32
FLAG_UNDATED = 64  # sold under a name that dated snapshots also exist for
FLAG_BATCH = 128   # asynchronous: results come within hours, not in the response

TYPE_LABELS = {
    "chat": "💬 Chat/Text",
    "image_generation": "🖼️ Image",
    "embedding": "📊 Embedding",
    "audio": "🔊 Audio",
    "rerank": "🔀 Rerank",
    "video": "🎬 Video",
    "ocr": "📄 OCR",
}


def load_json(filepath: Path) -> dict[str, Any]:
    """Load a JSON file and return its contents."""
    if not filepath.exists():
        return {}
    with open(filepath, "r", encoding="utf-8") as f:
        return json.load(f)


def save_file(filepath: Path, content: str) -> None:
    """Save content to a file."""
    filepath.parent.mkdir(parents=True, exist_ok=True)
    with open(filepath, "w", encoding="utf-8", newline="\n") as f:
        f.write(content)
    print(f"✓ Generated: {filepath} ({len(content.encode('utf-8')) / 1024:,.0f} KB)")


def compact_json(data: Any) -> str:
    """Serialize without whitespace."""
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def js_literal(data: Any) -> str:
    """Serialize a value so that it is safe inside an inline <script>."""
    text = json.dumps(data, separators=(",", ":"))
    return text.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


# ---------------------------------------------------------------- data helpers

def clean_price(value: Any) -> int | float | None:
    """Return a price, or None when it is variable (null, or an old negative sentinel)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not value >= 0:
        return None
    value = round(value, 6)
    return int(value) if value == int(value) else value


def model_prices(model: dict) -> tuple[int | float | None, int | float | None]:
    """Return (input, output) price per million tokens."""
    pricing = model.get("pricing") or {}
    return clean_price(pricing.get("input_per_million")), clean_price(pricing.get("output_per_million"))


def blended_price(inp: float | None, out: float | None) -> float | None:
    """Price per million tokens at 3 parts input to 1 part output."""
    if inp is None or out is None:
        return None
    return (3 * inp + out) / 4


def model_type(model: dict) -> str:
    """Return the canonical model type (old data has both spellings of image)."""
    kind = model.get("model_type") or "chat"
    return "image_generation" if kind == "image" else kind


def format_price(price: float | None) -> str:
    """Format a price per million tokens. Keep in step with formatPrice() in COMMON_JS."""
    price = clean_price(price)
    if price is None:
        return "Varies"
    if price == 0:
        return "Free"
    whole, decimals = f"{price:,.{6 if price < 0.01 else 4}f}".split(".")
    return f"${whole}.{decimals.rstrip('0').ljust(2, '0')}"


def format_context(ctx: int | None) -> str:
    """Format context window for display."""
    if not ctx:
        return "-"
    if ctx >= 1_000_000:
        return f"{ctx / 1_000_000:.1f}M"
    if ctx >= 1_000:
        return f"{ctx // 1_000}k"
    return str(ctx)


def parse_time(value: Any) -> datetime | None:
    """Parse an ISO timestamp."""
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def valid_date(value: Any) -> str | None:
    """Return a YYYY-MM-DD date, or None when it is missing or malformed."""
    try:
        return datetime.strptime(str(value), "%Y-%m-%d").strftime("%Y-%m-%d")
    except ValueError:
        return None


def is_shut_down(model: dict, prices: dict) -> bool:
    """True when the model's shutdown date had passed when the data was generated."""
    date = valid_date(model.get("deprecation_date"))
    return bool(date and date < str(prices.get("generated_at") or "")[:10])


def is_batch(model_id: str, model: dict) -> bool:
    """True for the cheaper asynchronous variant of a model."""
    return model_id.endswith(":batch") or "(batch)" in (model.get("display_name") or "").lower()


# ------------------------------------------------- same model at several hosts

HOST_ALIASES = {"bedrock_converse": "bedrock", "bedrock_mantle": "bedrock"}

# What hosts put in front of a model name: "us.anthropic.", "databricks-", "openai-", ...
NAME_PREFIX = re.compile(
    r"^(?:system\.ai\.|databricks-|fw-|(?:ai21|amazon|anthropic|cohere|deepseek|google|meta|minimax|mistral|mistralai|"
    r"moonshot|moonshotai|nvidia|openai|qwen|writer|xai|zai)\.|(?:anthropic|openai|nvidia)-|meta-(?=llama))"
)
REGION = re.compile(
    r"^(?:us|eu|jp|au|ca|uk|in|apac|global|us-gov|(?:us|eu|ap|ca|sa|me|af|il|mx|cn)-(?:gov-)?"
    r"(?:north|south|east|west|central|northeast|southeast|northwest|southwest|guangzhou|singapore|beijing|shanghai)(?:-?\d)?)$"
)


# Not comparable: subscription plans, and a host that sells modified models under the original names
EXCLUDED_HOSTS = {"github_copilot", "opencode_go", "refuseless"}
# Placeholder prices: the feed gives nine Hyperbolic models from 3B to 405B this same price
STALE_PRICES = {("hyperbolic", 0.12, 0.3)}


def host_of(model: dict) -> str:
    """Who sells a listing. OpenRouter lists models under their maker's name."""
    if "openrouter" in (model.get("sources") or {}):  # its price wins when both feeds have the id
        return "openrouter"
    provider = model.get("provider") or "Unknown"
    return "vertex_ai" if provider.startswith("vertex_ai-") else HOST_ALIASES.get(provider, provider)


def underlying_model(model_id: str) -> tuple[str, str] | None:
    """
    Return (key, region): listings with the same key are the same model.

    Everything that can make a product different stays in the key: version, size, date,
    quantisation and suffixes such as thinking, preview or batch. A missed match is
    better than a wrong one, so names that do not say which version they mean give None.
    """
    text = model_id.lower()
    if "ft:" in text or "commitment" in text or "latest" in text:
        return None
    *path, name = text.split("/")
    region = next((part for part in path if REGION.match(part)), "")
    head, _, rest = name.partition(".")
    if rest and REGION.match(head):
        region, name = head, rest
    while (stripped := NAME_PREFIX.sub("", name)) != name:
        name = stripped
    name = re.sub(r"-v[12]:0$|@(?:default|001)$", "", name)               # Bedrock and Vertex revisions
    name = re.sub(r"(\d)p(\d)", r"\1.\2", name)                           # glm-5p3 is glm-5.3
    name = re.sub(r"(20\d\d)(\d\d)(\d\d)(?!\d)", r"\1-\2-\3", name)
    name = re.sub(r"^([a-z]+)(\d)", r"\1-\2", name)                       # llama3 is llama-3
    key = re.sub(r"[^a-z0-9]+", "-", name).strip("-")
    key = re.sub(r"^claude-(\d)-(?:(\d)-)?(opus|sonnet|haiku)\b",         # claude-4.5-haiku is claude-haiku-4.5
                 lambda m: "-".join(filter(None, ("claude", m[3], m[1], m[2]))), key)
    if not re.search(r"\d", key) or re.fullmatch(r"mistral-7b(-instruct)?", key):
        return None
    if key == "mistral-medium-3":  # Mistral itself serves 3.5 under this name, others 3.0
        return None
    return key, region


def group_hosts(models: dict) -> dict[str, dict]:
    """
    Map model id to {"group", "host", "region", "undated"} for the priced chat models
    that at least two hosts sell. "undated" marks names that dated snapshots also exist for.
    """
    named = {}
    for model_id, model in models.items():
        found = underlying_model(model_id) if model_type(model) == "chat" else None
        if found:
            named[model_id] = found
    keys = {key for key, _ in named.values()}
    
    def is_ambiguous(key: str) -> bool:
        if re.match(r"(?:claude|gpt|grok)-", key):
            return False  # closed models: gpt-5-chat and grok-4-fast are products of their own
        # "llama-3.1-8b" is the base model at one host and the instruct version at another
        if any(key + suffix in keys for suffix in ("-instruct", "-it", "-chat", "-v0-1", "-instruct-v0-1")):
            return True
        # "-fast" and "-turbo" on top of an open model are each host's own serving tier
        base, _, suffix = key.rpartition("-")
        return suffix in ("fast", "turbo", "spot") and base in keys
    
    date_suffix = re.compile(r"-(?:20\d\d-\d\d-\d\d|\d\d-20\d\d|\d{4})$")
    undated = {date_suffix.sub("", key) for key in keys if date_suffix.search(key)}
    hosts: dict[str, set[str]] = {}
    result = {}
    for model_id, (key, region) in named.items():
        if is_ambiguous(key) or not all(model_prices(models[model_id])):
            continue
        host = host_of(models[model_id])
        if host in EXCLUDED_HOSTS or (host, *model_prices(models[model_id])) in STALE_PRICES:
            continue
        hosts.setdefault(key, set()).add(host)
        result[model_id] = {"group": key, "host": host, "region": region, "undated": key in undated}
    return {model_id: info for model_id, info in result.items() if len(hosts[info["group"]]) > 1}


def build_media_data(media: dict) -> dict:
    """Build media.json for the site: models priced per image, second, page and so on."""
    rows = []
    for model_id, model in (media.get("models") or {}).items():
        prices = [
            [p["unit"], p.get("side") or "output", p["price"], p.get("variant") or 0]
            for p in model.get("prices") or []
            if p.get("unit") and isinstance(p.get("price"), (int, float)) and p["price"] > 0
        ]
        if prices:
            rows.append([model_id, model.get("display_name") or model_id, model.get("provider") or "Unknown",
                         model_type(model), valid_date(model.get("deprecation_date")) or 0, prices])
    return {"generated_at": media.get("generated_at"),
            "fields": ["id", "name", "provider", "type", "shutdown", "prices"], "models": rows}


def build_models_data(prices: dict) -> dict:
    """Build the slim models.json: one array per model, columns named in "fields"."""
    rows = []
    groups = group_hosts(prices.get("models", {}))
    for model_id, model in prices.get("models", {}).items():
        group = groups.get(model_id) or {}
        inp, out = model_prices(model)
        pricing = model.get("pricing") or {}
        flags = (
            (FLAG_VISION if model.get("supports_vision") else 0)
            | (FLAG_FUNCTIONS if model.get("supports_function_calling") else 0)
            | (FLAG_STREAMING if model.get("supports_streaming") else 0)
            | (FLAG_OPENROUTER if "openrouter" in (model.get("sources") or {}) else 0)
            | (FLAG_TIERED if pricing.get("tiered") else 0)
            | (FLAG_TIME_VARYING if pricing.get("time_varying") else 0)
            | (FLAG_UNDATED if group.get("undated") else 0)
            | (FLAG_BATCH if is_batch(model_id, model) else 0)
        )
        rows.append([
            model_id,
            model.get("display_name") or model_id,
            model.get("provider") or "Unknown",
            inp,
            out,
            clean_price(pricing.get("cache_read_per_million")),
            model.get("context_window") or 0,
            model_type(model),
            model.get("category") or "standard",
            flags,
            # [above this many prompt tokens, input, output, cache read]
            [[t["above_tokens"], t["input_per_million"], t["output_per_million"], t.get("cache_read_per_million")]
             for t in pricing.get("tiers") or []] or 0,
            valid_date(model.get("deprecation_date")) or 0,
            group.get("group") or 0,
            group.get("host") or 0,
            group.get("region") or 0,
        ])
    return {"generated_at": prices.get("generated_at"), "fields": MODEL_FIELDS, "models": rows}


def load_changelogs() -> list[dict]:
    """Load the dated changelog files, newest first, as {"date", "changes"}."""
    changelogs = []
    for file in sorted(CHANGELOG_DIR.glob("*.json"), reverse=True):
        try:
            datetime.strptime(file.stem, "%Y-%m-%d")
        except ValueError:
            continue  # latest.json
        try:
            changes = load_json(file).get("changes") or []
        except (OSError, ValueError) as e:
            print(f"⚠ Skipped unreadable changelog {file.name}: {e}")
            continue
        changelogs.append({"date": file.stem, "changes": normalize_changes(changes)})
    return changelogs


def normalize_changes(changes: list[dict]) -> list[dict]:
    """Turn negative prices into None and reclassify the changes that affects."""
    result = []
    for change in changes:
        change = dict(change)
        if change.get("field") in PRICE_FIELDS:
            old, new = clean_price(change.get("old_value")), clean_price(change.get("new_value"))
            if old == new:
                continue  # e.g. one sentinel value to another
            change["old_value"], change["new_value"] = old, new
            if old is None or new is None:
                change["change_type"] = "pricing_change"
                change["percent_change"] = None
        result.append(change)
    return result


def change_kind(change: dict) -> str:
    """One of price_decrease, price_increase, new_model, removed_model, other."""
    kind = change.get("change_type")
    return kind if kind in ("price_decrease", "price_increase", "new_model", "removed_model") else "other"


def build_history(changelogs: list[dict], prices: dict) -> dict:
    """
    Build price change points per current model from the dated changelogs.

    models[id] = {"added": date?, "input": [[date, price], ...]?, "output": ...?, "partial": true?}
    The first point is the price when tracking of the model began. A price of null
    means variable. "partial" marks models with a change that no changelog recorded.
    """
    models = prices.get("models", {})
    days = sorted(changelogs, key=lambda c: c["date"])
    today = str(prices.get("generated_at") or "")[:10]
    first_date = days[0]["date"] if days else today
    added: dict[str, str] = {}
    known: dict[tuple[str, str], float | None] = {}
    series: dict[tuple[str, str], list[list]] = {}
    partial: set[str] = set()

    def record(key: tuple[str, str], date: str, old: float | None, new: float | None) -> None:
        points = series.setdefault(key, [[added.get(key[0], first_date), old]])
        if len(points) > 1 and points[-1][0] == date:
            points.pop()
        if points[-1][1] != new:
            points.append([date, new])
        known[key] = new

    for day in days:
        date = day["date"]
        for change in day["changes"]:
            model_id, field, kind = change.get("model_id"), change.get("field"), change_kind(change)
            if model_id not in models:
                continue
            if field in PRICE_FIELDS:
                key = (model_id, field)
                if key in known and known[key] != change["old_value"]:
                    partial.add(model_id)
                record(key, date, change["old_value"], change["new_value"])
            elif kind == "new_model" and isinstance(change.get("new_value"), dict):
                keys = [(model_id, f) for f in PRICE_FIELDS]
                if not any(k in known for k in keys):
                    added[model_id] = date
                for key in keys:
                    value = clean_price(change["new_value"].get(key[1]))
                    if key in known and known[key] != value:
                        record(key, date, known[key], value)  # came back at another price
                    known[key] = value

    result = {}
    for model_id, model in models.items():
        current = dict(zip(PRICE_FIELDS, model_prices(model)))
        entry: dict[str, Any] = {}
        if model_id in added:
            entry["added"] = added[model_id]
        for field in PRICE_FIELDS:
            key = (model_id, field)
            if key in known and known[key] != current[field]:
                record(key, today, known[key], current[field])
                partial.add(model_id)
            if len(series.get(key, [])) > 1:
                entry[field.split("_")[0]] = series[key]
        if model_id in partial and len(entry) > ("added" in entry):
            entry["partial"] = True
        if entry:
            result[model_id] = entry
    return {"generated_at": prices.get("generated_at"), "first_date": first_date, "models": result}


def pick_default_model(prices: dict, history: dict) -> str:
    """Pick a recent, mainstream model for the calculator, without naming any."""
    known_providers = prices.get("providers") or {}
    candidates = []
    for model_id, model in prices.get("models", {}).items():
        if model_type(model) != "chat" or not blended_price(*model_prices(model)) or is_shut_down(model, prices):
            continue
        score = (
            "openrouter" in (model.get("sources") or {}),
            model.get("provider") in known_providers,
            ":" not in model_id and not model_id.startswith("~"),  # variants and aliases
            bool(model.get("supports_function_calling")),
            model.get("category") == "standard",
            model.get("category") == "flagship",
            history["models"].get(model_id, {}).get("added", ""),
        )
        candidates.append((score, model_id))
    # max() keeps the first of equals; OpenRouter lists its newest models first
    return max(candidates, key=lambda c: c[0])[1] if candidates else ""


# --------------------------------------------------------------- page scaffold

def _page_url(page: str) -> str:
    """Public URL of a page."""
    return BASE_URL if page == "index.html" else BASE_URL + page


def css_version() -> str:
    """Short hash of the stylesheet, so that browsers fetch it again when it changes."""
    return hashlib.sha256(SITE_CSS.read_bytes().replace(b"\r\n", b"\n")).hexdigest()[:8]


def get_common_head(page: str, title: str, description: str) -> str:
    """Return common HTML head content with SEO and branding."""
    title, desc = escape(title), escape(description)
    return f'''<meta charset="UTF-8">
    <title>{title}</title>
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <meta name="description" content="{desc}">
    <meta name="keywords" content="LLM pricing, AI model costs, GPT pricing, Claude pricing, language model comparison">
    <meta property="og:title" content="{title}">
    <meta property="og:description" content="{desc}">
    <meta property="og:type" content="website">
    <meta property="og:url" content="{_page_url(page)}">
    <meta property="og:image" content="{BASE_URL}images/icon.jpg">
    <link rel="canonical" href="{_page_url(page)}">
    <meta name="twitter:card" content="summary">
    <link rel="icon" type="image/png" sizes="32x32" href="images/favicon-32.png">
    <link rel="apple-touch-icon" href="images/apple-touch-icon.png">
    <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
    <link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800&display=swap">
    <link rel="stylesheet" href="site.css?v={css_version()}">
'''


NAV_ITEMS = [
    ("compare.html", "📊 Compare", "compare"),
    ("calculator.html", "🧮 Calculator", "calculator"),
    ("hosts.html", "🏷️ Hosts", "hosts"),
    ("find.html", "🔍 Find Model", "find"),
    ("media.html", "🎨 Media", "media"),
    ("changelog.html", "📈 Changes", "changelog"),
    ("api.html", "📁 Data", "api"),
]


def get_nav(active_page: str = "") -> str:
    """Return navigation HTML with active state."""
    def nav_link(href: str, text: str, page_id: str) -> str:
        is_active = page_id == active_page
        base_classes = "px-3 xl:px-4 py-2 rounded-lg text-sm font-medium transition-all duration-200"
        if is_active:
            return f'<a href="{href}" aria-current="page" class="{base_classes} bg-brand-100 text-brand-700">{text}</a>'
        return f'<a href="{href}" class="{base_classes} text-gray-600 hover:text-brand-700 hover:bg-brand-50">{text}</a>'
    
    mobile_links = "".join(
        f'<a href="{href}"{' aria-current="page"' if page_id == active_page else ""} class="block px-4 py-2 rounded-lg text-gray-600 hover:bg-brand-50">{text}</a>'
        for href, text, page_id in NAV_ITEMS
    )
    
    return f'''
    <a href="#main" class="sr-only focus:not-sr-only focus:fixed focus:top-2 focus:left-2 focus:z-[60] focus:bg-white focus:text-brand-700 focus:px-4 focus:py-2 focus:rounded-lg focus:shadow-lg">Skip to content</a>
    <nav aria-label="Main" class="bg-white/95 backdrop-blur-md shadow-sm sticky top-0 z-50 border-b border-gray-100">
        <div class="max-w-7xl mx-auto px-4 sm:px-6 lg:px-8">
            <div class="flex justify-between h-16">
                <div class="flex items-center">
                    <a href="index.html" class="flex items-center space-x-2 group">
                        <img src="images/logo-64.png" alt="" width="32" height="32" class="w-8 h-8 rounded-lg">
                        <span class="text-xl font-bold bg-gradient-to-r from-brand-500 to-cyan-400 bg-clip-text text-transparent">
                            LLM Prices
                        </span>
                    </a>
                </div>
                <div class="hidden lg:flex items-center space-x-1">
                    {"".join(nav_link(*item) for item in NAV_ITEMS)}
                </div>
                <div class="flex items-center lg:hidden">
                    <button type="button" aria-label="Menu" aria-expanded="false" aria-controls="mobile-menu"
                            onclick="this.setAttribute('aria-expanded', !document.getElementById('mobile-menu').classList.toggle('hidden'))"
                            class="p-2 rounded-lg text-gray-600 hover:bg-gray-100">
                        <svg class="w-6 h-6" aria-hidden="true" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                            <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M4 6h16M4 12h16M4 18h16"/>
                        </svg>
                    </button>
                </div>
            </div>
        </div>
        <div id="mobile-menu" class="hidden lg:hidden border-t border-gray-100 bg-white px-4 py-3 space-y-1">
            {mobile_links}
        </div>
    </nav>
'''


def get_footer(prices: dict) -> str:
    """Return professional footer HTML."""
    year = datetime.now().year
    return f'''
    <footer class="bg-gray-900 text-white">
        <div class="max-w-7xl mx-auto px-4 py-12">
            <div class="grid md:grid-cols-4 gap-8 mb-8">
                <div class="md:col-span-2">
                    <div class="flex items-center space-x-2 mb-4">
                        <span class="text-2xl">💰</span>
                        <span class="text-xl font-bold">LLM Prices</span>
                    </div>
                    <p class="text-gray-400 text-sm max-w-md">
                        Real-time pricing tracker for AI language models. Compare costs across {len(prices.get("models", {})):,} models 
                        from OpenAI, Anthropic, Google, Meta, and more.
                    </p>
                </div>
                <div>
                    <h2 class="font-semibold mb-4">Tools</h2>
                    <ul class="space-y-2 text-sm text-gray-400">
                        <li><a href="compare.html" class="hover:text-white transition-colors">Model Comparison</a></li>
                        <li><a href="calculator.html" class="hover:text-white transition-colors">Cost Calculator</a></li>
                        <li><a href="hosts.html" class="hover:text-white transition-colors">Host Comparison</a></li>
                        <li><a href="find.html" class="hover:text-white transition-colors">Model Finder</a></li>
                        <li><a href="media.html" class="hover:text-white transition-colors">Image, Video and Audio</a></li>
                        <li><a href="api.html" class="hover:text-white transition-colors">Raw Data</a></li>
                    </ul>
                </div>
                <div>
                    <h2 class="font-semibold mb-4">Data Sources</h2>
                    <ul class="space-y-2 text-sm text-gray-400">
                        <li><a href="https://openrouter.ai" target="_blank" rel="noopener" class="hover:text-white transition-colors">OpenRouter</a></li>
                        <li><a href="https://github.com/BerriAI/litellm" target="_blank" rel="noopener" class="hover:text-white transition-colors">LiteLLM</a></li>
                        <li><a href="changelog.html" class="hover:text-white transition-colors">Price Changes</a></li>
                    </ul>
                </div>
            </div>
            <div class="border-t border-gray-800 pt-8 flex flex-col md:flex-row justify-between items-center">
                <p class="text-gray-400 text-sm">
                    Made with ❤️ by <a href="https://github.com/MrUnreal" class="text-gray-300 underline hover:text-white">MrUnreal</a>
                </p>
                <div class="flex items-center space-x-6 mt-4 md:mt-0">
                    <a href="https://github.com/MrUnreal/LLMTracker" class="text-gray-400 hover:text-white transition-colors flex items-center gap-2" target="_blank" rel="noopener">
                        <svg class="w-5 h-5" fill="currentColor" viewBox="0 0 24 24"><path fill-rule="evenodd" d="M12 2C6.477 2 2 6.484 2 12.017c0 4.425 2.865 8.18 6.839 9.504.5.092.682-.217.682-.483 0-.237-.008-.868-.013-1.703-2.782.605-3.369-1.343-3.369-1.343-.454-1.158-1.11-1.466-1.11-1.466-.908-.62.069-.608.069-.608 1.003.07 1.531 1.032 1.531 1.032.892 1.53 2.341 1.088 2.91.832.092-.647.35-1.088.636-1.338-2.22-.253-4.555-1.113-4.555-4.951 0-1.093.39-1.988 1.029-2.688-.103-.253-.446-1.272.098-2.65 0 0 .84-.27 2.75 1.026A9.564 9.564 0 0112 6.844c.85.004 1.705.115 2.504.337 1.909-1.296 2.747-1.027 2.747-1.027.546 1.379.202 2.398.1 2.651.64.7 1.028 1.595 1.028 2.688 0 3.848-2.339 4.695-4.566 4.943.359.309.678.92.678 1.855 0 1.338-.012 2.419-.012 2.747 0 .268.18.58.688.482A10.019 10.019 0 0022 12.017C22 6.484 17.522 2 12 2z" clip-rule="evenodd"/></svg>
                        <span class="text-sm">GitHub</span>
                    </a>
                    <a href="https://buymeacoffee.com/mrunrealgit" class="text-yellow-500 hover:text-yellow-400 transition-colors flex items-center gap-2" target="_blank" rel="noopener">
                        <span class="text-lg">☕</span>
                        <span class="text-sm">Support</span>
                    </a>
                </div>
            </div>
        </div>
    </footer>
'''


# ------------------------------------------------------------------ JavaScript
# Plain strings, not f-strings, so braces need no doubling.

COMMON_JS = r'''
        const FLAG = { vision: 1, functions: 2, streaming: 4, openrouter: 8, tiered: 16, timeVarying: 32, undated: 64, batch: 128 };
        
        // Model names, ids and providers come from third-party feeds: escape them in HTML
        function esc(value) {
            return String(value ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#x27;' }[c]));
        }
        
        // null means the price varies
        function toPrice(value) {
            return typeof value === 'number' && value >= 0 ? value : null;
        }
        
        function formatPrice(value) {
            const p = toPrice(value);
            if (p === null) return 'Varies';
            if (p === 0) return 'Free';
            const [whole, decimals] = p.toFixed(p < 0.01 ? 6 : 4).split('.');
            return '$' + Number(whole).toLocaleString('en-US') + '.' + decimals.replace(/0+$/, '').padEnd(2, '0');
        }
        
        // An amount of money: cents from $1 up, three significant digits below
        function formatCost(value) {
            if (value === 0) return '$0.00';
            if (value >= 1) return '$' + value.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
            const digits = Math.min(12, 2 - Math.floor(Math.log10(value)));
            return '$' + value.toFixed(digits).replace(/0+$/, '').replace(/\.(\d?)$/, (_, d) => '.' + d.padEnd(2, '0'));
        }
        
        function formatContext(ctx) {
            if (!ctx) return '-';
            if (ctx >= 1000000) return (ctx / 1000000).toFixed(1) + 'M';
            if (ctx >= 1000) return Math.floor(ctx / 1000) + 'k';
            return String(ctx);
        }
        
        // Output price; models such as embeddings have no output tokens to price
        function formatOutput(m) {
            return m.output === 0 && m.input > 0 && m.type !== 'chat' ? '-' : formatPrice(m.output);
        }
        
        // 3 parts input to 1 part output
        function blendedPrice(m) {
            return m.input === null || m.output === null ? null : (3 * m.input + m.output) / 4;
        }
        
        const collator = new Intl.Collator('en');  // much faster than localeCompare()
        
        // Compare two values; null sorts last in both directions
        function compareValues(a, b, direction) {
            if (a === null || b === null) return (a === null) - (b === null);
            const order = typeof a === 'string' ? collator.compare(a, b) : a - b;
            return direction === 'desc' ? -order : order;
        }
        
        const today = () => new Date().toISOString().slice(0, 10);
        const formatDate = date => new Date(date).toLocaleDateString('en-US', { year: 'numeric', month: 'short', day: 'numeric', timeZone: 'UTC' });
        
        function isShutDown(m, date) {
            return Boolean(m.shutdown) && m.shutdown < date;
        }
        
        const batchBadge = m => m.flags & FLAG.batch ?
            '<span class="inline-block text-xs bg-indigo-100 text-indigo-800 px-1.5 py-0.5 rounded sm:whitespace-nowrap" title="Asynchronous: results come within hours, not in the response">Batch, not real-time</span>' : '';
        
        function shutdownText(m, date) {
            return (isShutDown(m, date) ? 'Shut down on ' : 'Shuts down on ') + formatDate(m.shutdown);
        }
        
        // Red once it is gone, amber in the last 90 days, gray before that
        function shutdownBadge(m) {
            if (!m.shutdown) return '';
            const soon = new Date(Date.now() + 90 * 86400000).toISOString().slice(0, 10);
            const colors = isShutDown(m, today()) ? 'bg-red-100 text-red-800' : m.shutdown <= soon ? 'bg-amber-100 text-amber-800' : 'bg-gray-100 text-gray-600';
            return `<span class="inline-block text-xs ${colors} px-1.5 py-0.5 rounded sm:whitespace-nowrap">${shutdownText(m, today())}</span>`;
        }
        
        // Search text: lower case as it is, and with . - _ as spaces
        function searchForms(text) {
            const raw = text.toLowerCase();
            return { raw, spaced: raw.replace(/[.\-_\s]+/g, ' ') };
        }
        
        // One entry per word: the word and a pattern for its other spellings. "llama-3.1", "llama 3 1"
        // and "llama31" are the same, but "4.1" is neither "41" nor the start of "4-1106".
        function searchWords(query) {
            return query.toLowerCase().trim().replace(/\b(\d)\s+(?=\d\b)/g, '$1.').split(/\s+/).map(word => {
                let pattern = word.replace(/[.\-_]+/g, ' ').trim().replace(/[^a-z0-9 ]/g, '\\$&');
                if (/^[a-z]/.test(pattern)) pattern = pattern.replace(/\d(?=\d)/g, '$& ?');
                pattern = pattern.replace(/([a-z]) ?(?=\d)|(\d) ?(?=[a-z])/g, '$1$2 ?');
                return { word, other: new RegExp(pattern + (/\d$/.test(pattern) ? '(?!\\d)' : '')) };
            });
        }
        
        // Every word must occur in the name, id or provider
        let lastSearch = {};
        function matchesSearch(m, query) {
            if (lastSearch.query !== query) lastSearch = { query, words: searchWords(query) };
            m.search = m.search || searchForms(m.name + ' | ' + m.id + ' | ' + m.provider);
            return lastSearch.words.every(({ word, other }) => m.search.raw.includes(word) || other.test(m.search.spaced));
        }
        
        function decodeModels(data) {
            return data.models.map(row => {
                const m = {};
                data.fields.forEach((field, i) => { m[field] = row[i]; });
                m.input = toPrice(m.input);
                m.output = toPrice(m.output);
                m.cache_read = toPrice(m.cache_read);
                m.blended = blendedPrice(m);
                return m;
            });
        }
        
        async function fetchJson(url) {
            const response = await fetch(url);
            if (!response.ok) throw new Error(url + ': HTTP ' + response.status);
            return response.json();
        }
        
        function loadErrorHtml(what) {
            return `<div class="py-12 px-4 text-center text-red-700" role="alert"><p class="font-semibold">Could not load ${esc(what)}</p><p class="text-sm mt-1">Check your connection and reload the page.</p></div>`;
        }
        
        function debounce(fn, delay) {
            let timer;
            return (...args) => { clearTimeout(timer); timer = setTimeout(() => fn(...args), delay); };
        }
        
        // Text for the stale-data banner, or '' while the data is under 24 hours old
        function staleMessage(generatedAt, now) {
            const hours = (now - Date.parse(generatedAt)) / 3600000;
            if (!(hours > 24)) return '';
            const age = hours < 48 ? Math.floor(hours) + ' hours' : Math.floor(hours / 24).toLocaleString('en-US') + ' days';
            return `This pricing data is ${age} old. Current prices may differ.`;
        }
        
        function showStaleBanner() {
            const message = staleMessage(DATA_GENERATED_AT, Date.now());
            if (!message) return;
            const banner = document.createElement('div');
            banner.id = 'stale-banner';
            banner.setAttribute('role', 'status');
            banner.className = 'bg-amber-100 border-b border-amber-300 text-amber-900 text-sm text-center px-4 py-3 font-medium';
            banner.textContent = '⚠️ ' + message;
            document.querySelector('nav').after(banner);
        }
'''

# Filters kept in the URL and sortable column headers. A page that uses this defines
# DEFAULTS, CONTROLS (state key to element id, including "sort") and update().
FILTER_JS = r'''
        const el = id => document.getElementById(id);
        let extraParams = () => [];  // what a page keeps in the URL besides its controls
        
        function readState() {
            const state = {};
            for (const key in CONTROLS) {
                const control = el(CONTROLS[key]);
                state[key] = control.type === 'checkbox' ? (control.checked ? '1' : '0') : control.value.trim();
                if (control.type === 'number' && !state[key]) state[key] = '0';
            }
            return state;
        }
        
        function setControl(key, value) {
            const control = el(CONTROLS[key]);
            if (control.type === 'checkbox') { control.checked = value === '1'; return; }
            control.value = value;
            if (control.value !== value) control.value = DEFAULTS[key];  // not an option
        }
        
        // The URL holds what differs from the defaults, so a view can be shared
        function stateToQuery(state, extra = []) {
            const params = new URLSearchParams(extra);
            for (const key in DEFAULTS) {
                if (state[key] !== DEFAULTS[key]) params.set(key, state[key] || 'all');
            }
            return params.toString();
        }
        
        function restoreState() {
            const params = new URLSearchParams(location.search);
            for (const key in CONTROLS) {
                const value = params.has(key) ? params.get(key) : DEFAULTS[key];
                setControl(key, key !== 'q' && value === 'all' ? '' : value);
            }
        }
        
        // Browsers limit how often the URL may change, for example while a slider moves
        const showUrl = debounce(query => history.replaceState(null, '', (query ? '?' + query : location.pathname) + location.hash), 150);
        
        // Show the state in the URL and in the column headers
        function showState(state) {
            showUrl(stateToQuery(state, extraParams()));
            const [sortKey, direction] = (state.sort || '').split('_');
            document.querySelectorAll('th[data-key]').forEach(th => {
                const active = th.dataset.key === sortKey;
                if (active) th.setAttribute('aria-sort', direction === 'desc' ? 'descending' : 'ascending');
                else th.removeAttribute('aria-sort');
                th.querySelector('.sort-arrow').textContent = active ? (direction === 'desc' ? '▼' : '▲') : '';
            });
        }
        
        function listenToFilters() {
            for (const key in CONTROLS) {
                const control = el(CONTROLS[key]);
                if (key === 'q') control.addEventListener('input', debounce(update, 200));
                else control.addEventListener(['range', 'number'].includes(control.type) ? 'input' : 'change', update);
            }
            el('reset')?.addEventListener('click', () => {
                for (const key in CONTROLS) setControl(key, DEFAULTS[key]);
                update();
            });
            document.querySelector('thead')?.addEventListener('click', e => {
                const th = e.target.closest('th[data-key]');
                if (!th || !e.target.closest('button')) return;
                const [key, direction] = el('sort').value.split('_');
                const next = th.dataset.key !== key ? th.dataset.first || 'asc' : direction === 'asc' ? 'desc' : 'asc';
                el('sort').value = th.dataset.key + '_' + next;
                update();
            });
        }
'''

# Groups of listings of the same model, see group_hosts()
HOSTS_JS = r'''
        // One row per host, its cheapest listing first. price() gives what to compare, or null.
        function cheapestPerHost(listings, price) {
            const best = new Map();
            for (const m of listings) {
                const value = price(m);
                if (value === null || value <= 0) continue;
                const row = { model: m, host: m.host || m.provider, price: value };
                const other = best.get(row.host);
                // On a tie, prefer the listing that is not tied to a region
                if (!other || value < other.price || (value === other.price && !m.region && other.model.region)) best.set(row.host, row);
            }
            const rows = [...best.values()].sort((a, b) => a.price - b.price || a.host.localeCompare(b.host));
            // A price more than 5 times away from the others is more often a stale or wrong
            // entry in the price feed than an offer. With two hosts there is no telling which.
            const middle = rows.length ? (rows[(rows.length - 1) >> 1].price + rows[rows.length >> 1].price) / 2 : 0;
            const twoFarApart = rows.length === 2 && rows[1].price > 5 * rows[0].price;
            rows.forEach(row => { row.odd = twoFarApart || (rows.length > 2 && (row.price > 5 * middle || row.price < middle / 5)); });
            return rows;
        }
'''

HOSTS_PAGE_JS = HOSTS_JS + FILTER_JS + r'''
        const PAGE_SIZE = 50;
        const DEFAULTS = { q: '', sort: 'spread_desc' };
        const CONTROLS = { q: 'search', sort: 'sort' };
        let allGroups = null;
        let visibleRows = PAGE_SIZE;
        
        // OpenRouter's name when there is one, else the most common name that is not a raw id
        function groupName(listings) {
            const official = listings.find(m => m.host === 'openrouter' && m.name.includes(': '));
            if (official) return official.name;
            const isRaw = name => /[a-z]\.[a-z]|\d:\d/i.test(name);
            const counts = new Map();
            listings.forEach(m => counts.set(m.name, (counts.get(m.name) || 0) + 1));
            return [...counts].sort((a, b) => isRaw(a[0]) - isRaw(b[0]) || b[1] - a[1] || a[0].length - b[0].length || a[0].localeCompare(b[0]))[0][0];
        }
        
        // Models with a price at two or more hosts, leaving out odd prices and shut down listings
        function buildGroups(models, today) {
            const groups = new Map();
            for (const m of models) {
                if (!m.group || isShutDown(m, today)) continue;
                if (!groups.has(m.group)) groups.set(m.group, []);
                groups.get(m.group).push(m);
            }
            return [...groups].map(([key, listings]) => {
                const all = cheapestPerHost(listings, m => m.blended);
                const rows = all.filter(row => !row.odd);
                if (rows.length < 2) return null;
                const low = rows[0], high = rows[rows.length - 1];
                return { key, name: groupName(listings), hosts: rows.length, odd: all.length - rows.length, low, high,
                    spread: high.price / low.price, undated: Boolean(listings[0].flags & FLAG.undated),
                    search: searchForms([groupName(listings), ...listings.map(m => m.name + ' | ' + m.id + ' | ' + m.host)].join(' | ')) };
            }).filter(Boolean);
        }
        
        const SORT_KEYS = {
            name: g => g.name.toLowerCase(),
            hosts: g => g.hosts,
            low: g => g.low.price,
            high: g => g.high.price,
            spread: g => g.spread
        };
        
        function findGroups(groups, state) {
            const [key, direction] = state.sort.split('_');
            return groups.filter(g => matchesSearch(g, state.q))
                .sort((a, b) => compareValues(SORT_KEYS[key](a), SORT_KEYS[key](b), direction) || b.hosts - a.hosts || a.name.localeCompare(b.name));
        }
        
        function rowHtml(g) {
            const price = row => `<div class="font-mono text-sm text-gray-900">${formatPrice(row.price)}</div><div class="text-xs text-gray-600 [overflow-wrap:anywhere]">${esc(row.host)}</div>`;
            const spread = g.spread < 1.005 ? 'Same price' : g.spread.toFixed(g.spread < 10 ? 1 : 0) + 'x';
            return `
                <tr class="border-b border-gray-100 hover:bg-gray-50 transition-colors">
                    <td class="py-3 px-2 sm:px-4"><a href="calculator.html?model=${encodeURIComponent(g.low.model.id)}#hosts" class="font-medium text-brand-700 hover:underline break-words">${esc(g.name)}</a>
                        ${g.undated ? '<div class="text-xs text-gray-600">Hosts may serve different snapshots</div>' : ''}
                        ${g.odd ? `<div class="text-xs text-gray-600">${g.odd} far-off ${g.odd === 1 ? 'price' : 'prices'} left out</div>` : ''}</td>
                    <td class="py-3 px-2 sm:px-4 font-semibold text-gray-900">${spread}<div class="sm:hidden text-xs font-normal text-gray-600">${g.hosts} hosts</div></td>
                    <td class="py-3 px-2 sm:px-4">${price(g.low)}</td>
                    <td class="py-3 px-2 sm:px-4">${price(g.high)}</td>
                    <td class="hidden sm:table-cell py-3 px-2 sm:px-4 text-sm text-gray-600">${g.hosts}</td>
                </tr>`;
        }
        
        function render() {
            const state = readState();
            showState(state);
            if (!allGroups) return;
            const found = findGroups(allGroups, state);
            const shown = found.slice(0, visibleRows);
            el('count').textContent = shown.length.toLocaleString('en-US');
            el('count-total').textContent = found.length.toLocaleString('en-US');
            el('show-more').classList.toggle('hidden', shown.length === found.length);
            el('rows').innerHTML = shown.map(rowHtml).join('') ||
                '<tr><td colspan="5" class="py-12 text-center text-gray-600">No model sold by several hosts matches</td></tr>';
        }
        
        function update() {
            visibleRows = PAGE_SIZE;
            render();
        }
        
        async function loadData() {
            try {
                allGroups = buildGroups(decodeModels(await fetchJson('data/models.json')), today());
            } catch (error) {
                console.error(error);
                el('rows').innerHTML = `<tr><td colspan="5">${loadErrorHtml('the model list')}</td></tr>`;
                return;
            }
            render();
        }
        
        listenToFilters();
        el('show-more').addEventListener('click', () => { visibleRows += PAGE_SIZE; render(); });
        restoreState();
        loadData();
'''

MEDIA_JS = FILTER_JS + r'''
        const PAGE_SIZE = 100;
        const DEFAULTS = { q: '', type: '', measure: __DEFAULT_MEASURE__, provider: '', sort: 'price_asc' };
        const CONTROLS = { q: 'search', type: 'modelType', measure: 'measure', provider: 'provider', sort: 'sort' };
        const UNITS = __UNITS__;
        let allPrices = null;
        let visibleRows = PAGE_SIZE;
        
        // One row per price. A measure is a unit and a side, such as "second|output":
        // only prices of the same measure can be compared.
        function decodeMedia(data) {
            return data.models.flatMap(row => {
                const m = {};
                data.fields.forEach((field, i) => { m[field] = row[i]; });
                return m.prices.map(([unit, side, price, variant]) => ({ ...m, measure: unit + '|' + side, price, variant: variant || '' }));
            });
        }
        
        function measureLabel(measure) {
            const [unit, side] = measure.split('|');
            return 'per ' + (UNITS[unit] || unit.replace(/_/g, ' ')) + (side === 'input' ? ' of input' : '');
        }
        
        function findPrices(prices, state) {
            const [key, direction] = state.sort.split('_');
            const found = prices.filter(p =>
                (!state.q || matchesSearch(p, state.q)) &&
                (!state.type || p.type === state.type) &&
                (!state.measure || p.measure === state.measure) &&
                (!state.provider || p.provider === state.provider));
            // Without a single measure, a price order would be meaningless
            const value = key === 'price' ? (state.measure ? p => p.price : () => 0) : p => p[key].toLowerCase();
            return found.sort((a, b) => compareValues(value(a), value(b), direction) || a.name.localeCompare(b.name) ||
                a.id.localeCompare(b.id) || a.measure.localeCompare(b.measure) || a.price - b.price);
        }
        
        function formatUnitPrice(price) {
            return price < 0.01 ? formatCost(price) : formatPrice(price);
        }
        
        function rowHtml(p) {
            return `
                <tr class="border-b border-gray-100 hover:bg-gray-50 transition-colors">
                    <td class="py-3 px-2 sm:px-4">
                        <div class="font-medium text-gray-900">${esc(p.name)}</div>
                        <div class="text-xs text-gray-600 font-mono break-all">${esc(p.id)}</div>
                        ${shutdownBadge(p)}
                    </td>
                    <td class="py-3 px-2 sm:px-4"><div class="font-mono text-sm text-gray-900">${formatUnitPrice(p.price)}</div><div class="text-xs text-gray-600">${esc(measureLabel(p.measure))}</div></td>
                    <td class="py-3 px-2 sm:px-4 text-sm text-gray-600">${esc(p.variant || '-')}</td>
                    <td class="py-3 px-2 sm:px-4 text-sm text-gray-600">${esc(p.provider)}</td>
                    <td class="py-3 px-2 sm:px-4 text-sm text-gray-600">${esc(p.type.replace(/_/g, ' '))}</td>
                </tr>`;
        }
        
        function render() {
            let state = readState();
            // A price order needs one unit: fall back to names
            if (!state.measure && state.sort.startsWith('price')) {
                el('sort').value = 'name_asc';
                state = readState();
            }
            el('sort').querySelectorAll('option[value^=price]').forEach(o => { o.disabled = !state.measure; });
            document.querySelector('th[data-key=price] button').disabled = !state.measure;
            showState(state);
            if (!allPrices) return;
            const found = findPrices(allPrices, state);
            const shown = found.slice(0, visibleRows);
            el('count').textContent = shown.length.toLocaleString('en-US');
            el('count-total').textContent = found.length.toLocaleString('en-US');
            el('show-more').classList.toggle('hidden', shown.length === found.length);
            el('rows').innerHTML = shown.map(rowHtml).join('') ||
                `<tr><td colspan="5" class="py-12 text-center text-gray-600">${allPrices.length ? 'No prices match your filters' : 'No per-unit prices are available yet'}</td></tr>`;
        }
        
        function update() {
            visibleRows = PAGE_SIZE;
            render();
        }
        
        // Pick the most common unit of a type when the current one does not occur in it
        function commonMeasure(prices, type, measure) {
            const counts = {};
            prices.filter(p => !type || p.type === type).forEach(p => { counts[p.measure] = (counts[p.measure] || 0) + 1; });
            if (!measure || counts[measure]) return measure;
            return Object.keys(counts).sort((a, b) => counts[b] - counts[a])[0] || measure;
        }
        
        async function loadData() {
            try {
                allPrices = decodeMedia(await fetchJson('data/media.json'));
            } catch (error) {
                console.error(error);
                el('rows').innerHTML = `<tr><td colspan="5">${loadErrorHtml('the price list')}</td></tr>`;
                return;
            }
            render();
        }
        
        el('modelType').addEventListener('change', () => {
            if (allPrices) el('measure').value = commonMeasure(allPrices, el('modelType').value, el('measure').value);
        });
        listenToFilters();
        el('show-more').addEventListener('click', () => { visibleRows += PAGE_SIZE; render(); });
        restoreState();
        loadData();
'''

COMPARE_JS = FILTER_JS + r'''
        const PAGE_SIZE = 50;
        const MAX_PICKS = 4;
        const DEFAULTS = { q: '', type: 'chat', provider: '', category: '', sort: 'input_asc' };
        const CONTROLS = { q: 'search', type: 'modelType', provider: 'provider', category: 'category', sort: 'sort' };
        const SORT_KEYS = {
            name: m => m.name.toLowerCase(),
            provider: m => m.provider.toLowerCase(),
            input: m => m.input,
            output: m => m.output,
            blended: m => m.blended,
            context: m => m.context || null,
            category: m => m.category
        };
        let allModels = null;
        let sorted = {};  // all models in the order of the last sort
        let visibleRows = PAGE_SIZE;
        let picks = [];   // ids for the side by side view
        let comparing = false;
        
        function filterModels(models, state) {
            return models.filter(m =>
                (!state.type || m.type === state.type) &&
                (!state.provider || m.provider === state.provider) &&
                (!state.category || m.category === state.category) &&
                (!state.q || matchesSearch(m, state.q)));
        }
        
        function sortModels(models, sort) {
            const [key, direction] = sort.split('_');
            return models.map(m => [SORT_KEYS[key](m), m]).sort(([x, a], [y, b]) =>
                compareValues(x, y, direction) || compareValues(a.blended, b.blended, 'asc') || compareValues(a.name, b.name, 'asc')).map(pair => pair[1]);
        }
        
        function priceHtml(text) {
            if (text === 'Free') return '<span class="text-green-700 font-medium">Free</span>';
            if (text === 'Varies') return '<span class="text-gray-600" title="The price depends on how the request is routed">Varies</span>';
            return text;
        }
        
        function badge(text, colors) {
            return `<span class="text-xs ${colors} px-1.5 py-0.5 rounded sm:whitespace-nowrap">${esc(text)}</span>`;
        }
        
        function rowHtml(m) {
            const categoryColors = {
                flagship: 'bg-teal-100 text-teal-800',
                standard: 'bg-blue-100 text-blue-800',
                budget: 'bg-green-100 text-green-800',
                code: 'bg-amber-100 text-amber-800'
            };
            const features = `
                <div class="flex gap-1 flex-wrap">
                    ${m.type !== 'chat' ? badge(m.type.replace(/_/g, ' '), 'bg-pink-100 text-pink-800') : ''}
                    ${m.flags & FLAG.vision ? badge('Vision', 'bg-teal-100 text-teal-800') : ''}
                    ${m.flags & FLAG.functions ? badge('Functions', 'bg-blue-100 text-blue-800') : ''}
                    ${m.flags & FLAG.tiered ? badge('Long prompts cost more', 'bg-amber-100 text-amber-800') : ''}
                    ${batchBadge(m)}
                    ${shutdownBadge(m)}
                </div>`;
            const calculate = `calculator.html?model=${encodeURIComponent(m.id)}`;
            const picked = picks.includes(m.id);
            // Phones show features and the calculator link below the name
            return `
                <tr class="border-b border-gray-100 hover:bg-gray-50 transition-colors">
                    <td class="py-3 pl-2 sm:pl-4 align-top sm:align-middle"><input type="checkbox" data-pick="${esc(m.id)}" aria-label="Compare ${esc(m.name)}" ${picked ? 'checked' : ''} ${!picked && picks.length >= MAX_PICKS ? 'disabled' : ''} class="w-5 h-5 accent-brand-700 cursor-pointer disabled:cursor-not-allowed"></td>
                    <td class="py-3 px-2 sm:px-4 align-top sm:align-middle">
                        <div class="font-medium text-gray-900 text-sm sm:text-base break-words">${esc(m.name)}</div>
                        <div class="text-xs text-gray-600 font-mono break-all">${esc(m.id)}</div>
                        <div class="sm:hidden mt-1 space-y-1">${features}<a href="${calculate}" class="inline-block py-1 text-xs font-medium text-brand-700 underline">Calculate</a></div>
                    </td>
                    <td class="hidden sm:table-cell py-3 px-4 text-sm text-gray-600">${esc(m.provider)}</td>
                    <td class="py-3 px-1 sm:px-4 font-mono text-xs sm:text-sm break-words align-top sm:align-middle">${priceHtml(formatPrice(m.input))}</td>
                    <td class="py-3 px-1 sm:px-4 font-mono text-xs sm:text-sm break-words align-top sm:align-middle">${priceHtml(formatOutput(m))}</td>
                    <td class="py-3 px-1 sm:px-4 text-xs sm:text-sm text-gray-600 align-top sm:align-middle">${formatContext(m.context)}</td>
                    <td class="hidden sm:table-cell py-3 px-4"><span class="text-xs px-2 py-1 rounded-full ${categoryColors[m.category] || 'bg-gray-100 text-gray-700'}">${esc(m.category)}</span></td>
                    <td class="hidden sm:table-cell py-3 px-4">${features}</td>
                    <td class="hidden sm:table-cell py-3 px-4">
                        <div class="flex gap-2">
                            <a href="${calculate}" class="text-xs bg-brand-700 text-white px-3 py-1.5 rounded-lg hover:bg-brand-800 transition-colors whitespace-nowrap">🧮 Calculate</a>
                            ${m.flags & FLAG.openrouter ? `<a href="https://openrouter.ai/models?q=${encodeURIComponent(m.name)}" target="_blank" rel="noopener" class="text-xs bg-gray-100 text-gray-700 px-3 py-1.5 rounded-lg hover:bg-gray-200 transition-colors whitespace-nowrap">Try →</a>` : ''}
                        </div>
                    </td>
                </tr>`;
        }
        
        // Side by side table: one column per model
        function comparisonHtml(models) {
            const yes = flag => m => m.flags & flag ? 'Yes' : 'No';
            const price = key => ({ value: m => m[key], text: m => key === 'output' ? formatOutput(m) : formatPrice(m[key]) });
            const rows = [
                ['Provider', m => m.provider],
                ['Type', m => m.type.replace(/_/g, ' ')],
                ['Input / M', price('input')],
                ['Output / M', price('output')],
                ['Blended / M', price('blended')],
                ['Cached input / M', m => m.cache_read === null ? 'Unknown' : formatPrice(m.cache_read)],
                ['Long prompts', m => (m.tiers || []).map(t => `Above ${formatContext(t[0])}: ${formatPrice(t[1])} / ${formatPrice(t[2])}`).join('; ') || (m.flags & FLAG.tiered ? 'Cost more' : 'Same price')],
                ['Context', m => formatContext(m.context)],
                ['Category', m => m.category],
                ['Vision', yes(FLAG.vision)],
                ['Function calling', yes(FLAG.functions)],
                ['Streaming', yes(FLAG.streaming)],
                ['Real-time', m => m.flags & FLAG.batch ? 'No, batch only' : 'Yes'],
                ['Shutdown', m => m.shutdown ? shutdownText(m, today()) : 'None announced']
            ];
            const label = text => `<th scope="row" class="sticky left-0 bg-white py-2 pr-2 text-left font-medium text-gray-600 align-top">${text}</th>`;
            return `<table class="w-full text-sm">
                <thead><tr><td class="sticky left-0 bg-white"></td>${models.map(m => `<th scope="col" class="min-w-[7rem] [overflow-wrap:anywhere] py-2 px-2 text-left align-top"><span class="block font-semibold text-gray-900 break-words">${esc(m.name)}</span><span class="block text-xs font-normal font-mono text-gray-600 break-all">${esc(m.id)}</span></th>`).join('')}</tr></thead>
                <tbody>${rows.map(([name, cell]) => {
                    const text = cell.text || cell;
                    const known = cell.value ? models.map(cell.value).filter(v => v !== null) : [];
                    const lowest = new Set(known).size > 1 ? Math.min(...known) : null;
                    return `<tr class="border-t border-gray-100">${label(name)}${models.map(m => {
                        const best = lowest !== null && cell.value(m) === lowest;
                        return `<td class="py-2 px-2 align-top break-words ${best ? 'font-semibold text-green-700' : 'text-gray-900'}">${esc(text(m))}${best ? ' <span class="text-xs font-medium whitespace-nowrap">lowest</span>' : ''}</td>`;
                    }).join('')}</tr>`;
                }).join('')}
                <tr class="border-t border-gray-100">${label('')}${models.map(m => `<td class="py-3 px-2 align-top">
                    <a href="calculator.html?model=${encodeURIComponent(m.id)}" class="block font-medium text-brand-700 underline mb-2">Calculate</a>
                    <button type="button" data-unpick="${esc(m.id)}" aria-label="Remove ${esc(m.name)}" class="text-gray-600 underline">Remove</button></td>`).join('')}</tr></tbody></table>`;
        }
        
        function renderPicks() {
            const byId = new Map(allModels.map(m => [m.id, m]));
            el('pick-bar').classList.toggle('hidden', !picks.length);
            el('pick-count').textContent = picks.length === MAX_PICKS ? `${MAX_PICKS} models selected, the most that fit` : `${picks.length} ${picks.length === 1 ? 'model' : 'models'} selected`;
            el('compare-picks').disabled = picks.length < 2;
            comparing = comparing && picks.length > 0;
            el('comparison').classList.toggle('hidden', !comparing);
            el('comparison-table').innerHTML = comparing ? comparisonHtml(picks.map(id => byId.get(id))) : '';
            document.querySelectorAll('[data-pick]').forEach(box => {
                box.checked = picks.includes(box.dataset.pick);
                box.disabled = !box.checked && picks.length >= MAX_PICKS;
            });
            showState(readState());
        }
        
        function setPicks(ids) {
            picks = ids;
            renderPicks();
        }
        
        function render() {
            const state = readState();
            showState(state);
            if (!allModels) return;
            if (sorted.sort !== state.sort) sorted = { sort: state.sort, models: sortModels(allModels, state.sort) };
            const found = filterModels(sorted.models, state);
            const shown = found.slice(0, visibleRows);
            el('count').textContent = shown.length.toLocaleString('en-US');
            el('count-total').textContent = found.length.toLocaleString('en-US');
            el('show-more').classList.toggle('hidden', shown.length === found.length);
            el('models-body').innerHTML = shown.map(rowHtml).join('') ||
                '<tr><td colspan="9" class="py-12 text-center text-gray-600">No models match your filters</td></tr>';
        }
        
        function update() {
            visibleRows = PAGE_SIZE;
            render();
        }
        
        async function loadData() {
            try {
                allModels = decodeModels(await fetchJson('data/models.json'));
            } catch (error) {
                console.error(error);
                el('models-body').innerHTML = `<tr><td colspan="9">${loadErrorHtml('the model list')}</td></tr>`;
                el('comparison').classList.add('hidden');
                return;
            }
            const known = new Set(allModels.map(m => m.id));
            picks = picks.filter(id => known.has(id));
            render();
            renderPicks();
        }
        
        extraParams = () => picks.map(id => ['pick', id]);
        listenToFilters();
        el('show-more').addEventListener('click', () => { visibleRows += PAGE_SIZE; render(); });
        el('models-body').addEventListener('change', e => {
            const id = e.target.dataset.pick;
            if (id) setPicks(e.target.checked ? [...picks, id] : picks.filter(p => p !== id));
        });
        el('compare-picks').addEventListener('click', () => {
            comparing = true;
            renderPicks();
            el('comparison').scrollIntoView();
            el('comparison').focus({ preventScroll: true });
        });
        el('clear-picks').addEventListener('click', () => { setPicks([]); el('search').focus(); });
        el('comparison-table').addEventListener('click', e => {
            const id = e.target.dataset.unpick;
            if (!id) return;
            setPicks(picks.filter(p => p !== id));
            (picks.length ? el('comparison') : el('search')).focus();
        });
        restoreState();
        picks = [...new Set(new URLSearchParams(location.search).getAll('pick'))].slice(0, MAX_PICKS);
        comparing = picks.length > 1;
        el('comparison').classList.toggle('hidden', !comparing);  // keeps its place while the data loads
        loadData();
'''

CALCULATOR_JS = HOSTS_JS + FILTER_JS + r'''
        const DEFAULTS = { in: '2000', out: '500', req: '100', cached: '0', context: 'half', batch: '0' };
        const CONTROLS = { in: 'input-tokens', out: 'output-tokens', req: 'requests', cached: 'cached-percent', context: 'alt-context', batch: 'alt-batch' };
        const ENOUGH_CONTEXT = 200000;  // a model with a huge context window does not need its half elsewhere
        let models = [];
        let byId = new Map();
        let selected = null;
        let modelInUrl = false;   // false while the page shows its own default model
        let priceHistory = null;  // promise for history.json
        
        // Long-prompt prices that apply to a prompt of this length, if any
        function tierFor(m, inputTokens) {
            return (m.tiers || []).filter(t => inputTokens > t[0]).pop();
        }
        
        // For chat, a price on one side only means a router or a gap in the feed
        function hasFullPrice(m) {
            return m.type !== 'chat' || (m.input > 0) === (m.output > 0);
        }
        
        // Cost of one request in dollars, or null when a price varies
        function requestCost(m, usage) {
            if (m.input === null || m.output === null) return null;
            const tier = tierFor(m, usage.input);
            if (tier) m = { input: tier[1], output: tier[2], cache_read: tier[3] };
            const cachedPrice = m.cache_read === null ? m.input : m.cache_read;
            const cached = usage.input * usage.cachedShare;
            const input = ((usage.input - cached) * m.input + cached * cachedPrice) / 1000000;
            const output = usage.output * m.output / 1000000;
            return { input, output, total: input + output };
        }
        
        // What an alternative must offer, from the selected model and the controls
        function alternativeNeeds(selected, usage, state) {
            const tokens = usage.input + usage.output;
            const share = { half: 0.5, same: 1 }[state.context] || 0;
            const half = Math.min(ENOUGH_CONTEXT, selected.context * 0.5);
            return {
                context: Math.max(tokens, share === 1 ? selected.context : share ? half : 0),
                flags: selected.flags & (FLAG.vision | FLAG.functions),
                batch: state.batch === '1' || Boolean(selected.flags & FLAG.batch)
            };
        }
        
        function needsText(selected, usage, need) {
            const list = [selected.type === 'chat' ? 'chat model' : 'type ' + selected.type.replace(/_/g, ' ')];
            if (need.flags & FLAG.vision) list.push('vision');
            if (need.flags & FLAG.functions) list.push('function calling');
            list.push(need.context > usage.input + usage.output ? 'at least ' + formatContext(need.context) + ' context' : 'room for ' + need.context.toLocaleString('en-US') + ' tokens');
            if (!need.batch) list.push('answers in real time');
            return 'Required: ' + list.join(', ') + '.';
        }
        
        // Models of the same type that meet the needs and cost less in total for this usage, cheapest first
        function findAlternatives(models, selected, usage, need, limit) {
            const cost = requestCost(selected, usage);
            if (!cost) return [];
            const names = new Set();  // hosts spell the same model "Llama3.2 3b" and "Llama 3.2 3B"
            const isNew = name => !names.has(name) && names.add(name);
            return models
                .filter(m => m.id !== selected.id && m.type === selected.type && m.name !== selected.name && hasFullPrice(m) &&
                    !isShutDown(m, today()) &&
                    (m.context >= need.context || (!m.context && !selected.context)) &&
                    (m.flags & need.flags) === need.flags &&
                    (need.batch || !(m.flags & FLAG.batch)))
                .map(m => ({ model: m, cost: requestCost(m, usage) }))
                .filter(a => a.cost && a.cost.total > 0 && a.cost.total < cost.total)
                .sort((a, b) => a.cost.total - b.cost.total)
                .filter(a => isNew(a.model.name.toLowerCase().replace(/\s/g, '')))
                .slice(0, limit);
        }
        
        // What every host of the same model charges for this usage, cheapest first.
        // The selected listing represents its host.
        function compareHosts(models, selected, usage) {
            if (!selected.group) return [];
            const listings = models.filter(m => m.group === selected.group &&
                (m === selected || (m.host !== selected.host && !isShutDown(m, today()))));
            return cheapestPerHost(listings, m => requestCost(m, usage)?.total ?? null);
        }
        
        function searchModels(models, query) {
            const start = searchForms(query).spaced;
            const starts = m => m.search.spaced.startsWith(start) || searchForms(m.id).spaced.startsWith(start);
            return models
                .filter(m => matchesSearch(m, query))
                .map(m => [starts(m), m])
                .sort(([x, a], [y, b]) => y - x || compareValues(a.blended, b.blended, 'asc'))
                .slice(0, 20).map(pair => pair[1]);
        }
        
        function readUsage() {
            const number = id => Math.min(1e12, Math.max(0, parseFloat(el(id).value) || 0));
            return {
                input: number('input-tokens'),
                output: number('output-tokens'),
                requests: number('requests'),
                cachedShare: Math.min(100, number('cached-percent')) / 100
            };
        }
        
        // ---- Model search: a combobox, so focus stays in the input
        
        let activeOption = -1;
        
        function closeResults() {
            activeOption = -1;
            el('search-results').classList.add('hidden');
            el('model-search').setAttribute('aria-expanded', 'false');
            el('model-search').removeAttribute('aria-activedescendant');
        }
        
        function showResults(query) {
            const box = el('search-results');
            closeResults();
            if (query.trim().length < 2) return;
            box.innerHTML = searchModels(models, query.trim()).map((m, i) => `
                <div role="option" id="option-${i}" aria-selected="false" data-model-id="${esc(m.id)}" class="px-4 py-3 cursor-pointer hover:bg-gray-50 aria-selected:bg-brand-100 border-b border-gray-100 last:border-0 flex justify-between items-start gap-3">
                    <span class="min-w-0">
                        <span class="block font-medium text-gray-900 break-words">${esc(m.name)}</span>
                        <span class="block text-xs text-gray-600 font-mono break-all">${esc(m.id)}</span>
                        <span class="block text-xs text-gray-600">${esc(m.provider)} • ${esc(m.category)}</span>
                        ${batchBadge(m)} ${shutdownBadge(m)}
                    </span>
                    <span class="text-sm text-brand-700 font-medium whitespace-nowrap">${formatPrice(m.input)} / ${formatOutput(m)}</span>
                </div>`).join('') || '<div role="option" aria-disabled="true" aria-selected="false" class="p-4 text-gray-600 text-sm">No models found</div>';
            box.classList.remove('hidden');
            box.scrollTop = 0;
            el('model-search').setAttribute('aria-expanded', 'true');
        }
        
        function moveOption(step) {
            const options = [...el('search-results').querySelectorAll('[data-model-id]')];
            if (!options.length) return;
            activeOption = activeOption < 0 ? (step > 0 ? 0 : options.length - 1) : (activeOption + step + options.length) % options.length;
            options.forEach((option, i) => option.setAttribute('aria-selected', i === activeOption));
            options[activeOption].scrollIntoView({ block: 'nearest' });
            el('model-search').setAttribute('aria-activedescendant', options[activeOption].id);
        }
        
        function showSelected(m) {
            selected = m;
            showAllHosts = false;
            el('model-search').value = '';
            closeResults();
            el('selected-name').textContent = m.name;
            el('selected-id').textContent = m.id;
            el('selected-provider').textContent = m.provider + ' • ' + m.category + (m.context ? ' • ' + formatContext(m.context) + ' context' : '');
            el('selected-prices').textContent = formatPrice(m.input) + ' input / ' + formatOutput(m) + ' output per M tokens';
            el('selected-model').classList.remove('hidden');
            const cacheKnown = m.cache_read !== null && m.input !== null;
            el('cached-percent').disabled = !cacheKnown;
            el('cached-hint').textContent = cacheKnown ? 'Cached input costs ' + formatPrice(m.cache_read) + ' per M tokens' : 'No cached-input price is known for this model';
            calculate();
            return showHistory();
        }
        
        // The user picked a model: also take them to it
        function selectModel(id) {
            const m = byId.get(id);
            if (!m) return;
            modelInUrl = true;
            el('missing-model').classList.add('hidden');
            showSelected(m);
            el('selected-model').focus({ preventScroll: true });
            el('selected-model').scrollIntoView({ block: 'nearest' });
        }
        
        function clearSelection() {
            selected = null;
            modelInUrl = false;
            el('selected-model').classList.add('hidden');
            el('history-card').classList.add('hidden');
            calculate();
            el('model-search').focus();
        }
        
        function update() {
            modelInUrl = Boolean(selected);  // shared numbers belong to a model
            calculate();
        }
        
        function hostRowHtml(row, own, usage) {
            const m = row.model, isSelected = m === selected, monthly = usage.requests * 30;
            const difference = (row.price - own.total) * monthly;
            const percent = Math.round(Math.abs(row.price / own.total - 1) * 100);
            const notes = [
                m.region && 'Region ' + m.region,
                row.odd && 'Far from the other hosts: check this price',
                m.context && usage.input + usage.output > m.context && 'Context window too small'
            ].filter(Boolean);
            const change = isSelected ? 'Selected' : Math.abs(row.price / own.total - 1) < 0.0005 ? 'Same' :
                `<span class="${difference < 0 ? 'text-green-700' : 'text-red-700'}">${difference < 0 ? '-' : '+'}${formatCost(Math.abs(difference))} <span class="whitespace-nowrap">(${difference < 0 ? '-' : '+'}${percent.toLocaleString('en-US')}%)</span></span>`;
            return `<tr class="border-t border-gray-100 ${isSelected ? 'bg-brand-50' : ''}">
                <td class="py-2 px-1 sm:px-3">${isSelected ? `<span class="font-semibold text-gray-900">${esc(row.host)}</span>` : `<button type="button" data-model-id="${esc(m.id)}" class="font-medium text-brand-700 hover:underline text-left">${esc(row.host)}</button>`}
                    ${notes.map(note => `<div class="text-xs text-gray-600">${esc(note)}</div>`).join('')}</td>
                <td class="py-2 px-1 sm:px-3 font-semibold text-gray-900">${formatCost(row.price * monthly)}</td>
                <td class="py-2 px-1 sm:px-3">${change}</td>
                <td class="hidden sm:table-cell py-2 px-3 text-gray-600">${formatPrice(m.input)} / ${formatPrice(m.output)}</td>
                <td class="py-2 px-1 sm:px-3 text-gray-600">${formatContext(m.context)}</td></tr>`;
        }
        
        const HOST_LIMIT = 8;
        let showAllHosts = false;
        
        function renderHosts(usage, own) {
            const rows = selected && own && own.total > 0 ? compareHosts(models, selected, usage) : [];
            el('hosts').classList.toggle('hidden', rows.length < 2);
            if (rows.length < 2) return;
            const shown = rows.filter((row, i) => showAllHosts || i < HOST_LIMIT || row.model === selected);
            el('host-rows').innerHTML = shown.map(row => hostRowHtml(row, own, usage)).join('');
            el('host-undated').classList.toggle('hidden', !(selected.flags & FLAG.undated));
            el('all-hosts').classList.toggle('hidden', shown.length === rows.length);
            el('all-hosts').textContent = `Show all ${rows.length} hosts`;
        }
        
        function message(text) {
            return `<p class="text-gray-600 md:col-span-3 text-center py-4">${esc(text)}</p>`;
        }
        
        function calculate() {
            const state = readState();
            showState(state);
            const usage = readUsage();
            if (selected && selected.cache_read === null) usage.cachedShare = 0;
            const cost = selected ? requestCost(selected, usage) : null;
            const show = (id, value) => { el(id).textContent = cost ? formatCost(value(cost)) : '-'; };
            show('per-request', c => c.total);
            show('daily-cost', c => c.total * usage.requests);
            show('monthly-cost', c => c.total * usage.requests * 30);
            show('input-cost', c => c.input * usage.requests * 30);
            show('output-cost', c => c.output * usage.requests * 30);
            
            const notes = [];
            const tokens = usage.input + usage.output;
            if (selected && !cost) notes.push('The cost cannot be estimated: the price of this model varies with how each request is routed.');
            if (selected && selected.context && tokens > selected.context) notes.push(`${tokens.toLocaleString('en-US')} tokens do not fit this model's ${selected.context.toLocaleString('en-US')} token context window.`);
            const tier = selected && tierFor(selected, usage.input);
            const nextTier = selected && !tier && (selected.tiers || [])[0];
            if (tier) notes.push(`Long-prompt price applied: ${formatPrice(tier[1])} input / ${formatPrice(tier[2])} output per M tokens above ${tier[0].toLocaleString('en-US')} prompt tokens.`);
            if (nextTier) notes.push(`Prompts above ${nextTier[0].toLocaleString('en-US')} tokens cost more.`);
            if (selected && selected.flags & FLAG.batch) notes.push('Batch price: results come within hours, not in the response.');
            if (selected && selected.shutdown) notes.push(shutdownText(selected, today()) + '.');
            if (selected && selected.flags & FLAG.timeVarying) notes.push('Peak price: cheaper at off-peak hours.');
            el('cost-note').textContent = notes.join(' ');
            el('cost-note').classList.toggle('hidden', !notes.length);
            
            renderHosts(usage, cost);
            
            const box = el('alternatives');
            const need = selected && alternativeNeeds(selected, usage, state);
            el('alt-needs').textContent = selected ? needsText(selected, usage, need) : '';
            if (!selected) { box.innerHTML = message('Select a model to see alternatives'); return; }
            if (!cost) { box.innerHTML = message('Alternatives need a fixed price to compare with'); return; }
            if (!tokens) { box.innerHTML = message('Enter a number of tokens to see alternatives'); return; }
            if (cost.total === 0) { box.innerHTML = message('This usage is free with the selected model'); return; }
            const alternatives = findAlternatives(models, selected, usage, need, 6);
            const monthly = usage.requests * 30;
            box.innerHTML = alternatives.map(({ model: m, cost: c }) => `
                <button type="button" data-model-id="${esc(m.id)}" class="text-left border border-gray-200 rounded-xl p-4 hover:border-brand-500 transition-colors min-w-0">
                    <span class="block font-medium text-gray-900 mb-1 break-words">${esc(m.name)}</span>
                    <span class="block text-xs font-mono text-gray-600 mb-1 break-all">${esc(m.id)}</span>
                    ${batchBadge(m)}
                    <span class="block text-sm text-gray-600 mb-2">${esc(m.provider)} • ${m.context ? formatContext(m.context) + ' context' : 'context unknown'}</span>
                    <span class="flex flex-wrap items-baseline gap-2">
                        <span class="text-lg font-semibold text-green-700">${formatCost(c.total * monthly)}/mo</span>
                        <span class="text-xs text-green-700">Save ${Math.min(99.9, Math.floor((1 - c.total / cost.total) * 1000) / 10)}%</span>
                    </span>
                </button>`).join('') || message(state.context === 'any' ? 'Nothing cheaper meets these requirements' : 'Nothing cheaper meets these requirements. Try a smaller context window.');
        }
        
        // ---- Price history chart
        
        const DAY = 86400000;
        const SERIES = [{ key: 'input', label: 'Input', color: '#257de0' }, { key: 'output', label: 'Output', color: '#f47230' }];
        
        // Price in effect on a date, given points sorted by date
        function valueAt(points, date) {
            let value = points[0][1];
            for (const point of points) if (point[0] <= date) value = point[1];
            return value;
        }
        
        function niceStep(max) {
            const raw = max / 4;
            const power = Math.pow(10, Math.floor(Math.log10(raw)));
            return [1, 2, 2.5, 5, 10].find(n => n * power >= raw * 0.999) * power;
        }
        
        // Points of both series; a series without changes is a flat line
        function historySeries(m, entry, firstDate) {
            const start = entry.added || firstDate;
            return SERIES.map(s => ({ ...s, points: entry[s.key] || [[start, m[s.key]]] }));
        }
        
        function chartSvg(m, series, lastDate, width) {
            const height = 220, left = 56, right = 64, top = 12, bottom = 28;
            const dates = series.flatMap(s => s.points.map(p => p[0]));
            const start = Date.parse(dates.reduce((a, b) => a < b ? a : b));
            const end = Math.max(Date.parse(lastDate), start + DAY);
            const max = Math.max(...series.flatMap(s => s.points.map(p => p[1] ?? 0))) || 1;
            const step = niceStep(max);
            const yMax = Math.ceil(max / step - 1e-9) * step;
            const x = date => left + (Date.parse(date) - start) / (end - start) * (width - left - right);
            const y = value => top + (1 - value / yMax) * (height - top - bottom);
            
            let svg = '';
            for (let tick = 0; tick <= yMax + step / 2; tick += step) {
                svg += `<line x1="${left}" x2="${width - right}" y1="${y(tick)}" y2="${y(tick)}" stroke="#e5e7eb"/>` +
                    `<text x="${left - 8}" y="${y(tick) + 4}" text-anchor="end">${tick === 0 ? '$0' : formatPrice(tick)}</text>`;
            }
            svg += `<text x="${left}" y="${height - 8}">${formatDate(start)}</text>` +
                `<text x="${width - right}" y="${height - 8}" text-anchor="end">${formatDate(end)}</text>`;
            
            const ends = [];
            for (const s of series) {
                let path = '', drawing = false;
                s.points.forEach(([date, value], i) => {
                    const until = i + 1 < s.points.length ? x(s.points[i + 1][0]) : width - right;
                    if (value === null) { drawing = false; return; }  // a gap while the price varies
                    path += (drawing ? 'V' : `M${x(date).toFixed(1)} `) + y(value).toFixed(1) + 'H' + until.toFixed(1);
                    drawing = true;
                });
                svg += `<path d="${path}" fill="none" stroke="${s.color}" stroke-width="2" stroke-linejoin="round"/>`;
                const last = s.points[s.points.length - 1][1];
                if (last !== null) ends.push({ y: y(last), text: formatPrice(last), color: s.color });
            }
            ends.forEach(e => { svg += `<circle cx="${width - right}" cy="${e.y}" r="4" fill="${e.color}" stroke="#fff" stroke-width="2"/>`; });
            // Labels that would collide are left to the legend
            if (ends.length < 2 || Math.abs(ends[0].y - ends[1].y) >= 14) {
                ends.forEach(e => { svg += `<text x="${width - right + 9}" y="${e.y + 4}" style="fill:#111827;font-weight:600">${e.text}</text>`; });
            }
            const summary = series.map(s => `${s.label} from ${formatPrice(s.points[0][1])} to ${formatPrice(s.points[s.points.length - 1][1])}`).join('. ');
            const label = `Price per million tokens of ${m.name}, ${formatDate(start)} to ${formatDate(end)}. ${summary}.`;
            return {
                start, end, left, right: width - right,
                html: `<svg role="img" tabindex="0" aria-label="${esc(label)}" width="${width}" height="${height}" viewBox="0 0 ${width} ${height}" class="block" style="font-size:11px;fill:#6b7280;touch-action:pan-y">${svg}<line id="crosshair" y1="${top}" y2="${height - bottom}" stroke="#6b7280" visibility="hidden"/></svg>`
            };
        }
        
        let drawChart = null;
        
        function renderHistory(m, data) {
            const entry = data.models[m.id] || {};
            const box = el('history');
            el('history-card').classList.remove('hidden');
            drawChart = null;
            if (!entry.input && !entry.output) {
                box.innerHTML = `<p class="text-gray-600">No price changes since ${formatDate(entry.added || data.first_date)}${entry.added ? ', when this model was added' : ''}.</p>`;
                return;
            }
            const series = historySeries(m, entry, data.first_date);
            const changeDates = [...new Set(series.flatMap(s => s.points.map(p => p[0])))].sort();
            const lastDate = (data.generated_at || changeDates[changeDates.length - 1]).slice(0, 10);
            const key = s => `<span class="inline-block w-4 h-0.5 rounded" style="background:${s.color}"></span>`;
            box.innerHTML = `
                <div class="flex flex-wrap gap-x-6 gap-y-1 text-sm text-gray-600 mb-2">
                    ${series.map(s => `<span class="inline-flex items-center gap-2">${key(s)}${s.label}, now ${formatPrice(m[s.key])}</span>`).join('')}
                    <span class="text-gray-600">$ per million tokens</span>
                </div>
                <div id="chart" class="relative"></div>
                ${entry.partial ? '<p class="text-xs text-gray-600 mt-2">Some changes of this model were not recorded, so dates and steps are approximate.</p>' : ''}
                <details class="mt-3 text-sm">
                    <summary class="cursor-pointer text-brand-700 font-medium">Show as table</summary>
                    <div class="max-h-64 overflow-y-auto mt-2"><table class="w-full text-left">
                        <thead><tr class="text-gray-600"><th class="py-1 font-medium">From</th><th class="py-1 font-medium">Input / M</th><th class="py-1 font-medium">Output / M</th></tr></thead>
                        <tbody>${[...changeDates].reverse().map(d => `<tr class="border-t border-gray-100"><td class="py-1">${formatDate(d)}</td>${series.map(s => `<td class="py-1">${formatPrice(valueAt(s.points, d))}</td>`).join('')}</tr>`).join('')}</tbody>
                    </table></div>
                </details>`;
            
            drawChart = () => {
                const holder = el('chart');
                const chart = chartSvg(m, series, lastDate, Math.max(260, holder.clientWidth));
                holder.innerHTML = chart.html + '<div id="chart-tip" class="hidden absolute top-2 bg-white border border-gray-200 rounded-lg shadow-lg px-3 py-2 text-xs text-gray-600 pointer-events-none whitespace-nowrap"></div>';
                const svg = holder.querySelector('svg'), line = el('crosshair'), tip = el('chart-tip');
                let current = lastDate;
                
                const showAt = date => {
                    current = date;
                    const x = chart.left + (Date.parse(date) - chart.start) / (chart.end - chart.start) * (chart.right - chart.left);
                    line.setAttribute('x1', x);
                    line.setAttribute('x2', x);
                    line.setAttribute('visibility', 'visible');
                    tip.innerHTML = `<div class="mb-1">${formatDate(date)}</div>` + series.map(s => `<div class="flex items-center gap-2">${key(s)}<strong class="text-gray-900">${formatPrice(valueAt(s.points, date))}</strong> ${s.label}</div>`).join('');
                    tip.classList.remove('hidden');
                    tip.style.left = Math.max(0, x + 12 + tip.offsetWidth > holder.clientWidth ? x - 12 - tip.offsetWidth : x + 12) + 'px';
                };
                const hide = () => { line.setAttribute('visibility', 'hidden'); tip.classList.add('hidden'); };
                
                svg.addEventListener('pointermove', e => {
                    const share = (e.clientX - svg.getBoundingClientRect().left - chart.left) / (chart.right - chart.left);
                    const time = chart.start + Math.min(1, Math.max(0, share)) * (chart.end - chart.start);
                    showAt(new Date(Math.round(time / DAY) * DAY).toISOString().slice(0, 10));
                });
                svg.addEventListener('pointerleave', hide);
                svg.addEventListener('blur', hide);
                svg.addEventListener('focus', () => showAt(current));
                svg.addEventListener('keydown', e => {
                    const next = e.key === 'ArrowRight' ? changeDates.find(d => d > current)
                        : e.key === 'ArrowLeft' ? changeDates.filter(d => d < current).pop() : null;
                    if (next) { e.preventDefault(); showAt(next); }
                });
            };
            drawChart();
        }
        
        async function showHistory() {
            const m = selected;
            try {
                priceHistory = priceHistory || fetchJson('data/history.json');
                const data = await priceHistory;
                if (selected === m) renderHistory(m, data);
            } catch (error) {
                console.error(error);
                priceHistory = null;
                el('history-card').classList.remove('hidden');
                el('history').innerHTML = loadErrorHtml('the price history');
            }
        }
        
        async function loadData() {
            try {
                models = decodeModels(await fetchJson('data/models.json'));
            } catch (error) {
                console.error(error);
                el('alternatives').innerHTML = `<div class="md:col-span-3">${loadErrorHtml('the model list')}</div>`;
                el('model-search').disabled = true;
                el('model-search').placeholder = 'Could not load the model list';
                el('selected-model').classList.add('hidden');
                el('history-card').classList.add('hidden');
                return;
            }
            byId = new Map(models.map(m => [m.id, m]));
            const requested = new URLSearchParams(location.search).get('model');
            modelInUrl = byId.has(requested);
            if (requested && !modelInUrl) {
                el('missing-model').textContent = `${requested} is not in the price list any more. Showing another model.`;
                el('missing-model').classList.remove('hidden');
            }
            const first = byId.get(modelInUrl ? requested : DEFAULT_MODEL);
            if (first) await showSelected(first);
            if (location.hash === '#hosts') el('hosts').scrollIntoView();
        }
        
        const search = el('model-search');
        search.addEventListener('input', debounce(() => showResults(search.value), 150));
        search.addEventListener('focus', () => showResults(search.value));
        search.addEventListener('keydown', e => {
            const open = search.getAttribute('aria-expanded') === 'true';
            if (e.key === 'Escape') closeResults();
            if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
                e.preventDefault();
                if (!open) showResults(search.value);
                moveOption(e.key === 'ArrowDown' ? 1 : -1);
            }
            if (e.key === 'Enter') {
                if (activeOption < 0) showResults(search.value);  // the list may lag behind the typing
                const options = el('search-results').querySelectorAll('[data-model-id]');
                if (search.value.trim().length > 1) options[Math.max(0, activeOption)]?.click();
            }
        });
        el('model-picker').addEventListener('focusout', e => {
            if (!el('model-picker').contains(e.relatedTarget)) closeResults();
        });
        // Keep the focus in the input while the list is clicked or scrolled
        el('search-results').addEventListener('mousedown', e => e.preventDefault());
        document.addEventListener('click', e => {
            const choice = e.target.closest('[data-model-id]');
            if (choice) selectModel(choice.dataset.modelId);
        });
        el('clear-model').addEventListener('click', clearSelection);
        el('all-hosts').addEventListener('click', () => { showAllHosts = true; calculate(); });
        extraParams = () => selected && modelInUrl ? [['model', selected.id]] : [];
        listenToFilters();
        window.addEventListener('resize', debounce(() => drawChart && drawChart(), 150));
        
        restoreState();
        loadData();
'''

FIND_JS = FILTER_JS + r'''
        const NO_LIMIT = 50;  // right end of the price slider
        const PAGE_SIZE = 20;
        const DEFAULTS = { price: '10', free: '0', context: '128000', vision: '0', functions: '0', streaming: '1', batch: '0', category: '' };
        const CONTROLS = { price: 'max-price', free: 'free', context: 'min-context', vision: 'vision', functions: 'functions', streaming: 'streaming', batch: 'batch', category: 'category' };
        let allModels = null;
        let visibleCards = PAGE_SIZE;
        
        // Chat models that fit, by blended price. Models with a variable price never qualify.
        function findModels(models, need) {
            return models
                .filter(m => m.type === 'chat' && m.blended !== null && (m.input > 0) === (m.output > 0) &&
                    !isShutDown(m, today()) &&
                    (need.free || m.blended > 0) &&
                    (need.batch || !(m.flags & FLAG.batch)) &&
                    (need.maxPrice >= NO_LIMIT || m.blended <= need.maxPrice) &&
                    m.context >= need.minContext &&
                    (m.flags & need.flags) === need.flags &&
                    (!need.category || m.category === need.category))
                .sort((a, b) => a.blended - b.blended || b.context - a.context || a.name.localeCompare(b.name));
        }
        
        function readNeed(state) {
            return {
                maxPrice: Number(state.price),
                minContext: Number(state.context),
                free: state.free === '1',
                batch: state.batch === '1',
                flags: (state.vision === '1' ? FLAG.vision : 0) | (state.functions === '1' ? FLAG.functions : 0) | (state.streaming === '1' ? FLAG.streaming : 0),
                category: state.category
            };
        }
        
        function cardHtml(m, i) {
            const stat = (label, value) => `<div><div class="text-xs text-gray-600 mb-1">${label}</div><div class="font-semibold text-gray-900">${value}</div></div>`;
            const tag = (text, colors) => `<span class="text-xs ${colors} px-2 py-1 rounded-full">${esc(text)}</span>`;
            const perMillion = p => formatPrice(p) + (p ? '/M' : '');
            return `
                <div class="bg-white rounded-xl shadow-lg p-6 hover:shadow-xl transition-shadow">
                    <div class="flex items-start justify-between gap-3 mb-4">
                        <div class="min-w-0">
                            <h3 class="text-lg font-semibold text-gray-900 break-words">${esc(m.name)}</h3>
                            <p class="text-sm text-gray-600 break-words">${esc(m.provider)} • ${esc(m.id)}</p>
                        </div>
                        ${i === 0 ? '<span class="bg-yellow-100 text-yellow-800 text-xs font-medium px-2 py-1 rounded-full whitespace-nowrap">🏆 Lowest price</span>' : ''}
                    </div>
                    <div class="grid grid-cols-2 sm:grid-cols-4 gap-4 mb-4">
                        ${stat('Input', perMillion(m.input))}
                        ${stat('Output', perMillion(m.output))}
                        ${stat('Blended', perMillion(m.blended))}
                        ${stat('Context', formatContext(m.context))}
                    </div>
                    <div class="flex flex-wrap gap-2 mb-4">
                        ${m.flags & FLAG.vision ? tag('Vision', 'bg-teal-100 text-teal-800') : ''}
                        ${m.flags & FLAG.functions ? tag('Functions', 'bg-blue-100 text-blue-800') : ''}
                        ${m.flags & FLAG.streaming ? tag('Streaming', 'bg-green-100 text-green-800') : ''}
                        ${tag(m.category, 'bg-gray-100 text-gray-700')}
                        ${batchBadge(m)}
                        ${shutdownBadge(m)}
                    </div>
                    <div class="flex gap-2">
                        ${m.flags & FLAG.openrouter ? `<a href="https://openrouter.ai/models?q=${encodeURIComponent(m.name)}" target="_blank" rel="noopener" class="flex-1 text-center bg-brand-700 text-white py-2 rounded-lg text-sm font-medium hover:bg-brand-800 transition-colors">Try on OpenRouter</a>` : ''}
                        <a href="calculator.html?model=${encodeURIComponent(m.id)}" class="px-4 py-2 border border-gray-200 rounded-lg text-sm font-medium text-gray-700 hover:bg-gray-50 transition-colors">Calculate</a>
                    </div>
                </div>`;
        }
        
        function render() {
            const state = readState();
            showState(state);
            const need = readNeed(state);
            document.querySelectorAll('.cat-btn').forEach(b => {
                b.classList.toggle('active', b.dataset.cat === state.category);
                b.setAttribute('aria-pressed', b.dataset.cat === state.category);
            });
            el('price-display').textContent = need.maxPrice >= NO_LIMIT ? 'No limit' : '$' + need.maxPrice;
            if (!allModels) return;
            const found = findModels(allModels, need);
            const shown = found.slice(0, visibleCards);
            el('result-count').textContent = `Showing ${shown.length.toLocaleString('en-US')} of ${found.length.toLocaleString('en-US')}`;
            el('show-more').classList.toggle('hidden', shown.length === found.length);
            el('results').innerHTML = shown.map(cardHtml).join('') ||
                '<div class="text-center py-12 text-gray-600"><span class="text-4xl block mb-2">🔍</span>No models match your criteria. Try adjusting filters.</div>';
        }
        
        function update() {
            visibleCards = PAGE_SIZE;
            render();
        }
        
        async function loadData() {
            try {
                allModels = decodeModels(await fetchJson('data/models.json'));
            } catch (error) {
                console.error(error);
                el('results').innerHTML = loadErrorHtml('the model list');
                return;
            }
            render();
        }
        
        el('categories').addEventListener('click', e => {
            const button = e.target.closest('.cat-btn');
            if (!button) return;
            el('category').value = button.dataset.cat;
            update();
        });
        listenToFilters();
        el('show-more').addEventListener('click', () => { visibleCards += PAGE_SIZE; render(); });
        
        restoreState();
        // The category comes from the URL and has no control that would reject an unknown one
        if (![...document.querySelectorAll('.cat-btn')].some(b => b.dataset.cat === el('category').value)) el('category').value = '';
        render();
        loadData();
'''

# Twin of _render_day() and _render_change(): keep the HTML identical
CHANGELOG_JS = r'''
        const GROUP_LIMIT = __GROUP_LIMIT__;
        const DAYS_PER_CLICK = 30;
        const PRICE_FIELDS = ['input_per_million', 'output_per_million'];
        const GROUPS = [
            ['price_decrease', '📉 Price Drops', 'green', 'drops'],
            ['price_increase', '📈 Price Increases', 'red', 'increases'],
            ['new_model', '🆕 New Models', 'blue', 'new'],
            ['removed_model', '❌ Discontinued', 'gray', 'removed'],
            ['other', '🔄 Other Changes', 'amber', 'other']
        ];
        let archive = null;  // promise for changelog-archive.json
        let oldestShown = __OLDEST_SHOWN__;
        
        function formatPercent(pct) {
            pct = Math.abs(pct);
            return pct >= 10 ? Math.floor(pct + 0.5).toLocaleString('en-US') + '%' : (Math.floor(pct * 10 + 0.5) / 10).toFixed(1) + '%';
        }
        
        function fieldLabel(field) {
            const text = field.replaceAll('_per_million', '').replaceAll('_', ' ');
            return text.charAt(0).toUpperCase() + text.slice(1).toLowerCase();
        }
        
        function renderChange([kind, id, field, oldValue, newValue, pct], names) {
            const [name, provider] = names[id] || [id, ''];
            const label = esc(fieldLabel(field));
            let bg = 'bg-gray-100', nameClass = 'text-gray-900', detail;
            if (kind === 'price_decrease' || kind === 'price_increase') {
                const [color, sign] = kind === 'price_decrease' ? ['green', '-'] : ['red', '+'];
                bg = `bg-${color}-50`;
                detail = `<div class="text-sm"><span class="text-gray-600 line-through">${formatPrice(oldValue)}</span> → <span class="text-${color}-700 font-bold">${formatPrice(newValue)}</span></div>` +
                    `<div class="text-xs text-${color}-700 font-medium">${pct ? sign + formatPercent(pct) + ' ' : ''}${label}</div>`;
            } else if (kind === 'new_model') {
                bg = 'bg-blue-50';
                detail = `<div class="text-sm text-blue-700 font-medium">${(newValue || [null, null]).map(formatPrice).join(' / ')}</div><div class="text-xs text-gray-600">input / output per M</div>`;
            } else if (kind === 'removed_model') {
                nameClass = 'text-gray-600 line-through';
                detail = '<div class="text-gray-600 text-sm">Discontinued</div>';
            } else {
                bg = 'bg-amber-50';
                const text = PRICE_FIELDS.includes(field) ? formatPrice : v => typeof v === 'number' ? v.toLocaleString('en-US') : v === null ? 'unknown' : esc(v);
                detail = `<div class="text-sm text-gray-700">${text(oldValue)} → ${text(newValue)}</div><div class="text-xs text-gray-600">${label}</div>`;
            }
            return `<div class="flex items-center justify-between gap-3 py-2 px-3 ${bg} rounded-lg"><div class="min-w-0 break-words">` +
                `<span class="font-medium ${nameClass}" title="${esc(id)}">${esc(name)}</span> ` +
                `<span class="text-gray-600 text-sm ml-1">${esc(provider)}</span></div>` +
                `<div class="text-right shrink-0">${detail}</div></div>`;
        }
        
        function renderDay([date, changes], names, limit = GROUP_LIMIT) {
            const day = new Date(date);
            const format = options => day.toLocaleDateString('en-US', { ...options, timeZone: 'UTC' });
            let counts = '', groups = '';
            for (const [kind, title, color, noun] of GROUPS) {
                const items = changes.filter(c => c[0] === kind);
                if (!items.length) continue;
                counts += `<span class="flex items-center gap-1 text-${color}-700"><span class="w-2 h-2 bg-${color}-500 rounded-full"></span>${items.length} ${noun}</span>`;
                const more = items.length > limit ? `<button type="button" data-show-all="${date}|${kind}" class="mt-3 text-sm font-medium text-brand-700 hover:underline">Show all ${items.length}</button>` : '';
                groups += `<div><h3 class="text-sm font-semibold text-${color}-700 mb-3">${title}</h3><div class="space-y-2">${items.slice(0, limit).map(c => renderChange(c, names)).join('')}</div>${more}</div>`;
            }
            return `<div id="${date}" class="timeline-item relative pl-14 sm:pl-16 pb-10 scroll-mt-20">
<div class="absolute left-0 top-0 w-12 h-12 bg-gradient-to-br from-brand-500 to-cyan-400 rounded-xl flex items-center justify-center shadow-lg" aria-hidden="true"><span class="text-white font-bold text-sm">${day.getUTCDate()}</span></div>
<div class="bg-white rounded-2xl shadow-lg overflow-hidden border border-gray-100">
<div class="px-4 sm:px-6 py-4 bg-gradient-to-r from-gray-50 to-white border-b border-gray-100 flex flex-wrap items-center justify-between gap-2">
<div><h2 class="text-lg font-bold text-gray-900"><a href="#${date}" class="hover:underline">${format({ year: 'numeric', month: 'long', day: 'numeric' })}</a></h2><p class="text-sm text-gray-600">${format({ weekday: 'long' })}</p></div>
<div class="flex flex-wrap items-center gap-3 text-sm">${counts}</div>
</div>
<div class="p-4 sm:p-6 space-y-6">${groups}</div>
</div>
</div>
`;
        }
        
        async function loadArchive() {
            try {
                archive = archive || fetchJson('data/changelog-archive.json');
                return await archive;
            } catch (error) {
                console.error(error);
                archive = null;
                return null;
            }
        }
        
        // ---- One day (#2026-01-31) or the changes of one model (?q=), above the timeline
        
        const el = id => document.getElementById(id);
        const MAX_FOUND_DAYS = 60;
        
        function showPicked(html, note) {
            el('picked').innerHTML = html;
            el('picked-note').textContent = note;
            el('picked-note').classList.remove('hidden');
            el('show-all-days').classList.remove('hidden');
        }
        
        function clearPicked() {
            el('picked').innerHTML = el('picked-note').textContent = '';
            el('picked-note').classList.add('hidden');
            el('show-all-days').classList.add('hidden');
            el('timeline').classList.remove('hidden');
        }
        
        async function showDay(date) {
            el('day').value = date;
            clearPicked();
            const onPage = document.getElementById(date);
            if (onPage) { onPage.scrollIntoView(); return; }
            showPicked('', 'Loading...');
            const data = await loadArchive();
            if (!data) { showPicked('', 'Could not load older changes. Please try again.'); return; }
            const day = data.days.find(d => d[0] === date);
            if (day) {
                showPicked(renderDay(day, data.names), 'Changes of one day. The newest days follow below.');
                document.getElementById(date).scrollIntoView();
                return;
            }
            const before = data.days.find(d => d[0] < date), after = data.days.filter(d => d[0] > date).pop();
            const link = (d, text) => d ? `<a href="#${d[0]}" class="font-medium text-brand-700 underline">${text}: ${formatDate(d[0])}</a>` : '';
            showPicked(`<p class="mb-10 flex flex-wrap gap-4 text-sm">${link(before, 'Previous')}${link(after, 'Next')}</p>`, `No changes were recorded on ${formatDate(date)}.`);
        }
        
        // Days with only the changes that match a model name, id or provider
        function findChanges(data, query) {
            return data.days.map(([date, changes]) => [date, changes.filter(([, id]) => {
                const [name, provider] = data.names[id] || [id, ''];
                return matchesSearch({ id, name, provider }, query);
            })]).filter(day => day[1].length);
        }
        
        async function showModel(query) {
            clearPicked();
            el('day').value = '';
            history.replaceState(null, '', query ? '?q=' + encodeURIComponent(query) : location.pathname);
            if (!query) return;
            showPicked('', 'Loading...');
            const data = await loadArchive();
            if (!data) { showPicked('', 'Could not load the changes. Please try again.'); return; }
            const days = findChanges(data, query);
            const count = days.reduce((sum, day) => sum + day[1].length, 0);
            el('timeline').classList.add('hidden');
            showPicked(days.slice(0, MAX_FOUND_DAYS).map(day => renderDay(day, data.names, Infinity)).join(''),
                `${count.toLocaleString('en-US')} ${count === 1 ? 'change' : 'changes'} on ${days.length.toLocaleString('en-US')} ${days.length === 1 ? 'day' : 'days'} for "${query}"` +
                (days.length > MAX_FOUND_DAYS ? `. Showing the newest ${MAX_FOUND_DAYS} days.` : '.'));
        }
        
        function followHash() {
            const date = location.hash.slice(1);
            if (/^\d{4}-\d\d-\d\d$/.test(date) && !isNaN(Date.parse(date))) showDay(date);
        }
        
        el('day-form').addEventListener('submit', e => {
            e.preventDefault();
            const date = el('day').value;
            if (!date) return;
            el('model').value = '';
            if (location.hash === '#' + date) showDay(date);
            else { history.replaceState(null, '', location.pathname); location.hash = date; }
        });
        el('model-form').addEventListener('submit', e => {
            e.preventDefault();
            showModel(el('model').value.trim());
        });
        el('show-all-days').addEventListener('click', () => {
            el('model').value = '';
            clearPicked();
            history.replaceState(null, '', location.pathname);
            el('model').focus();
        });
        window.addEventListener('hashchange', followHash);
        const asked = new URLSearchParams(location.search).get('q');
        if (asked) { el('model').value = asked; showModel(asked); }
        else followHash();
        
        el('load-older')?.addEventListener('click', async e => {
            const button = e.currentTarget, status = el('older-status');
            button.disabled = true;
            status.textContent = 'Loading...';
            const data = await loadArchive();
            button.disabled = false;
            if (!data) { status.textContent = 'Could not load older changes. Please try again.'; return; }
            const older = data.days.filter(day => day[0] < oldestShown);
            const batch = older.slice(0, DAYS_PER_CLICK);
            if (batch.some(day => el('picked').querySelector(`[id="${day[0]}"]`))) clearPicked();  // no day twice
            el('older-days').insertAdjacentHTML('beforeend', batch.map(day => renderDay(day, data.names)).join(''));
            if (batch.length) oldestShown = batch[batch.length - 1][0];
            const left = older.length - batch.length;
            status.textContent = left ? `${left.toLocaleString('en-US')} older days with changes` : 'That is everything we have tracked';
            button.classList.toggle('hidden', !left);
        });
        
        document.addEventListener('click', async e => {
            const button = e.target.closest('[data-show-all]');
            if (!button) return;
            const [date, kind] = button.dataset.showAll.split('|');
            button.disabled = true;
            const data = await loadArchive();
            button.disabled = false;
            const day = data && data.days.find(d => d[0] === date);
            if (!day) { button.textContent = 'Could not load the rest. Try again'; return; }
            button.previousElementSibling.innerHTML = day[1].filter(c => c[0] === kind).map(c => renderChange(c, data.names)).join('');
            button.remove();
        });
'''


def get_scripts(prices: dict, page_js: str = "") -> str:
    """Return the shared inline script, followed by the script of the page."""
    return f'''
    <script>
        const DATA_GENERATED_AT = {js_literal(prices.get("generated_at"))};
        {COMMON_JS}
        showStaleBanner();
        {page_js}
    </script>
'''


def cheapest_models(prices: dict, limit: int = 10) -> list[tuple[str, dict]]:
    """Cheapest paid chat models by blended price, one entry per model name."""
    ranked = []
    for model_id, model in prices.get("models", {}).items():
        blended = blended_price(*model_prices(model))
        # A chat model that charges for one side only is a router or a gap in the feed
        if not all(model_prices(model)) or is_shut_down(model, prices) or is_batch(model_id, model):
            continue
        if model_type(model) == "chat" and blended:
            ranked.append((blended, model_id, model))
    ranked.sort(key=lambda r: r[:2])

    result, seen = [], set()
    for _, model_id, model in ranked:
        # The same open model is sold by many hosts: keep only its cheapest listing
        name = (model.get("display_name") or model_id).lower().split(": ")[-1]
        name = re.sub(r"\([^)]*\)|\b(meta|instruct)\b", "", name)
        key = re.sub(r"[^a-z0-9.]", "", name) or model_id
        if key in seen:
            continue
        seen.add(key)
        result.append((model_id, model))
        if len(result) == limit:
            break
    return result


def _render_recent_change(change: dict, models: dict) -> str:
    """Render one line of the homepage's recent changes."""
    model_id = change.get("model_id") or "Unknown"
    name = (models.get(model_id) or {}).get("display_name") or model_id.split("/")[-1]
    kind = change_kind(change)
    pct = change.get("percent_change")
    field = _field_label(change.get("field"))
    if kind == "price_decrease":
        icon, color, label = "📉", "text-green-700", f"-{_format_percent(pct)}" if pct else "Lower"
    elif kind == "price_increase":
        icon, color, label = "📈", "text-red-600", f"+{_format_percent(pct)}" if pct else "Higher"
    elif kind == "new_model":
        icon, color, label, field = "🆕", "text-blue-600", "New", ""
    elif kind == "removed_model":
        icon, color, label, field = "❌", "text-gray-600", "Removed", ""
    else:
        icon, color, label = "🔄", "text-gray-600", "Changed"
    return f'''
        <div class="flex items-center justify-between gap-3 py-3 border-b border-gray-100 last:border-0">
            <div class="flex items-center space-x-3 min-w-0">
                <span class="text-xl" aria-hidden="true">{icon}</span>
                <span class="font-medium text-gray-900 break-words min-w-0" title="{escape(model_id)}">{escape(name)}</span>
            </div>
            <span class="{color} font-semibold text-right text-sm">{label}<span class="block text-xs font-normal text-gray-600">{escape(field)}</span></span>
        </div>'''


def generate_index(prices: dict, changelog: dict) -> str:
    """Generate homepage with professional design."""
    models = prices.get("models", {})
    total = len(models)
    provider_count = len(set(m.get("provider") for m in models.values() if m.get("provider")))
    categories = (prices.get("metadata") or {}).get("categories") or {}
    
    update_dt = parse_time(prices.get("generated_at"))
    update_str = update_dt.strftime("%B %d, %Y at %H:%M UTC") if update_dt else "Unknown"
    
    cheapest_html = ""
    for i, (model_id, model) in enumerate(cheapest_models(prices)):
        inp, out = model_prices(model)
        category = model.get("category") or "standard"
        badge_color = {
            "flagship": "bg-teal-100 text-teal-700",
            "standard": "bg-blue-100 text-blue-700", 
            "budget": "bg-green-100 text-green-700",
            "code": "bg-amber-100 text-amber-700",
        }.get(category, "bg-gray-100 text-gray-700")
        
        rank_badge = ""
        if i == 0:
            rank_badge = '<span class="ml-2 text-xs bg-yellow-100 text-yellow-700 px-2 py-0.5 rounded-full whitespace-nowrap">🏆 Lowest price</span>'
        
        cheapest_html += f'''
        <tr class="border-b border-gray-100 hover:bg-gray-50 transition-colors">
            <td class="py-4 px-4">
                <div class="font-semibold text-gray-900">{escape(model.get("display_name") or model_id)}{rank_badge}</div>
                <div class="text-sm text-gray-600">{escape(model.get("provider") or "Unknown")}</div>
            </td>
            <td class="py-4 px-4 font-mono text-sm">{format_price(inp)}</td>
            <td class="py-4 px-4 font-mono text-sm">{format_price(out)}</td>
            <td class="py-4 px-4 font-mono text-sm">{format_price(blended_price(inp, out))}</td>
            <td class="py-4 px-4 text-sm text-gray-600">{format_context(model.get("context_window"))}</td>
            <td class="py-4 px-4"><span class="text-xs px-2 py-1 rounded-full {badge_color}">{escape(category)}</span></td>
        </tr>'''
    
    # Category stats
    cat_html = ""
    for cat, count in sorted(categories.items(), key=lambda x: -x[1]):
        cat_html += f'<span class="px-3 py-1 bg-gray-100 rounded-full text-sm text-gray-700">{escape(cat)}: {count:,}</span>'
    
    # Recent changes: price changes first, then the order of the file; one line per model
    changes = normalize_changes(changelog.get("changes") or [])
    changes.sort(key=lambda c: not change_kind(c).startswith("price_"))
    first_changes: dict[str, dict] = {}
    for change in changes:
        first_changes.setdefault(change.get("model_id") or "Unknown", change)
    changes_html = "".join(_render_recent_change(c, models) for c in list(first_changes.values())[:5])
    
    if not changes_html:
        changes_html = '''
        <div class="text-center py-8 text-gray-600">
            <span class="text-4xl mb-2 block">✨</span>
            <p>No recent price changes</p>
            <p class="text-sm">Prices are stable</p>
        </div>'''
    
    return f'''<!DOCTYPE html>
<html lang="en">
<head>
    {get_common_head("index.html", "LLM Price Tracker - Compare AI Model Pricing in Real-Time", f"Compare real-time pricing for {total:,} AI language models from OpenAI, Anthropic, Google, Meta, and more.")}
</head>
<body class="bg-gradient-to-br from-gray-50 to-gray-100 min-h-screen">
    {get_nav("home")}
    
    <!-- Hero Section -->
    <header class="gradient-bg text-white py-20 relative overflow-hidden">
        <div class="absolute inset-0 bg-black/10"></div>
        <div class="absolute -top-24 -right-24 w-96 h-96 bg-white/10 rounded-full blur-3xl"></div>
        <div class="absolute -bottom-24 -left-24 w-96 h-96 bg-cyan-500/20 rounded-full blur-3xl"></div>
        <div class="max-w-7xl mx-auto px-4 text-center relative">
            <div class="inline-flex items-center bg-white/20 backdrop-blur-sm px-4 py-2 rounded-full text-sm mb-6">
                <span class="w-2 h-2 bg-green-400 rounded-full mr-2 animate-pulse"></span>
                Updated every 6 hours
            </div>
            <h1 class="text-5xl md:text-6xl font-extrabold mb-6 tracking-tight">
                LLM Price Tracker
            </h1>
            <p class="text-xl md:text-2xl mb-8 text-white/90 max-w-2xl mx-auto">
                Compare pricing for <span class="font-bold">{total:,}</span> AI models from {provider_count} providers.
                Find the best value for your needs.
            </p>
            <div class="flex flex-wrap justify-center gap-4">
                <a href="find.html" class="bg-white text-brand-700 px-8 py-4 rounded-xl font-semibold hover:bg-gray-100 transition-all shadow-lg hover:shadow-xl transform hover:-translate-y-1">
                    🔍 Find a Model
                </a>
                <a href="compare.html" class="bg-white/20 backdrop-blur-sm text-white px-8 py-4 rounded-xl font-semibold hover:bg-white/30 transition-all border border-white/30">
                    📊 Compare All
                </a>
            </div>
            <p class="text-sm text-white/70 mt-6">Last updated: {update_str}</p>
        </div>
    </header>
    
    <!-- Support Banner -->
    <aside aria-label="Support this site" class="max-w-7xl mx-auto px-4 -mt-4 mb-4 relative z-20">
        <a href="https://buymeacoffee.com/mrunrealgit" target="_blank" rel="noopener" 
           class="block bg-gradient-to-r from-yellow-50 to-orange-50 border border-yellow-200 rounded-xl p-4 hover:shadow-md transition-all group">
            <div class="flex items-center justify-center gap-3 text-center">
                <span class="text-2xl">☕</span>
                <span class="text-gray-700">If this tool saves you money on AI costs, consider <span class="font-semibold text-yellow-700 group-hover:text-yellow-800">buying me a coffee</span>!</span>
                <span class="text-yellow-800 group-hover:translate-x-1 transition-transform">→</span>
            </div>
        </a>
    </aside>
    
    <main id="main" tabindex="-1" class="outline-none max-w-7xl mx-auto px-4 py-12 -mt-8 relative z-10">
        <!-- Stats Cards -->
        <div class="grid grid-cols-2 md:grid-cols-4 gap-4 md:gap-6 mb-12">
            <div class="bg-white rounded-2xl shadow-lg p-6 text-center card-hover">
                <div class="w-12 h-12 bg-brand-100 rounded-xl flex items-center justify-center mx-auto mb-4">
                    <span class="text-2xl">🤖</span>
                </div>
                <div class="text-4xl font-bold text-gray-900">{total:,}</div>
                <div class="text-gray-600 text-sm">Models Tracked</div>
            </div>
            <div class="bg-white rounded-2xl shadow-lg p-6 text-center card-hover">
                <div class="w-12 h-12 bg-cyan-100 rounded-xl flex items-center justify-center mx-auto mb-4">
                    <span class="text-2xl">🏢</span>
                </div>
                <div class="text-4xl font-bold text-gray-900">{provider_count}</div>
                <div class="text-gray-600 text-sm">Providers</div>
            </div>
            <div class="bg-white rounded-2xl shadow-lg p-6 text-center card-hover">
                <div class="w-12 h-12 bg-green-100 rounded-xl flex items-center justify-center mx-auto mb-4">
                    <span class="text-2xl">📊</span>
                </div>
                <div class="text-4xl font-bold text-gray-900">{len(categories)}</div>
                <div class="text-gray-600 text-sm">Categories</div>
            </div>
            <div class="bg-white rounded-2xl shadow-lg p-6 text-center card-hover">
                <div class="w-12 h-12 bg-amber-100 rounded-xl flex items-center justify-center mx-auto mb-4">
                    <span class="text-2xl">⏱️</span>
                </div>
                <div class="text-4xl font-bold text-gray-900">6h</div>
                <div class="text-gray-600 text-sm">Update Frequency</div>
            </div>
        </div>
        
        <!-- Categories Pills -->
        <div class="bg-white rounded-2xl shadow-lg p-6 mb-8">
            <h2 class="text-lg font-semibold text-gray-900 mb-4">Categories</h2>
            <div class="flex flex-wrap gap-2">
                {cat_html}
            </div>
        </div>
        
        <!-- Main Content Grid -->
        <div class="grid lg:grid-cols-3 gap-8">
            <!-- Cheapest Models Table -->
            <div class="lg:col-span-2 bg-white rounded-2xl shadow-lg overflow-hidden">
                <div class="p-6 border-b border-gray-100">
                    <div class="flex items-center justify-between">
                        <h2 class="text-xl font-bold text-gray-900">💰 Top 10 Cheapest Models</h2>
                        <a href="compare.html" class="text-brand-700 hover:text-brand-800 text-sm font-medium whitespace-nowrap">
                            View all →
                        </a>
                    </div>
                    <p class="text-gray-600 text-sm mt-1">Paid chat models ranked by blended price: 3 parts input to 1 part output. $ per million tokens.</p>
                </div>
                <div class="overflow-x-auto" tabindex="0" role="region" aria-label="Cheapest models">
                    <table class="w-full data-table">
                        <thead>
                            <tr class="text-left text-gray-600 text-sm uppercase tracking-wider">
                                <th class="py-3 px-4 font-semibold">Model</th>
                                <th class="py-3 px-4 font-semibold">Input/M</th>
                                <th class="py-3 px-4 font-semibold">Output/M</th>
                                <th class="py-3 px-4 font-semibold">Blended/M</th>
                                <th class="py-3 px-4 font-semibold">Context</th>
                                <th class="py-3 px-4 font-semibold">Category</th>
                            </tr>
                        </thead>
                        <tbody>{cheapest_html}</tbody>
                    </table>
                </div>
            </div>
            
            <!-- Recent Changes -->
            <div class="bg-white rounded-2xl shadow-lg">
                <div class="p-6 border-b border-gray-100">
                    <div class="flex items-center justify-between">
                        <h2 class="text-xl font-bold text-gray-900">📈 Recent Changes</h2>
                        <a href="changelog.html" class="text-brand-700 hover:text-brand-800 text-sm font-medium whitespace-nowrap">
                            View all →
                        </a>
                    </div>
                </div>
                <div class="p-6">
                    {changes_html}
                </div>
            </div>
        </div>
        
        <!-- CTA Section -->
        <div class="mt-12 dark-section rounded-2xl p-8 text-white text-center relative overflow-hidden neon-glow">
            <div class="absolute -top-12 -right-12 w-48 h-48 bg-cyan-400/10 rounded-full blur-2xl"></div>
            <div class="relative">
                <h2 class="text-2xl md:text-3xl font-bold mb-4">🔔 Never Miss a Price Drop</h2>
                <p class="text-white/90 mb-6 max-w-lg mx-auto">
                    Get instant notifications when LLM prices change. Be the first to save on AI costs.
                </p>
                <div class="flex flex-col sm:flex-row gap-4 justify-center flex-wrap">
                    <a href="https://discord.gg/AZUajwQuvA" target="_blank" rel="noopener"
                       class="bg-cyan-400 text-dark-900 px-8 py-3 rounded-xl font-semibold hover:bg-cyan-300 transition-all shadow-lg">
                        💬 Join Discord
                    </a>
                    <a href="https://github.com/MrUnreal/LLMTracker" target="_blank" rel="noopener"
                       class="bg-white/20 backdrop-blur-sm text-white px-8 py-3 rounded-xl font-semibold hover:bg-white/30 transition-all border border-cyan-400/30">
                        ⭐ Star on GitHub
                    </a>
                </div>
            </div>
        </div>
        
        <!-- Quick Links -->
        <div class="mt-12 grid md:grid-cols-3 gap-6">
            <a href="calculator.html" class="bg-white rounded-2xl shadow-lg p-6 card-hover group">
                <div class="text-3xl mb-4">🧮</div>
                <h3 class="text-lg font-bold text-gray-900 group-hover:text-brand-700 transition-colors">Cost Calculator</h3>
                <p class="text-gray-600 text-sm mt-2">Estimate your monthly costs based on token usage</p>
            </a>
            <a href="find.html" class="bg-white rounded-2xl shadow-lg p-6 card-hover group">
                <div class="text-3xl mb-4">🔍</div>
                <h3 class="text-lg font-bold text-gray-900 group-hover:text-brand-700 transition-colors">Find Perfect Model</h3>
                <p class="text-gray-600 text-sm mt-2">Get recommendations based on your requirements</p>
            </a>
            <a href="hosts.html" class="bg-white rounded-2xl shadow-lg p-6 card-hover group">
                <div class="text-3xl mb-4">🏷️</div>
                <h3 class="text-lg font-bold text-gray-900 group-hover:text-brand-700 transition-colors">Same Model, Different Price</h3>
                <p class="text-gray-600 text-sm mt-2">See which host sells a model for less</p>
            </a>
            <a href="media.html" class="bg-white rounded-2xl shadow-lg p-6 card-hover group">
                <div class="text-3xl mb-4">🎨</div>
                <h3 class="text-lg font-bold text-gray-900 group-hover:text-brand-700 transition-colors">Image, Video and Audio</h3>
                <p class="text-gray-600 text-sm mt-2">Prices per image, second, minute or character</p>
            </a>
            <a href="changelog.html" class="bg-white rounded-2xl shadow-lg p-6 card-hover group">
                <div class="text-3xl mb-4">📈</div>
                <h3 class="text-lg font-bold text-gray-900 group-hover:text-brand-700 transition-colors">Price Changes</h3>
                <p class="text-gray-600 text-sm mt-2">Every price drop, increase and new model by day</p>
            </a>
            <a href="api.html" class="bg-white rounded-2xl shadow-lg p-6 card-hover group">
                <div class="text-3xl mb-4">🔌</div>
                <h3 class="text-lg font-bold text-gray-900 group-hover:text-brand-700 transition-colors">Raw Data</h3>
                <p class="text-gray-600 text-sm mt-2">Access pricing data as JSON for your own projects</p>
            </a>
        </div>
    </main>
    
    {get_footer(prices)}
    {get_scripts(prices)}
</body>
</html>'''


def generate_compare(prices: dict) -> str:
    """Generate model comparison page."""
    models = prices.get("models", {})
    providers = sorted(set(m.get("provider") or "Unknown" for m in models.values()))
    categories = sorted(set(m.get("category") or "standard" for m in models.values()))
    type_counts = Counter(model_type(m) for m in models.values())
    type_options = "".join(
        f'<option value="{escape(t)}"{" selected" if t == "chat" else ""}>{escape(TYPE_LABELS.get(t, t.replace("_", " ").capitalize()))} ({n:,})</option>'
        for t, n in type_counts.most_common()
    )
    
    return f'''<!DOCTYPE html>
<html lang="en">
<head>
    {get_common_head("compare.html", "Compare LLM Prices - Side by Side Model Comparison", f"Compare pricing for {len(models):,} AI models side by side. Filter by provider, category, and features.")}
</head>
<body class="bg-gradient-to-br from-gray-50 to-gray-100 min-h-screen">
    {get_nav("compare")}
    
    <main id="main" tabindex="-1" class="outline-none max-w-7xl mx-auto px-4 py-8">
        <!-- Header -->
        <div class="mb-8">
            <h1 class="text-3xl font-bold text-gray-900 mb-2">📊 Compare All Models</h1>
            <p class="text-gray-600">Filter and compare pricing across {len(models):,} AI models</p>
        </div>
        
        <!-- Filters -->
        <div class="bg-white rounded-2xl shadow-lg p-6 mb-8">
            <div class="grid md:grid-cols-5 gap-4">
                <div>
                    <label for="search" class="block text-sm font-medium text-gray-700 mb-2">Search</label>
                    <input type="text" id="search" placeholder="Search models..." 
                           class="w-full px-4 py-2 border border-gray-200 rounded-xl focus:ring-2 focus:ring-brand-500 focus:border-transparent outline-none transition-all">
                </div>
                <div>
                    <label for="modelType" class="block text-sm font-medium text-gray-700 mb-2">Type</label>
                    <select id="modelType" class="w-full px-4 py-2 border border-gray-200 rounded-xl focus:ring-2 focus:ring-brand-500 focus:border-transparent outline-none appearance-none bg-white cursor-pointer">
                        <option value="">All Types</option>
                        {type_options}
                    </select>
                </div>
                <div>
                    <label for="provider" class="block text-sm font-medium text-gray-700 mb-2">Provider</label>
                    <select id="provider" class="w-full px-4 py-2 border border-gray-200 rounded-xl focus:ring-2 focus:ring-brand-500 focus:border-transparent outline-none appearance-none bg-white cursor-pointer">
                        <option value="">All Providers</option>
                        {"".join(f'<option value="{escape(p)}">{escape(p)}</option>' for p in providers)}
                    </select>
                </div>
                <div>
                    <label for="category" class="block text-sm font-medium text-gray-700 mb-2">Category</label>
                    <select id="category" class="w-full px-4 py-2 border border-gray-200 rounded-xl focus:ring-2 focus:ring-brand-500 focus:border-transparent outline-none appearance-none bg-white cursor-pointer">
                        <option value="">All Categories</option>
                        {"".join(f'<option value="{escape(c)}">{escape(c.title())}</option>' for c in categories)}
                    </select>
                </div>
                <div>
                    <label for="sort" class="block text-sm font-medium text-gray-700 mb-2">Sort By</label>
                    <select id="sort" class="w-full px-4 py-2 border border-gray-200 rounded-xl focus:ring-2 focus:ring-brand-500 focus:border-transparent outline-none appearance-none bg-white cursor-pointer">
                        <option value="input_asc">Input price: low to high</option>
                        <option value="input_desc">Input price: high to low</option>
                        <option value="output_asc">Output price: low to high</option>
                        <option value="output_desc">Output price: high to low</option>
                        <option value="blended_asc">Blended price (3:1): low to high</option>
                        <option value="blended_desc">Blended price (3:1): high to low</option>
                        <option value="context_desc">Context: largest first</option>
                        <option value="context_asc">Context: smallest first</option>
                        <option value="name_asc">Name: A-Z</option>
                        <option value="name_desc">Name: Z-A</option>
                        <option value="provider_asc">Provider: A-Z</option>
                        <option value="provider_desc">Provider: Z-A</option>
                        <option value="category_asc">Category: A-Z</option>
                        <option value="category_desc">Category: Z-A</option>
                    </select>
                </div>
            </div>
            <div class="mt-4 flex items-center justify-between">
                <div class="text-sm text-gray-600" role="status">
                    Showing <span id="count" class="font-semibold text-brand-700">0</span> of <span id="count-total" class="font-semibold text-brand-700">0</span> models
                </div>
                <button type="button" id="reset" class="text-sm text-brand-700 hover:text-brand-700 font-medium">
                    Reset Filters
                </button>
            </div>
        </div>
        
        <!-- Side by side -->
        <section id="comparison" tabindex="-1" aria-labelledby="comparison-title" class="hidden outline-none scroll-mt-20 bg-white rounded-2xl shadow-lg p-4 sm:p-6 mb-8 min-h-[36rem]">
            <h2 id="comparison-title" class="text-lg font-semibold text-gray-900 mb-2">Side by Side</h2>
            <div id="comparison-table" class="overflow-x-auto" tabindex="0" role="region" aria-label="Selected models side by side"></div>
        </section>
        
        <!-- Table -->
        <div class="bg-white rounded-2xl shadow-lg overflow-hidden">
            <p class="px-4 pt-4 text-sm text-gray-600">Tick up to 4 models to compare them side by side.</p>
            <div class="overflow-x-auto" tabindex="0" role="region" aria-label="Models">
                <table class="w-full table-fixed sm:table-auto data-table" id="models-table">
                    <thead>
                        <tr class="text-left text-gray-600 text-xs uppercase tracking-wider bg-gray-50">
                            <th class="w-8 sm:w-10 py-4 pl-2 sm:pl-4"><span class="sr-only">Compare</span></th>
                            <th class="py-4 px-2 sm:px-4 font-semibold" data-key="name"><button type="button" class="uppercase font-semibold hover:text-brand-700 sm:whitespace-nowrap text-left">Model <span class="sort-arrow text-brand-700" aria-hidden="true"></span></button></th>
                            <th class="hidden sm:table-cell py-4 px-4 font-semibold" data-key="provider"><button type="button" class="uppercase font-semibold hover:text-brand-700 sm:whitespace-nowrap text-left">Provider <span class="sort-arrow text-brand-700" aria-hidden="true"></span></button></th>
                            <th class="w-[4.25rem] sm:w-auto py-4 px-1 sm:px-4 font-semibold" data-key="input"><button type="button" class="uppercase font-semibold hover:text-brand-700 sm:whitespace-nowrap text-left"><span class="sm:hidden">In $/M</span><span class="hidden sm:inline">Input $/M</span> <span class="sort-arrow text-brand-700" aria-hidden="true"></span></button></th>
                            <th class="w-[4.25rem] sm:w-auto py-4 px-1 sm:px-4 font-semibold" data-key="output"><button type="button" class="uppercase font-semibold hover:text-brand-700 sm:whitespace-nowrap text-left"><span class="sm:hidden">Out $/M</span><span class="hidden sm:inline">Output $/M</span> <span class="sort-arrow text-brand-700" aria-hidden="true"></span></button></th>
                            <th class="w-12 sm:w-auto py-4 px-1 sm:px-4 font-semibold" data-key="context" data-first="desc"><button type="button" class="uppercase font-semibold hover:text-brand-700 sm:whitespace-nowrap text-left"><span class="sm:hidden">Ctx</span><span class="hidden sm:inline">Context</span> <span class="sort-arrow text-brand-700" aria-hidden="true"></span></button></th>
                            <th class="hidden sm:table-cell py-4 px-4 font-semibold" data-key="category"><button type="button" class="uppercase font-semibold hover:text-brand-700 sm:whitespace-nowrap text-left">Category <span class="sort-arrow text-brand-700" aria-hidden="true"></span></button></th>
                            <th class="hidden sm:table-cell py-4 px-4 font-semibold">Features</th>
                            <th class="hidden sm:table-cell py-4 px-4 font-semibold">Actions</th>
                        </tr>
                    </thead>
                    <tbody id="models-body">
                        <tr><td colspan="9" class="h-screen align-top py-12 text-center text-gray-600">Loading models...</td></tr>
                    </tbody>
                </table>
            </div>
            <div class="p-4 text-center">
                <button type="button" id="show-more" class="hidden bg-brand-700 text-white px-6 py-2 rounded-lg text-sm font-medium hover:bg-brand-800 transition-colors">Show more</button>
            </div>
        </div>
        
        <!-- Support CTA -->
        <div class="mt-8 text-center">
            <a href="https://buymeacoffee.com/mrunrealgit" target="_blank" rel="noopener" 
               class="inline-flex items-center gap-2 text-gray-600 hover:text-yellow-800 transition-colors group">
                <span class="text-lg group-hover:animate-bounce">☕</span>
                <span class="text-sm">Found a cheaper model? <span class="font-medium text-yellow-800">Buy me a coffee</span></span>
            </a>
        </div>
    </main>
    
    <div id="pick-bar" role="region" aria-label="Selected models" class="hidden sticky bottom-0 z-40 bg-white border-t border-gray-200 shadow-lg">
        <div class="max-w-7xl mx-auto px-4 py-3 flex flex-wrap items-center justify-center gap-x-3 gap-y-2 text-sm">
            <span id="pick-count" role="status" class="text-gray-700"></span>
            <button type="button" id="compare-picks" class="bg-brand-700 text-white px-4 py-2 rounded-lg font-medium hover:bg-brand-800 disabled:bg-gray-200 disabled:text-gray-600">Compare<span class="hidden sm:inline"> side by side</span></button>
            <button type="button" id="clear-picks" class="px-2 py-2 text-gray-700 underline">Clear</button>
        </div>
    </div>
    
    {get_footer(prices)}
    {get_scripts(prices, COMPARE_JS)}
</body>
</html>'''


def generate_calculator(prices: dict, default_model: str) -> str:
    """Generate cost calculator page."""
    script = f"const DEFAULT_MODEL = {js_literal(default_model)};\n{CALCULATOR_JS}"
    return f'''<!DOCTYPE html>
<html lang="en">
<head>
    {get_common_head("calculator.html", "LLM Cost Calculator - Estimate Your AI Spending", "Calculate and compare LLM costs based on your token usage. Find the cheapest model for your needs.")}
</head>
<body class="bg-gradient-to-br from-gray-50 to-gray-100 min-h-screen">
    {get_nav("calculator")}
    
    <main id="main" tabindex="-1" class="outline-none max-w-5xl mx-auto px-4 py-8">
        <div class="mb-8">
            <h1 class="text-3xl font-bold text-gray-900 mb-2">🧮 Cost Calculator</h1>
            <p class="text-gray-600">Estimate your LLM costs based on token usage</p>
        </div>
        
        <div class="grid lg:grid-cols-2 gap-8">
            <!-- Input Form -->
            <div class="bg-white rounded-2xl shadow-lg p-6">
                <h2 class="text-lg font-semibold text-gray-900 mb-6">Configure Usage</h2>
                
                <div class="space-y-6">
                    <div>
                        <label for="model-search" class="block text-sm font-medium text-gray-700 mb-2">Search Model</label>
                        <div id="model-picker" class="relative">
                            <input type="text" id="model-search" placeholder="Type to search (e.g. gpt-4, claude, llama...)" 
                                   autocomplete="off" role="combobox" aria-expanded="false" aria-controls="search-results" aria-autocomplete="list"
                                   class="w-full px-4 py-3 border border-gray-200 rounded-xl focus:ring-2 focus:ring-brand-500 focus:border-transparent outline-none">
                            <div id="search-results" role="listbox" tabindex="-1" aria-label="Models" class="absolute z-40 w-full mt-1 bg-white border border-gray-200 rounded-xl shadow-lg max-h-80 overflow-y-auto hidden"></div>
                        </div>
                        <p id="missing-model" role="status" class="hidden mt-3 text-sm text-amber-800 break-words"></p>
                        <div id="selected-model" tabindex="-1" role="group" aria-label="Selected model" class="mt-3 p-3 bg-brand-50 border border-brand-200 rounded-xl scroll-mt-20 min-h-[7rem] outline-none focus:ring-2 focus:ring-brand-500">
                            <div class="flex justify-between items-start gap-3">
                                <div class="min-w-0 break-words">
                                    <div class="font-medium text-gray-900" id="selected-name">Loading...</div>
                                    <div class="text-xs text-gray-600 font-mono break-all" id="selected-id"></div>
                                    <div class="text-sm text-gray-600" id="selected-provider"></div>
                                </div>
                                <div class="text-right">
                                    <div class="text-sm font-medium text-brand-700" id="selected-prices"></div>
                                    <button type="button" id="clear-model" class="text-xs text-gray-600 hover:text-red-600">✕ Clear</button>
                                </div>
                            </div>
                        </div>
                    </div>
                    
                    <div class="grid grid-cols-2 gap-4">
                        <div>
                            <label for="input-tokens" class="block text-sm font-medium text-gray-700 mb-2">Input Tokens</label>
                            <input type="number" id="input-tokens" value="2000" min="0" step="100" aria-describedby="input-tokens-hint"
                                   class="w-full px-4 py-3 border border-gray-200 rounded-xl focus:ring-2 focus:ring-brand-500 outline-none disabled:bg-gray-100 disabled:text-gray-600">
                            <p id="input-tokens-hint" class="text-xs text-gray-600 mt-1">Per request</p>
                        </div>
                        <div>
                            <label for="output-tokens" class="block text-sm font-medium text-gray-700 mb-2">Output Tokens</label>
                            <input type="number" id="output-tokens" value="500" min="0" step="100" aria-describedby="output-tokens-hint"
                                   class="w-full px-4 py-3 border border-gray-200 rounded-xl focus:ring-2 focus:ring-brand-500 outline-none disabled:bg-gray-100 disabled:text-gray-600">
                            <p id="output-tokens-hint" class="text-xs text-gray-600 mt-1">Per request</p>
                        </div>
                        <div>
                            <label for="requests" class="block text-sm font-medium text-gray-700 mb-2">Requests per Day</label>
                            <input type="number" id="requests" value="100" min="0" step="10" aria-describedby="requests-hint"
                                   class="w-full px-4 py-3 border border-gray-200 rounded-xl focus:ring-2 focus:ring-brand-500 outline-none disabled:bg-gray-100 disabled:text-gray-600">
                            <p id="requests-hint" class="text-xs text-gray-600 mt-1">A month counts 30 days</p>
                        </div>
                        <div>
                            <label for="cached-percent" class="block text-sm font-medium text-gray-700 mb-2">Cached Input (%)</label>
                            <input type="number" id="cached-percent" value="0" min="0" step="5" max="100" aria-describedby="cached-hint"
                                   class="w-full px-4 py-3 border border-gray-200 rounded-xl focus:ring-2 focus:ring-brand-500 outline-none disabled:bg-gray-100 disabled:text-gray-600">
                            <p id="cached-hint" class="text-xs text-gray-600 mt-1">Share of input read from cache</p>
                        </div>
                    </div>
                </div>
            </div>
            
            <!-- Results -->
            <div class="bg-white rounded-2xl shadow-lg p-6">
                <h2 class="text-lg font-semibold text-gray-900 mb-6">Estimated Costs</h2>
                
                <div class="space-y-4">
                    <p id="cost-note" role="status" class="hidden bg-amber-50 border border-amber-200 text-amber-900 rounded-xl p-4 text-sm"></p>
                    <div class="bg-gradient-to-r from-brand-700 to-brand-600 rounded-xl p-6 text-white">
                        <div class="text-sm opacity-90 mb-1">Monthly Cost</div>
                        <div class="text-4xl font-bold" id="monthly-cost">-</div>
                    </div>
                    
                    <div class="grid grid-cols-2 gap-4">
                        <div class="bg-gray-50 rounded-xl p-4">
                            <div class="text-sm text-gray-600 mb-1">Per Request</div>
                            <div class="text-xl font-semibold text-gray-900" id="per-request">-</div>
                        </div>
                        <div class="bg-gray-50 rounded-xl p-4">
                            <div class="text-sm text-gray-600 mb-1">Daily Cost</div>
                            <div class="text-xl font-semibold text-gray-900" id="daily-cost">-</div>
                        </div>
                    </div>
                    
                    <div class="border-t border-gray-100 pt-4">
                        <div class="flex justify-between text-sm mb-2">
                            <span class="text-gray-600">Input cost per month</span>
                            <span class="font-medium" id="input-cost">-</span>
                        </div>
                        <div class="flex justify-between text-sm">
                            <span class="text-gray-600">Output cost per month</span>
                            <span class="font-medium" id="output-cost">-</span>
                        </div>
                    </div>
                </div>
            </div>
        </div>
        
        <!-- Price history -->
        <div id="history-card" class="mt-8 bg-white rounded-2xl shadow-lg p-6">
            <h2 class="text-lg font-semibold text-gray-900 mb-4">📈 Price History</h2>
            <div id="history"><p class="text-gray-600">Loading...</p></div>
        </div>
        
        <!-- Other hosts -->
        <div id="hosts" class="mt-8 bg-white rounded-2xl shadow-lg p-4 sm:p-6 scroll-mt-20 hidden">
            <h2 class="text-lg font-semibold text-gray-900 mb-1">🏷️ Same Model, Other Hosts</h2>
            <p class="text-sm text-gray-600 mb-4">Monthly cost of the usage above at each host's cheapest listing. Speed and quantisation can differ. <span id="host-undated" class="hidden">This name has dated snapshots too, so hosts may serve different ones.</span></p>
            <table class="w-full text-sm text-left">
                <thead><tr class="text-gray-600">
                    <th class="py-2 px-1 sm:px-3 font-medium">Host</th><th class="py-2 px-1 sm:px-3 font-medium">Per month</th><th class="py-2 px-1 sm:px-3 font-medium">Difference</th>
                    <th class="hidden sm:table-cell py-2 px-3 font-medium">Input / output per M</th><th class="py-2 px-1 sm:px-3 font-medium">Context</th>
                </tr></thead>
                <tbody id="host-rows"></tbody>
            </table>
            <button type="button" id="all-hosts" class="hidden mt-3 text-sm font-medium text-brand-700 hover:underline">Show all hosts</button>
        </div>
        
        <!-- Alternatives -->
        <div class="mt-8 bg-white rounded-2xl shadow-lg p-6">
            <h2 class="text-lg font-semibold text-gray-900 mb-1">💡 Cheaper Alternatives</h2>
            <p class="text-sm text-gray-600 mb-2">Lowest total cost for the usage above. Price only: quality differs. <span id="alt-needs" class="font-medium text-gray-900"></span></p>
            <div class="flex flex-wrap items-center gap-x-6 gap-y-2 mb-4 text-sm text-gray-700">
                <label for="alt-context" class="flex flex-wrap items-center gap-2">Context window
                    <select id="alt-context" class="max-w-full px-3 py-2 border border-gray-200 rounded-xl bg-white focus:ring-2 focus:ring-brand-500 outline-none">
                        <option value="half">Comparable (half, at most 200k)</option>
                        <option value="same">Same or larger</option>
                        <option value="any">Any that fits the usage</option>
                    </select>
                </label>
                <label class="flex items-center gap-2 cursor-pointer py-1"><input type="checkbox" id="alt-batch" class="w-4 h-4 accent-brand-700"> Include batch (not real-time)</label>
            </div>
            <div id="alternatives" class="grid md:grid-cols-3 gap-4">
                <p class="text-gray-600 md:col-span-3 text-center py-4">Loading models...</p>
            </div>
        </div>
        
        <!-- Support CTA -->
        <div class="mt-8 text-center">
            <a href="https://buymeacoffee.com/mrunrealgit" target="_blank" rel="noopener" 
               class="inline-flex items-center gap-2 text-gray-600 hover:text-yellow-800 transition-colors group">
                <span class="text-lg group-hover:animate-bounce">☕</span>
                <span class="text-sm">Did this help? <span class="font-medium text-yellow-800">Buy me a coffee</span></span>
            </a>
        </div>
    </main>
    
    {get_footer(prices)}
    {get_scripts(prices, script)}
</body>
</html>'''


def generate_find(prices: dict) -> str:
    """Generate model finder/recommendation page."""
    return f'''<!DOCTYPE html>
<html lang="en">
<head>
    {get_common_head("find.html", "Find the Perfect LLM - Model Recommendation Engine", "Get personalized AI model recommendations based on your requirements. Filter by price, context window, and features.")}
</head>
<body class="bg-gradient-to-br from-gray-50 to-gray-100 min-h-screen">
    {get_nav("find")}
    
    <main id="main" tabindex="-1" class="outline-none max-w-6xl mx-auto px-4 py-8">
        <div class="mb-8">
            <h1 class="text-3xl font-bold text-gray-900 mb-2">🔍 Find the Perfect Model</h1>
            <p class="text-gray-600">Tell us what you need and we'll list the cheapest chat models that fit</p>
        </div>
        
        <div class="grid lg:grid-cols-3 gap-8">
            <!-- Filters -->
            <div class="lg:col-span-1">
                <div class="bg-white rounded-2xl shadow-lg p-6 lg:sticky lg:top-24">
                    <div class="flex items-center justify-between mb-6"><h2 class="text-lg font-semibold text-gray-900">I need a model that...</h2><button type="button" id="reset" class="text-sm text-brand-700 hover:underline font-medium">Reset</button></div>
                    
                    <div class="space-y-6">
                        <div>
                            <label for="max-price" class="block text-sm font-medium text-gray-700 mb-2">
                                Max Blended Price <span class="text-gray-600">($/M tokens)</span>
                            </label>
                            <input type="range" id="max-price" min="0" max="50" value="10" step="0.5"
                                   class="w-full accent-brand-700">
                            <div class="flex justify-between text-xs text-gray-600 mt-1">
                                <span>$0</span>
                                <span id="price-display" class="font-medium text-brand-700">$10</span>
                                <span>No limit</span>
                            </div>
                            <p class="text-xs text-gray-600 mt-1">3 parts input to 1 part output</p>
                            <label class="flex items-center gap-3 cursor-pointer mt-3">
                                <input type="checkbox" id="free" class="w-4 h-4 accent-brand-700">
                                <span class="text-sm text-gray-700">Include free models</span>
                            </label>
                            <label class="flex items-center gap-3 cursor-pointer mt-2">
                                <input type="checkbox" id="batch" class="w-4 h-4 accent-brand-700">
                                <span class="text-sm text-gray-700">Include batch prices (not real-time)</span>
                            </label>
                        </div>
                        
                        <div>
                            <label for="min-context" class="block text-sm font-medium text-gray-700 mb-2">Min Context Window</label>
                            <select id="min-context" class="w-full px-4 py-2 border border-gray-200 rounded-xl focus:ring-2 focus:ring-brand-500 outline-none">
                                <option value="0">Any</option>
                                <option value="8000">8k+</option>
                                <option value="32000">32k+</option>
                                <option value="64000">64k+</option>
                                <option value="128000" selected>128k+</option>
                                <option value="200000">200k+</option>
                            </select>
                        </div>
                        
                        <div>
                            <p class="text-sm font-medium text-gray-700 mb-3">Features</p>
                            <div class="space-y-2">
                                <label class="flex items-center gap-3 cursor-pointer">
                                    <input type="checkbox" id="vision" class="w-4 h-4 accent-brand-700">
                                    <span class="text-sm text-gray-700">Vision (images)</span>
                                </label>
                                <label class="flex items-center gap-3 cursor-pointer">
                                    <input type="checkbox" id="functions" class="w-4 h-4 accent-brand-700">
                                    <span class="text-sm text-gray-700">Function Calling</span>
                                </label>
                                <label class="flex items-center gap-3 cursor-pointer">
                                    <input type="checkbox" id="streaming" checked class="w-4 h-4 accent-brand-700">
                                    <span class="text-sm text-gray-700">Streaming</span>
                                </label>
                            </div>
                        </div>
                        
                        <div>
                            <p id="category-label" class="text-sm font-medium text-gray-700 mb-3">Category</p>
                            <input type="hidden" id="category" value="">
                            <div id="categories" role="group" aria-labelledby="category-label" class="flex flex-wrap gap-2">
                                <button type="button" class="cat-btn active px-3 py-1.5 text-sm rounded-lg border transition-all" data-cat="" aria-pressed="true">All</button>
                                <button type="button" class="cat-btn px-3 py-1.5 text-sm rounded-lg border transition-all" data-cat="flagship" aria-pressed="false">Flagship</button>
                                <button type="button" class="cat-btn px-3 py-1.5 text-sm rounded-lg border transition-all" data-cat="standard" aria-pressed="false">Standard</button>
                                <button type="button" class="cat-btn px-3 py-1.5 text-sm rounded-lg border transition-all" data-cat="budget" aria-pressed="false">Budget</button>
                                <button type="button" class="cat-btn px-3 py-1.5 text-sm rounded-lg border transition-all" data-cat="code" aria-pressed="false">Code</button>
                            </div>
                        </div>
                    </div>
                </div>
            </div>
            
            <!-- Results -->
            <div class="lg:col-span-2">
                <div class="flex items-center justify-between mb-4">
                    <h2 class="text-lg font-semibold text-gray-900">Cheapest Matches</h2>
                    <span id="result-count" role="status" class="text-sm text-gray-600"></span>
                </div>
                <div id="results" class="space-y-4 min-h-screen">
                    <p class="text-gray-600 text-center py-12">Loading...</p>
                </div>
                
                <div class="mt-6 text-center">
                    <button type="button" id="show-more" class="hidden bg-brand-700 text-white px-6 py-2 rounded-lg text-sm font-medium hover:bg-brand-800 transition-colors">Show more</button>
                </div>
                
                <!-- Support CTA -->
                <div class="mt-8 text-center">
                    <a href="https://buymeacoffee.com/mrunrealgit" target="_blank" rel="noopener" 
                       class="inline-flex items-center gap-2 text-gray-600 hover:text-yellow-800 transition-colors group">
                        <span class="text-lg group-hover:animate-bounce">☕</span>
                        <span class="text-sm">Found the perfect model? <span class="font-medium text-yellow-800">Buy me a coffee</span></span>
                    </a>
                </div>
            </div>
        </div>
    </main>
    
    {get_footer(prices)}
    
    {get_scripts(prices, FIND_JS)}
</body>
</html>'''


SELECT_CLASS = ("w-full px-4 py-2 border border-gray-200 rounded-xl focus:ring-2 focus:ring-brand-500 "
                "focus:border-transparent outline-none bg-white cursor-pointer")


def _render_select(control_id: str, label: str, options: list[tuple[str, str]], selected: str = "") -> str:
    """Render a labelled select."""
    options_html = "".join(
        f'<option value="{escape(value)}"{" selected" if value == selected else ""}>{escape(text)}</option>'
        for value, text in options
    )
    return f'''<div>
                    <label for="{control_id}" class="block text-sm font-medium text-gray-700 mb-2">{label}</label>
                    <select id="{control_id}" class="{SELECT_CLASS}">{options_html}</select>
                </div>'''


def _render_filter_table(filters: str, search_hint: str, noun: str, columns: list[tuple[str, str, str]]) -> str:
    """Render the filter card and the empty sortable table of a list page (see FILTER_JS)."""
    header = "".join(
        f'<th class="{"hidden sm:table-cell " if key == "hosts" else ""}py-4 px-2 sm:px-4 font-semibold" data-key="{key}" data-first="{first}"><button type="button" class="uppercase font-semibold hover:text-brand-700 text-left '
        f'sm:whitespace-nowrap disabled:pointer-events-none">{label} <span class="sort-arrow text-brand-700" aria-hidden="true"></span></button></th>'
        for key, label, first in columns
    )
    return f'''
        <div class="bg-white rounded-2xl shadow-lg p-6 mb-8">
            <div class="grid sm:grid-cols-2 lg:grid-flow-col lg:auto-cols-fr lg:grid-cols-none gap-4">
                <div>
                    <label for="search" class="block text-sm font-medium text-gray-700 mb-2">Search</label>
                    <input type="text" id="search" placeholder="{search_hint}"
                           class="w-full px-4 py-2 border border-gray-200 rounded-xl focus:ring-2 focus:ring-brand-500 focus:border-transparent outline-none">
                </div>
                {filters}
            </div>
            <div class="mt-4 flex items-center justify-between">
                <div class="text-sm text-gray-600" role="status">
                    Showing <span id="count" class="font-semibold text-brand-700">0</span> of <span id="count-total" class="font-semibold text-brand-700">0</span> {noun}
                </div>
                <button type="button" id="reset" class="text-sm text-brand-700 hover:underline font-medium">Reset Filters</button>
            </div>
        </div>
        
        <div class="bg-white rounded-2xl shadow-lg overflow-hidden">
            <div class="overflow-x-auto" tabindex="0" role="region" aria-label="Prices">
                <table class="w-full data-table">
                    <thead><tr class="text-left text-gray-600 text-xs uppercase sm:tracking-wider bg-gray-50">{header}</tr></thead>
                    <tbody id="rows"><tr><td colspan="{len(columns)}" class="h-screen align-top py-12 text-center text-gray-600">Loading...</td></tr></tbody>
                </table>
            </div>
            <div class="p-4 text-center">
                <button type="button" id="show-more" class="hidden bg-brand-700 text-white px-6 py-2 rounded-lg text-sm font-medium hover:bg-brand-800 transition-colors">Show more</button>
            </div>
        </div>'''


def generate_hosts(prices: dict) -> str:
    """Generate the page that compares hosts of the same model."""
    table = _render_filter_table(
        _render_select("sort", "Sort By", [
            ("spread_desc", "Largest price difference"), ("spread_asc", "Smallest price difference"),
            ("hosts_desc", "Most hosts"), ("hosts_asc", "Fewest hosts"),
            ("low_asc", "Lowest price: low to high"), ("low_desc", "Lowest price: high to low"),
            ("high_asc", "Highest price: low to high"), ("high_desc", "Highest price: high to low"),
            ("name_asc", "Name: A-Z"), ("name_desc", "Name: Z-A"),
        ], "spread_desc"),
        "Search models or hosts...", "models",
        [("name", "Model", "asc"), ("spread", "Difference", "desc"), ("low", "Lowest", "asc"),
         ("high", "Highest", "desc"), ("hosts", "Hosts", "desc")],
    )
    return f'''<!DOCTYPE html>
<html lang="en">
<head>
    {get_common_head("hosts.html", "Same LLM, Different Price - Compare Hosts", "The same AI model often costs several times more at one provider than at another. See the lowest and highest price of each model.")}
</head>
<body class="bg-gradient-to-br from-gray-50 to-gray-100 min-h-screen">
    {get_nav("hosts")}
    
    <main id="main" tabindex="-1" class="outline-none max-w-6xl mx-auto px-4 py-8">
        <div class="mb-8">
            <h1 class="text-3xl font-bold text-gray-900 mb-2">🏷️ Same Model, Different Price</h1>
            <p class="text-gray-600">What each provider charges for the same chat model. Pick a model to see every host at your own usage.</p>
        </div>
        {table}
        <div class="mt-6 text-sm text-gray-600 space-y-2 max-w-3xl">
            <p>Prices are blended: 3 parts input to 1 part output, in $ per million tokens, using the cheapest listing of each host. Speed, context window and quantisation can differ between hosts.</p>
            <p>Models are matched by name, including version, size and date. Names that could mean two models are left out. Prices more than 5 times away from the other hosts are left out too, because they are often outdated. Check with the provider before you switch.</p>
        </div>
    </main>
    
    {get_footer(prices)}
    {get_scripts(prices, HOSTS_PAGE_JS)}
</body>
</html>'''


# Units of data/current/media.json, as in "per image"
UNIT_LABELS = {"character_million": "1M characters"}


def generate_media(prices: dict, media_data: dict) -> str:
    """Generate the page with image, video and audio prices per unit."""
    rows = [dict(zip(media_data["fields"], row)) for row in media_data["models"]]
    types = Counter(row["type"] for row in rows)
    measures = Counter(f"{unit}|{side}" for row in rows for unit, side, _, _ in row["prices"])
    default_measure = measures.most_common(1)[0][0] if measures else ""
    
    def measure_label(measure: str) -> str:
        unit, side = measure.split("|")
        return f"Per {UNIT_LABELS.get(unit, unit.replace('_', ' '))}{' of input' if side == 'input' else ''}"
    
    table = _render_filter_table(
        _render_select("modelType", "Type", [("", "All Types")] + [
            (t, f"{TYPE_LABELS.get(t, t.replace('_', ' ').capitalize())} ({n:,})") for t, n in types.most_common()])
        + _render_select("measure", "Price Unit", [
            (m, f"{measure_label(m)} ({n:,})") for m, n in measures.most_common()] + [("", "All units (no price order)")], default_measure)
        + _render_select("provider", "Provider", [("", "All Providers")] + [(p, p) for p in sorted({row["provider"] for row in rows})])
        + _render_select("sort", "Sort By", [
            ("price_asc", "Price: low to high"), ("price_desc", "Price: high to low"), ("name_asc", "Name: A-Z"),
            ("name_desc", "Name: Z-A"), ("provider_asc", "Provider: A-Z"), ("provider_desc", "Provider: Z-A"),
            ("type_asc", "Type: A-Z"), ("type_desc", "Type: Z-A"), ("variant_asc", "Variant: A-Z"), ("variant_desc", "Variant: Z-A"),
        ], "price_asc"),
        "Search models...", "prices",
        [("name", "Model", "asc"), ("price", "Price", "asc"), ("variant", "Variant", "asc"), ("provider", "Provider", "asc"), ("type", "Type", "asc")],
    )
    script = MEDIA_JS.replace("__DEFAULT_MEASURE__", js_literal(default_measure)).replace("__UNITS__", js_literal(UNIT_LABELS))
    return f'''<!DOCTYPE html>
<html lang="en">
<head>
    {get_common_head("media.html", "Image, Video and Audio Model Prices", f"Prices of {len(rows):,} image, video and audio AI models per image, second, minute or character.")}
</head>
<body class="bg-gradient-to-br from-gray-50 to-gray-100 min-h-screen">
    {get_nav("media")}
    
    <main id="main" tabindex="-1" class="outline-none max-w-7xl mx-auto px-4 py-8">
        <div class="mb-8">
            <h1 class="text-3xl font-bold text-gray-900 mb-2">🎨 Image, Video and Audio Prices</h1>
            <p class="text-gray-600">{len(rows):,} models that charge per image, second, page or other unit instead of per token</p>
        </div>
        {table}
        <p class="mt-6 text-sm text-gray-600 max-w-3xl">Prices are in US dollars. Prices in different units cannot be compared, so a price order needs one unit. Resolution and quality also change the price: see the variant. Models with a price per token are on <a href="compare.html?type=all" class="text-brand-700 hover:underline">Compare</a>.</p>
    </main>
    
    {get_footer(prices)}
    {get_scripts(prices, script)}
</body>
</html>'''


def generate_changelog(prices: dict, changelogs: list[dict]) -> str:
    """Generate changelog page: recent days as HTML, older days on demand."""
    names = change_names(prices, changelogs)
    totals = {"price_decrease": 0, "price_increase": 0, "new_model": 0, "removed_model": 0, "other": 0}
    for day in changelogs:
        for change in day["changes"]:
            totals[change_kind(change)] += 1
    
    recent, older = split_recent(changelogs)
    timeline_html = "".join(_render_day(day, names) for day in recent) or _render_no_changes()
    older_html = ""
    if older:
        older_html = f'''
        <div id="older-days"></div>
        <div class="text-center">
            <p id="older-status" class="text-sm text-gray-600 mb-3" role="status">{len(older):,} older days with changes, back to {_format_date(older[-1]["date"])}</p>
            <button type="button" id="load-older" class="bg-brand-700 text-white px-6 py-3 rounded-xl font-semibold hover:bg-brand-800 transition-colors">Load older days</button>
        </div>'''
    days = [day["date"] for day in changelogs if day["changes"]]
    day_range = f' min="{days[-1]}" max="{days[0]}"' if days else ""
    script = (
        CHANGELOG_JS
        .replace("__GROUP_LIMIT__", str(CHANGELOG_GROUP_LIMIT))
        .replace("__OLDEST_SHOWN__", js_literal(recent[-1]["date"] if recent else "9999"))
    )
    
    return f'''<!DOCTYPE html>
<html lang="en">
<head>
    {get_common_head("changelog.html", "LLM Price Changes - Track AI Model Pricing History", "Track all LLM price changes in real-time. See price drops, increases, and new models as they happen.")}
</head>
<body class="bg-gradient-to-br from-gray-50 to-gray-100 min-h-screen">
    {get_nav("changelog")}
    
    <main id="main" tabindex="-1" class="outline-none max-w-4xl mx-auto px-4 py-8">
        <div class="text-center mb-10">
            <h1 class="text-4xl font-bold text-gray-900 mb-3">📈 Price Changelog</h1>
            <p class="text-lg text-gray-600 max-w-2xl mx-auto">Track every LLM pricing change as it happens. Never miss a price drop again.</p>
        </div>
        
        <!-- All-Time Summary Stats -->
        <div class="grid grid-cols-2 md:grid-cols-4 gap-4 mb-10">
            <div class="bg-white rounded-xl shadow-lg border border-green-100 p-5 text-center transform hover:scale-105 transition-transform">
                <div class="text-3xl font-bold text-green-600">{totals["price_decrease"]:,}</div>
                <div class="text-sm text-gray-600 font-medium">Price Drops</div>
                <div class="text-xs text-green-700 mt-1">💰 Savings!</div>
            </div>
            <div class="bg-white rounded-xl shadow-lg border border-red-100 p-5 text-center transform hover:scale-105 transition-transform">
                <div class="text-3xl font-bold text-red-600">{totals["price_increase"]:,}</div>
                <div class="text-sm text-gray-600 font-medium">Price Increases</div>
                <div class="text-xs text-red-700 mt-1">📈 Watch out</div>
            </div>
            <div class="bg-white rounded-xl shadow-lg border border-blue-100 p-5 text-center transform hover:scale-105 transition-transform">
                <div class="text-3xl font-bold text-blue-600">{totals["new_model"]:,}</div>
                <div class="text-sm text-gray-600 font-medium">New Models</div>
                <div class="text-xs text-blue-700 mt-1">🆕 Fresh arrivals</div>
            </div>
            <div class="bg-white rounded-xl shadow-lg border border-gray-200 p-5 text-center transform hover:scale-105 transition-transform">
                <div class="text-3xl font-bold text-gray-600">{totals["removed_model"]:,}</div>
                <div class="text-sm text-gray-600 font-medium">Discontinued</div>
                <div class="text-xs text-gray-600 mt-1">👋 Goodbye</div>
            </div>
        </div>
        
        <!-- Subscribe CTA (prominent) -->
        <div class="mb-10 bg-gradient-to-r from-brand-500 via-cyan-500 to-teal-400 rounded-2xl p-6 md:p-8 text-white shadow-xl">
            <div class="flex flex-col md:flex-row items-center justify-between gap-4">
                <div>
                    <h2 class="text-xl md:text-2xl font-bold mb-1">🔔 Never Miss a Price Drop</h2>
                    <p class="text-white/90 text-sm md:text-base">Join our Discord to get instant alerts when prices change</p>
                </div>
                <a href="https://discord.gg/AZUajwQuvA" target="_blank" rel="noopener" 
                   class="whitespace-nowrap bg-white text-brand-700 px-6 py-3 rounded-xl font-semibold hover:bg-gray-100 transition-all hover:shadow-lg">
                    💬 Join Discord →
                </a>
            </div>
        </div>
        
        <!-- Find a day or a model -->
        <div class="mb-8 bg-white rounded-2xl shadow-lg p-4 sm:p-6">
            <div class="grid sm:grid-cols-2 gap-4">
                <form id="model-form">
                    <label for="model" class="block text-sm font-medium text-gray-700 mb-2">Changes of a model or provider</label>
                    <div class="flex gap-2"><input type="text" id="model" placeholder="e.g. claude opus" class="min-w-0 flex-1 px-4 py-2 border border-gray-200 rounded-xl focus:ring-2 focus:ring-brand-500 outline-none"><button type="submit" class="bg-brand-700 text-white px-4 py-2 rounded-lg text-sm font-medium hover:bg-brand-800">Find</button></div>
                </form>
                <form id="day-form">
                    <label for="day" class="block text-sm font-medium text-gray-700 mb-2">Changes of one day</label>
                    <div class="flex gap-2"><input type="date" id="day"{day_range} class="min-w-0 flex-1 px-4 py-2 border border-gray-200 rounded-xl bg-white focus:ring-2 focus:ring-brand-500 outline-none"><button type="submit" class="bg-brand-700 text-white px-4 py-2 rounded-lg text-sm font-medium hover:bg-brand-800">Show</button></div>
                </form>
            </div>
            <p id="picked-note" role="status" class="hidden mt-4 text-sm text-gray-700"></p>
            <button type="button" id="show-all-days" class="hidden mt-2 text-sm font-medium text-brand-700 underline">Show all days</button>
        </div>
        <div id="picked"></div>
        
        <!-- Timeline -->
        <div id="timeline">
            {timeline_html}{older_html}
        </div>
    </main>
    
    {get_footer(prices)}
    {get_scripts(prices, script)}
</body>
</html>'''


def split_recent(changelogs: list[dict]) -> tuple[list[dict], list[dict]]:
    """Split the days that have changes into the most recent CHANGELOG_DAYS and the rest."""
    if not changelogs:
        return [], []
    newest = datetime.strptime(changelogs[0]["date"], "%Y-%m-%d")
    cutoff = (newest - timedelta(days=CHANGELOG_DAYS)).strftime("%Y-%m-%d")
    days = [d for d in changelogs if d["changes"]]
    return [d for d in days if d["date"] > cutoff], [d for d in days if d["date"] <= cutoff]


def change_names(prices: dict, changelogs: list[dict]) -> dict[str, list[str]]:
    """Map model id to [display name, provider] for changed models that still exist."""
    models = prices.get("models", {})
    ids = {c.get("model_id") for day in changelogs for c in day["changes"]}
    return {
        model_id: [m.get("display_name") or model_id, m.get("provider") or ""]
        for model_id, m in models.items() if model_id in ids
    }


def build_archive(prices: dict, changelogs: list[dict]) -> dict:
    """Build changelog-archive.json. A change is [kind, model_id, field, old, new, percent]."""
    def pack(value: Any) -> Any:
        return [clean_price(value.get(f)) for f in PRICE_FIELDS] if isinstance(value, dict) else value
    
    return {
        "names": change_names(prices, changelogs),
        "days": [
            [day["date"], [
                [change_kind(c), c.get("model_id") or "Unknown", c.get("field") or "",
                 pack(c.get("old_value")), pack(c.get("new_value")), c.get("percent_change")]
                for c in day["changes"]
            ]]
            for day in changelogs if day["changes"]
        ],
    }


# The functions below have a twin in CHANGELOG_JS that renders older days from
# changelog-archive.json. tests/test_site.py checks that both give the same HTML.

CHANGE_GROUPS = [
    ("price_decrease", "📉 Price Drops", "green", "drops"),
    ("price_increase", "📈 Price Increases", "red", "increases"),
    ("new_model", "🆕 New Models", "blue", "new"),
    ("removed_model", "❌ Discontinued", "gray", "removed"),
    ("other", "🔄 Other Changes", "amber", "other"),
]


def _format_date(date: str) -> str:
    """2026-01-05 -> January 5, 2026"""
    d = datetime.strptime(date, "%Y-%m-%d")
    return f"{d:%B} {d.day}, {d.year}"


def _format_percent(pct: float) -> str:
    """Format the size of a change, without its sign."""
    pct = abs(pct)
    return f"{int(pct + 0.5):,}%" if pct >= 10 else f"{int(pct * 10 + 0.5) / 10:.1f}%"


def _field_label(field: str | None) -> str:
    """input_per_million -> Input"""
    return (field or "").replace("_per_million", "").replace("_", " ").capitalize()


def _render_day(day: dict, names: dict) -> str:
    """Render one day of the timeline."""
    d = datetime.strptime(day["date"], "%Y-%m-%d")
    counts_html = groups_html = ""
    for kind, title, color, noun in CHANGE_GROUPS:
        changes = [c for c in day["changes"] if change_kind(c) == kind]
        if not changes:
            continue
        counts_html += f'<span class="flex items-center gap-1 text-{color}-700"><span class="w-2 h-2 bg-{color}-500 rounded-full"></span>{len(changes)} {noun}</span>'
        rows = "".join(_render_change(c, names) for c in changes[:CHANGELOG_GROUP_LIMIT])
        more = ""
        if len(changes) > CHANGELOG_GROUP_LIMIT:
            more = f'<button type="button" data-show-all="{day["date"]}|{kind}" class="mt-3 text-sm font-medium text-brand-700 hover:underline">Show all {len(changes)}</button>'
        groups_html += f'<div><h3 class="text-sm font-semibold text-{color}-700 mb-3">{title}</h3><div class="space-y-2">{rows}</div>{more}</div>'
    return f'''<div id="{day["date"]}" class="timeline-item relative pl-14 sm:pl-16 pb-10 scroll-mt-20">
<div class="absolute left-0 top-0 w-12 h-12 bg-gradient-to-br from-brand-500 to-cyan-400 rounded-xl flex items-center justify-center shadow-lg" aria-hidden="true"><span class="text-white font-bold text-sm">{d.day}</span></div>
<div class="bg-white rounded-2xl shadow-lg overflow-hidden border border-gray-100">
<div class="px-4 sm:px-6 py-4 bg-gradient-to-r from-gray-50 to-white border-b border-gray-100 flex flex-wrap items-center justify-between gap-2">
<div><h2 class="text-lg font-bold text-gray-900"><a href="#{day["date"]}" class="hover:underline">{_format_date(day["date"])}</a></h2><p class="text-sm text-gray-600">{d:%A}</p></div>
<div class="flex flex-wrap items-center gap-3 text-sm">{counts_html}</div>
</div>
<div class="p-4 sm:p-6 space-y-6">{groups_html}</div>
</div>
</div>
'''


def _render_change(change: dict, names: dict) -> str:
    """Render one change."""
    model_id = change.get("model_id") or "Unknown"
    name, provider = names.get(model_id, (model_id, ""))
    kind, field = change_kind(change), change.get("field") or ""
    old, new, pct = change.get("old_value"), change.get("new_value"), change.get("percent_change")
    label = escape(_field_label(field))
    bg, name_class = "bg-gray-100", "text-gray-900"
    
    if kind in ("price_decrease", "price_increase"):
        color, sign = ("green", "-") if kind == "price_decrease" else ("red", "+")
        bg = f"bg-{color}-50"
        pct_text = f"{sign}{_format_percent(pct)} " if pct else ""
        detail = (f'<div class="text-sm"><span class="text-gray-600 line-through">{format_price(old)}</span> → <span class="text-{color}-700 font-bold">{format_price(new)}</span></div>'
                  f'<div class="text-xs text-{color}-700 font-medium">{pct_text}{label}</div>')
    elif kind == "new_model":
        bg = "bg-blue-50"
        values = new if isinstance(new, dict) else {}
        shown = " / ".join(format_price(values.get(f)) for f in PRICE_FIELDS)
        detail = f'<div class="text-sm text-blue-700 font-medium">{shown}</div><div class="text-xs text-gray-600">input / output per M</div>'
    elif kind == "removed_model":
        name_class = "text-gray-600 line-through"
        detail = '<div class="text-gray-600 text-sm">Discontinued</div>'
    else:
        bg = "bg-amber-50"
        if field in PRICE_FIELDS:
            old_text, new_text = format_price(old), format_price(new)
        else:
            old_text, new_text = (
                f"{v:,}" if isinstance(v, int) else escape(str(v)) if v is not None else "unknown" for v in (old, new)
            )
        detail = f'<div class="text-sm text-gray-700">{old_text} → {new_text}</div><div class="text-xs text-gray-600">{label}</div>'
    
    return (f'<div class="flex items-center justify-between gap-3 py-2 px-3 {bg} rounded-lg"><div class="min-w-0 break-words">'
            f'<span class="font-medium {name_class}" title="{escape(model_id)}">{escape(name)}</span> '
            f'<span class="text-gray-600 text-sm ml-1">{escape(provider)}</span></div>'
            f'<div class="text-right shrink-0">{detail}</div></div>')


def _render_no_changes() -> str:
    """Render empty state for no changes."""
    return '''
    <div class="p-12 text-center">
        <span class="text-5xl block mb-4">✨</span>
        <h2 class="text-xl font-semibold text-gray-900 mb-2">No Recent Changes</h2>
        <p class="text-gray-600">Prices have been stable. Check back later!</p>
    </div>'''


JS_EXAMPLE = f'''const res = await fetch("{RAW_URL}current/prices.json");
const data = await res.json();

// Cheapest paid chat model, at 3 input tokens per output token
const blended = m => (3 * m.pricing.input_per_million + m.pricing.output_per_million) / 4;
const cheapest = Object.values(data.models)
  .filter(m => m.model_type === "chat" && m.price_status === "priced")
  .sort((a, b) => blended(a) - blended(b))[0];

console.log(cheapest.display_name, cheapest.pricing);'''

PYTHON_EXAMPLE = f'''import requests

data = requests.get("{RAW_URL}current/prices.json", timeout=30).json()

# All OpenAI models with a fixed price
for model in data["models"].values():
    price = model["pricing"]["input_per_million"]
    if model["provider"] == "openai" and price is not None:
        print(f"{{model['display_name']}}: ${{price}}/M input tokens")'''

CURL_EXAMPLE = f"curl -s {RAW_URL}current/prices.json | jq '.metadata'"

ENDPOINTS = [
    ("Current Prices", f"{RAW_URL}current/prices.json",
     "Normalized pricing for every model. The fields are described below."),
    ("Image, Video and Audio Prices", f"{RAW_URL}current/media.json",
     "Models that charge per image, second, page or other unit and are not in <code>prices.json</code>. The fields are described below."),
    ("Changes per Day", f"{RAW_URL}changelog/YYYY-MM-DD.json",
     "Everything that changed on one day, compared with the last snapshot of an earlier day "
     "(<code>compared_to</code>). It is recomputed on each update during the day. Use this for a record of changes."),
    ("Changes of the Latest Update", f"{RAW_URL}changelog/latest.json",
     "Only what the most recent update with changes found, compared with the update before it. "
     "Use this for alerts. It is not a summary of the day."),
    ("Price History per Model", f"{BASE_URL}data/history.json",
     "The dates on which each current model changed price, as <code>[date, price]</code> points. The first point is "
     "the price when tracking began. <code>partial</code> marks models with changes that were not recorded."),
    ("Daily Snapshots", f"{RAW_URL}history/YYYY/MM/DD.json",
     "The full price data as it was on one day, in the format of that time."),
]

SCHEMA_FIELDS = [
    ("pricing.input_per_million, pricing.output_per_million", "number or null",
     "US dollars per million tokens. null when the price varies per request, for example with routers."),
    ("pricing.cache_read_per_million, pricing.cache_write_per_million", "number or null",
     "Price of reading and writing cached input. null when unknown."),
    ("pricing.tiered", "boolean", "true when the price is higher above some prompt length. The listed price is the base price."),
    ("pricing.tiers", "list", "The long-prompt prices: above_tokens, input_per_million, output_per_million and "
     "cache_read_per_million. They apply to the whole request."),
    ("pricing.time_varying", "boolean, may be absent", "true when the price depends on the time of day. The listed price is the peak price."),
    ("price_status", "string", "priced, free (both prices are 0) or variable (prices are null)."),
    ("model_type", "string", "chat, embedding, image_generation, audio, rerank, video, realtime and others."),
    ("category", "string", "embedding, code, or a price tier by blended price (3 parts input to 1 part output): "
     "flagship above $5, standard above $0.75, budget below."),
    ("context_window, max_output_tokens", "number", "Token limits. 0 when unknown."),
    ("supports_vision, supports_function_calling", "boolean", "Capabilities reported by the source."),
    ("supports_streaming", "boolean", "Assumed true for every model; the sources do not report it."),
    ("deprecation_date", "string or null", "The date (YYYY-MM-DD) on which the provider shuts the model down. null when unknown."),
    ("sources", "object", "Where the price came from: openrouter, litellm or both."),
]

MEDIA_FIELDS = [
    ("prices", "list", "One entry per price. Compare prices only when unit and side are the same."),
    ("prices[].unit", "string", "What one price buys: image, second, minute, character_million (1 million characters), megapixel, page, query and others."),
    ("prices[].side", "string", "input or output: whether you pay for what you send or for what the model makes."),
    ("prices[].price", "number", "US dollars per unit."),
    ("prices[].variant", "string or null", "The resolution, quality or other setting the price is for."),
    ("model_type, deprecation_date", "string, string or null", "As in prices.json."),
]

CHANGE_FIELDS = [
    ("change_type", "string", "price_increase, price_decrease, new_model, removed_model, context_change or "
     "pricing_change (a price became or stopped being variable or dependent on the time of day)."),
    ("field, old_value, new_value", "string, any, any", "What changed. For new and removed models the value is an object with both prices."),
    ("percent_change", "number or null", "null when the old price was 0 or either side is variable."),
]


def _render_fields(label: str, fields: list[tuple[str, str, str]]) -> str:
    """Render a table that documents JSON fields."""
    rows = "".join(
        f'<tr class="border-t border-gray-100 align-top"><td class="py-2 pr-4 font-mono text-xs text-gray-900">{escape(name).replace(", ", ",<br>")}</td>'
        f'<td class="py-2 pr-4 text-gray-600">{escape(kind)}</td><td class="py-2 text-gray-600">{escape(text)}</td></tr>'
        for name, kind, text in fields
    )
    return f'''<div class="overflow-x-auto" tabindex="0" role="region" aria-label="{label}"><table class="w-full text-sm text-left">
                <thead><tr class="text-gray-600"><th class="py-2 pr-4 font-medium">Field</th><th class="py-2 pr-4 font-medium">Type</th><th class="py-2 font-medium">Meaning</th></tr></thead>
                <tbody>{rows}</tbody>
            </table></div>'''


API_JS = r'''
        document.addEventListener('click', async e => {
            const button = e.target.closest('.copy-btn');
            if (!button) return;
            try {
                await navigator.clipboard.writeText(button.closest('.example').querySelector('code').textContent);
                button.textContent = 'Copied';
            } catch (error) {
                button.textContent = 'Copy failed';
            }
            setTimeout(() => { button.textContent = 'Copy'; }, 2000);
        });
'''


def generate_api(prices: dict) -> str:
    """Generate API documentation page."""
    endpoints_html = "".join(f'''
            <div class="bg-white rounded-2xl shadow-lg p-6">
                <h2 class="text-lg font-semibold text-gray-900 mb-2">{title}</h2>
                <code tabindex="0" class="block bg-gray-900 text-green-400 p-4 rounded-xl text-sm mb-4 overflow-x-auto whitespace-nowrap">GET {url}</code>
                <p class="text-gray-600 text-sm">{text}</p>
            </div>''' for title, url, text in ENDPOINTS)
    examples_html = "".join(f'''
                <div class="example">
                    <div class="flex items-center justify-between mb-2">
                        <h3 class="font-medium text-gray-900">{title}</h3>
                        <button type="button" class="copy-btn text-sm text-brand-700 font-medium hover:underline" aria-label="Copy the {title} example">Copy</button>
                    </div>
                    <pre tabindex="0" class="bg-gray-900 text-gray-100 p-4 rounded-xl text-sm overflow-x-auto"><code>{escape(code)}</code></pre>
                </div>''' for title, code in [("JavaScript", JS_EXAMPLE), ("Python", PYTHON_EXAMPLE), ("cURL", CURL_EXAMPLE)])
    
    return f'''<!DOCTYPE html>
<html lang="en">
<head>
    {get_common_head("api.html", "LLM Price Data - Free JSON Access", "Free access to LLM pricing data as JSON. No authentication required. Updated every 6 hours.")}
</head>
<body class="bg-gradient-to-br from-gray-50 to-gray-100 min-h-screen">
    {get_nav("api")}
    
    <main id="main" tabindex="-1" class="outline-none max-w-4xl mx-auto px-4 py-8">
        <div class="mb-8">
            <h1 class="text-3xl font-bold text-gray-900 mb-2">📁 Raw Data Access</h1>
            <p class="text-gray-600">Access LLM pricing data as JSON for your own projects</p>
        </div>
        
        <!-- Overview -->
        <div class="bg-white rounded-2xl shadow-lg p-6 mb-8">
            <h2 class="text-lg font-semibold text-gray-900 mb-4">Overview</h2>
            <p class="text-gray-600 mb-4">
                All pricing data is available as static JSON files hosted on GitHub. No authentication required. 
                Data is updated automatically every 6 hours.
            </p>
            <div class="bg-amber-50 border border-amber-200 rounded-xl p-4">
                <div class="flex items-start gap-3">
                    <span class="text-amber-500">⚠️</span>
                    <div>
                        <p class="font-medium text-amber-800">Fair Use Policy</p>
                        <p class="text-sm text-amber-700">Please cache responses on your end. The data only updates every 6 hours. Check <code>generated_at</code> to see how old it is.</p>
                    </div>
                </div>
            </div>
        </div>
        
        <!-- Endpoints -->
        <div class="space-y-6">{endpoints_html}
        </div>
        
        <!-- Schema -->
        <div class="bg-white rounded-2xl shadow-lg p-6 mt-8">
            <h2 class="text-lg font-semibold text-gray-900 mb-2">Model Fields</h2>
            <p class="text-gray-600 text-sm mb-4">In <code>prices.json</code>, <code>models</code> maps each model id to an object with <code>display_name</code>, <code>provider</code> and these fields.</p>
            {_render_fields('Model fields', SCHEMA_FIELDS)}
            <h2 class="text-lg font-semibold text-gray-900 mt-8 mb-2">Media Fields</h2>
            <p class="text-gray-600 text-sm mb-4">In <code>media.json</code>, <code>models</code> maps each model id to an object with <code>display_name</code>, <code>provider</code> and these fields.</p>
            {_render_fields('Media fields', MEDIA_FIELDS)}
            <h2 class="text-lg font-semibold text-gray-900 mt-8 mb-2">Change Fields</h2>
            <p class="text-gray-600 text-sm mb-4">Each entry of <code>changes</code> in a changelog file. Older files can contain negative prices: read those as variable.</p>
            {_render_fields('Change fields', CHANGE_FIELDS)}
        </div>
        
        <!-- Code Examples -->
        <div class="bg-white rounded-2xl shadow-lg p-6 mt-8">
            <h2 class="text-lg font-semibold text-gray-900 mb-4">Code Examples</h2>
            <div class="space-y-6">{examples_html}
            </div>
        </div>
        
        <!-- Data Sources -->
        <div class="bg-white rounded-2xl shadow-lg p-6 mt-8">
            <h2 class="text-lg font-semibold text-gray-900 mb-4">Data Sources</h2>
            <ul class="space-y-2">
                <li class="flex items-center gap-2">
                    <span class="w-2 h-2 bg-brand-500 rounded-full"></span>
                    <a href="https://openrouter.ai/api/v1/models" target="_blank" class="text-brand-700 hover:underline">OpenRouter API</a>
                </li>
                <li class="flex items-center gap-2">
                    <span class="w-2 h-2 bg-cyan-500 rounded-full"></span>
                    <a href="https://github.com/BerriAI/litellm" target="_blank" class="text-brand-700 hover:underline">LiteLLM Model Prices</a>
                </li>
            </ul>
        </div>
    </main>
    
    {get_footer(prices)}
    {get_scripts(prices, API_JS)}
</body>
</html>'''


def generate_sitemap(prices: dict) -> str:
    """Generate sitemap.xml."""
    updated = parse_time(prices.get("generated_at"))
    lastmod = f"<lastmod>{updated:%Y-%m-%d}</lastmod>" if updated else ""
    urls = "".join(f"  <url><loc>{_page_url(page)}</loc>{lastmod}</url>\n" for page in PAGES)
    return f'<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n{urls}</urlset>\n'


def main() -> None:
    """Generate all website pages."""
    print("=" * 60)
    print("LLM Price Tracker - Site Generator")
    print("=" * 60)
    
    # Load data
    prices = load_json(CURRENT_DIR / "prices.json")
    media_data = build_media_data(load_json(CURRENT_DIR / "media.json"))
    changelog = load_json(CHANGELOG_DIR / "latest.json")
    changelogs = load_changelogs()
    history = build_history(changelogs, prices)
    
    print(f"✓ Loaded {len(prices.get('models', {}))} models, {len(media_data['models'])} media models, {len(changelogs)} days of changes")
    
    # Data files for client-side access
    data_dir = WEBSITE_DIR / "data"
    if prices:
        save_file(data_dir / "prices.json", compact_json(prices))
    if changelog:
        save_file(data_dir / "changelog.json", compact_json(changelog))
    save_file(data_dir / "models.json", compact_json(build_models_data(prices)))
    save_file(data_dir / "media.json", compact_json(media_data))
    save_file(data_dir / "history.json", compact_json(history))
    save_file(data_dir / "changelog-archive.json", compact_json(build_archive(prices, changelogs)))
    
    # Styles and icons
    WEBSITE_DIR.mkdir(parents=True, exist_ok=True)
    shutil.copy(SITE_CSS, WEBSITE_DIR / "site.css")
    (WEBSITE_DIR / "images").mkdir(exist_ok=True)
    for name in IMAGES:
        if (PROJECT_ROOT / "images" / name).exists():
            shutil.copy(PROJECT_ROOT / "images" / name, WEBSITE_DIR / "images" / name)
    print("✓ Copied site.css and icons")
    
    # Generate all pages
    print("\n🔨 Generating pages...")
    save_file(WEBSITE_DIR / "index.html", generate_index(prices, changelog))
    save_file(WEBSITE_DIR / "compare.html", generate_compare(prices))
    save_file(WEBSITE_DIR / "calculator.html", generate_calculator(prices, pick_default_model(prices, history)))
    save_file(WEBSITE_DIR / "hosts.html", generate_hosts(prices))
    save_file(WEBSITE_DIR / "find.html", generate_find(prices))
    save_file(WEBSITE_DIR / "media.html", generate_media(prices, media_data))
    save_file(WEBSITE_DIR / "changelog.html", generate_changelog(prices, changelogs))
    save_file(WEBSITE_DIR / "api.html", generate_api(prices))
    save_file(WEBSITE_DIR / "sitemap.xml", generate_sitemap(prices))
    save_file(WEBSITE_DIR / "robots.txt", f"User-agent: *\nAllow: /\n\nSitemap: {BASE_URL}sitemap.xml\n")
    
    print(f"\n✅ Site generation completed! {len(PAGES)} pages generated.")


if __name__ == "__main__":
    main()
