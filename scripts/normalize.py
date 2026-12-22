"""
LLM Price Tracker - Normalizer Module

Purpose: Merge data from OpenRouter and LiteLLM into a unified pricing schema.

Input:
- data/current/openrouter.json
- data/current/litellm.json
- data/affiliates.json

Output:
- data/current/prices.json (unified schema)
"""

import json
import re
from pathlib import Path
from datetime import datetime, timezone
from typing import Any, Optional
from pydantic import BaseModel, Field


# Paths
PROJECT_ROOT = Path(__file__).parent.parent
DATA_DIR = PROJECT_ROOT / "data"
CURRENT_DIR = DATA_DIR / "current"

# Model names that give away the type when the source does not
IMAGE_NAME_PATTERNS = (
    "stable-diffusion", "sdxl", "flux", "dall-e", "midjourney",
    "playground-v2", "ssd-1b", "japanese-stable"
)

# "code" as a word of the model name (kimi-k2.7-code, code-llama, coding-glm),
# or a known code model family. Not "decoder", "barcode" or "encoder".
CODE_NAME_PATTERN = re.compile(
    r"(?<![a-z])(code|coder|coding|codex|codestral|codellama|codegemma|starcoder|stablecode)(?![a-z])"
)

# LiteLLM long-context prices, e.g. input_cost_per_token_above_200k_tokens
LITELLM_TIER_PATTERN = re.compile(r"(input_cost_per_token|output_cost_per_token|cache_read_input_token_cost)_above_(\d+)k_tokens")


class PriceTier(BaseModel):
    """Prices that apply to a whole request once its prompt is this long."""
    above_tokens: int
    input_per_million: float
    output_per_million: float
    cache_read_per_million: Optional[float] = None


class PricingInfo(BaseModel):
    """Pricing information for a model."""
    input_per_million: Optional[float] = Field(description="Cost per million input tokens in USD, null if variable")
    output_per_million: Optional[float] = Field(description="Cost per million output tokens in USD, null if variable")
    cache_read_per_million: Optional[float] = Field(default=None, description="Null if unknown")
    cache_write_per_million: Optional[float] = Field(default=None, description="Null if unknown")
    tiered: bool = Field(default=False, description="True if long prompts cost more")
    tiers: list[PriceTier] = Field(default_factory=list, description="Long-prompt prices, shortest prompt first")
    time_varying: bool = Field(default=False, description="True if the price depends on the time of day; the peak price is listed")
    currency: str = Field(default="USD")


class SourceInfo(BaseModel):
    """Price information from a specific source."""
    price_input: Optional[float] = Field(description="Input price per million tokens")
    price_output: Optional[float] = Field(description="Output price per million tokens")
    last_updated: str = Field(description="ISO timestamp of when this was fetched")


class ModelInfo(BaseModel):
    """Complete information about a model."""
    provider: str = Field(description="Provider name (e.g., 'openai', 'anthropic')")
    model_id: str = Field(description="Model identifier")
    display_name: str = Field(description="Human-readable model name")
    pricing: PricingInfo
    price_status: str = Field(default="priced", description="priced, free or variable")
    context_window: int = Field(default=0, description="Maximum context window size")
    max_output_tokens: int = Field(default=0, description="Maximum output tokens")
    model_type: str = Field(default="chat", description="Model type: chat, image_generation, embedding, audio, etc.")
    supports_vision: bool = Field(default=False)
    supports_function_calling: bool = Field(default=False)
    supports_streaming: bool = Field(default=True)
    category: str = Field(default="general", description="Model category")
    sources: dict[str, SourceInfo] = Field(default_factory=dict)
    affiliate_links: dict[str, str] = Field(default_factory=dict)


class ProviderInfo(BaseModel):
    """Information about a provider."""
    name: str
    website: str
    pricing_page: str
    affiliate_link: str


class PricesSchema(BaseModel):
    """Root schema for prices.json."""
    generated_at: str
    models: dict[str, ModelInfo]
    providers: dict[str, ProviderInfo]
    metadata: dict[str, Any]


def load_json(filepath: Path) -> dict[str, Any]:
    """
    Load a JSON file and return its contents.
    
    Args:
        filepath: Path to the JSON file
        
    Returns:
        dict: Parsed JSON data
        
    Raises:
        FileNotFoundError: If the file doesn't exist
        ValueError: If the file contains invalid JSON
    """
    if not filepath.exists():
        raise FileNotFoundError(f"File not found: {filepath}")
    
    try:
        with open(filepath, "r", encoding="utf-8") as f:
            return json.load(f)
    except json.JSONDecodeError as e:
        raise ValueError(f"Invalid JSON in {filepath}: {e}") from e


def save_json(filepath: Path, data: Any) -> None:
    """Save data to a JSON file with pretty formatting."""
    tmp_path = filepath.with_name(filepath.name + ".tmp")
    try:
        with open(tmp_path, "w", encoding="utf-8", newline="\n") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        tmp_path.replace(filepath)
    finally:
        tmp_path.unlink(missing_ok=True)
    print(f"✓ Saved: {filepath}")


def extract_provider(model_id: str) -> str:
    """
    Extract provider name from model ID.
    
    Examples:
        "openai/gpt-4o" -> "openai"
        "anthropic/claude-3-opus" -> "anthropic"
        "gpt-4" -> "openai" (inferred)
    """
    if "/" in model_id:
        return model_id.split("/")[0].lower()
    
    # Infer provider from model name prefix
    model_lower = model_id.lower()
    if model_lower.startswith(("gpt-", "o1-", "davinci", "curie", "babbage", "ada")):
        return "openai"
    elif model_lower.startswith("claude"):
        return "anthropic"
    elif model_lower.startswith("gemini"):
        return "google"
    elif model_lower.startswith(("mistral", "mixtral", "codestral")):
        return "mistral"
    elif model_lower.startswith("llama"):
        return "meta"
    elif model_lower.startswith("deepseek"):
        return "deepseek"
    elif model_lower.startswith("command"):
        return "cohere"
    
    return "unknown"


def create_display_name(model_id: str) -> str:
    """
    Create a human-readable display name from model ID.
    
    Examples:
        "openai/gpt-4o" -> "GPT-4o"
        "anthropic/claude-3-opus-20240229" -> "Claude 3 Opus"
    """
    # Remove provider prefix
    name = model_id.split("/")[-1] if "/" in model_id else model_id
    
    # Remove date suffixes
    name = re.sub(r"-\d{8}$", "", name)
    name = re.sub(r":\d{8}$", "", name)
    
    # Clean up common patterns
    name = name.replace("-", " ").replace("_", " ")
    
    # Title case with special handling
    words = name.split()
    result = []
    for word in words:
        if word.lower() in ("gpt", "llm", "ai"):
            result.append(word.upper())
        elif word.lower().startswith("gpt"):
            result.append("GPT" + word[3:])
        else:
            result.append(word.capitalize())
    
    return " ".join(result)


def to_per_million(cost_per_token: Any) -> Optional[float]:
    """
    Convert a per-token cost to USD per million tokens.
    
    Returns None for a missing cost and for negative ones: OpenRouter uses -1
    for models whose price depends on where the request is routed.
    """
    if cost_per_token is None or cost_per_token == "":
        return None
    cost = float(cost_per_token)
    if cost < 0:
        return None
    return round(cost * 1_000_000, 6)


def get_price_status(input_price: Optional[float], output_price: Optional[float]) -> str:
    """Classify a price pair as priced, free or variable."""
    if input_price is None or output_price is None:
        return "variable"
    if input_price == 0 and output_price == 0:
        return "free"
    return "priced"


def categorize_model(
    model_id: str,
    model_type: str,
    input_price: Optional[float],
    output_price: Optional[float]
) -> str:
    """
    Categorize a model by its purpose, or else by its price.
    
    Categories:
    - embedding: Embedding models
    - code: Specialized for code generation
    - flagship / standard / budget: tiers of the blended price per million
      tokens (3 parts input, 1 part output). Variable prices are "standard".
    """
    model_lower = model_id.lower()
    
    # Check for embedding models
    if model_type == "embedding" or "embed" in model_lower:
        return "embedding"
    
    # Check for code-specialized models. Only the last part of the ID is the
    # model name: "opencode_go/glm-5" is not a code model.
    if CODE_NAME_PATTERN.search(model_lower.split("/")[-1]):
        return "code"
    
    # Categorize by price
    if input_price is None or output_price is None:
        return "standard"
    
    blended_price = (3 * input_price + output_price) / 4
    if blended_price > 5.0:
        return "flagship"
    elif blended_price > 0.75:
        return "standard"
    else:
        return "budget"


def build_tiers(
    input_price: Optional[float],
    output_price: Optional[float],
    cache_read: Optional[float],
    steps: dict[int, dict[str, Any]]
) -> list[PriceTier]:
    """
    Build the long-prompt prices that are higher than the base price.
    
    Args:
        input_price: Base input price per million tokens, None if variable
        output_price: Base output price per million tokens
        cache_read: Base cached-input price per million tokens
        steps: Raw per-token prices ("input", "output", "cache_read") by prompt length
    """
    if input_price is None or output_price is None:
        return []
    
    tiers = []
    for above, raw in sorted(steps.items()):
        tier_input, tier_output, tier_cache = (to_per_million(raw.get(k)) for k in ("input", "output", "cache_read"))
        tier = PriceTier(
            above_tokens=above,
            input_per_million=input_price if tier_input is None else tier_input,
            output_per_million=output_price if tier_output is None else tier_output,
            cache_read_per_million=cache_read if tier_cache is None else tier_cache
        )
        if tier.input_per_million > input_price or tier.output_per_million > output_price:
            tiers.append(tier)
    return tiers


def use_peak_price(pricing: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """
    Replace a time-of-day price by the highest price of its schedule.
    
    OpenRouter lists whichever price applies right now. Tracking that would
    report a price change every time the clock enters another time window.
    
    Returns:
        The pricing with peak prices, and whether the price depends on time
    """
    windows = [
        override for override in pricing.get("overrides") or []
        if "min_prompt_tokens" not in override
        and any(key.startswith("utc_") for key in override)
    ]
    if not windows:
        return pricing, False
    
    peak = dict(pricing)
    for field in ("prompt", "completion", "input_cache_read", "input_cache_write"):
        prices = [p[field] for p in [pricing, *windows] if p.get(field) is not None]
        if prices and not any(float(price) < 0 for price in prices):
            peak[field] = max(prices, key=float)
    return peak, True


def normalize_openrouter(raw_data: dict[str, Any], fetched_at: str) -> dict[str, ModelInfo]:
    """
    Transform OpenRouter format to unified schema.
    
    OpenRouter format:
    {
        "id": "openai/gpt-4o",
        "name": "GPT-4o",
        "pricing": {"prompt": "0.000005", "completion": "0.000015"},
        "context_length": 128000,
        "top_provider": {"max_completion_tokens": 16384}
    }
    
    Args:
        raw_data: Raw OpenRouter API response
        fetched_at: ISO timestamp of when data was fetched
        
    Returns:
        dict: Normalized models keyed by model_id
    """
    models: dict[str, ModelInfo] = {}
    
    data_list = raw_data.get("data", [])
    if not isinstance(data_list, list):
        print(f"⚠ OpenRouter data is not a list, got {type(data_list).__name__}")
        return models
    
    for item in data_list:
        try:
            model_id = item.get("id", "")
            if not model_id:
                continue
            
            # Parse pricing (OpenRouter uses cost per token as string)
            pricing_data, time_varying = use_peak_price(item.get("pricing") or {})
            input_per_million = to_per_million(pricing_data.get("prompt") or 0)
            output_per_million = to_per_million(pricing_data.get("completion") or 0)
            
            # -1 on either side means the whole price is variable
            if input_per_million is None or output_per_million is None:
                input_per_million = output_per_million = None
            
            # Overrides also describe time-of-day prices, which have no
            # min_prompt_tokens and are not a long-prompt tier
            tiers = build_tiers(
                input_per_million, output_per_million, to_per_million(pricing_data.get("input_cache_read")),
                {
                    int(o["min_prompt_tokens"]): {
                        "input": o.get("prompt"), "output": o.get("completion"), "cache_read": o.get("input_cache_read")
                    }
                    for o in pricing_data.get("overrides") or [] if o.get("min_prompt_tokens")
                }
            )
            
            # Get context and output limits
            context_window = int(item.get("context_length", 0) or 0)
            top_provider = item.get("top_provider", {}) or {}
            max_output = int(top_provider.get("max_completion_tokens", 0) or 0)
            
            # Determine capabilities
            architecture = item.get("architecture", {}) or {}
            output_modalities = architecture.get("output_modalities") or []
            input_modalities = architecture.get("input_modalities") or []
            supported_parameters = item.get("supported_parameters") or []
            
            # Determine model type from modality and name patterns
            model_name_lower = model_id.lower()
            
            if "image" in output_modalities:
                model_type = "image_generation"
            elif any(p in model_name_lower for p in IMAGE_NAME_PATTERNS):
                model_type = "image_generation"
            elif "embed" in model_name_lower:
                model_type = "embedding"
            else:
                model_type = "chat"  # Default for OpenRouter
            
            provider = extract_provider(model_id)
            
            model_info = ModelInfo(
                provider=provider,
                model_id=model_id,
                display_name=item.get("name", create_display_name(model_id)),
                pricing=PricingInfo(
                    input_per_million=input_per_million,
                    output_per_million=output_per_million,
                    cache_read_per_million=to_per_million(pricing_data.get("input_cache_read")),
                    cache_write_per_million=to_per_million(pricing_data.get("input_cache_write")),
                    tiered=bool(tiers),
                    tiers=tiers,
                    time_varying=time_varying,
                    currency="USD"
                ),
                price_status=get_price_status(input_per_million, output_per_million),
                context_window=context_window,
                max_output_tokens=max_output,
                model_type=model_type,
                supports_vision="image" in input_modalities,
                supports_function_calling="tools" in supported_parameters,
                supports_streaming=True,
                category=categorize_model(model_id, model_type, input_per_million, output_per_million),
                sources={
                    "openrouter": SourceInfo(
                        price_input=input_per_million,
                        price_output=output_per_million,
                        last_updated=fetched_at
                    )
                }
            )
            
            models[model_id] = model_info
            
        except (ValueError, TypeError, KeyError) as e:
            print(f"⚠ Skipping model {item.get('id', 'unknown')}: {e}")
            continue
    
    return models


def normalize_litellm(raw_data: dict[str, Any], fetched_at: str) -> dict[str, ModelInfo]:
    """
    Transform LiteLLM format to unified schema.
    
    LiteLLM format (per model entry):
    {
        "max_tokens": 4096,
        "max_input_tokens": 128000,
        "input_cost_per_token": 0.00001,
        "output_cost_per_token": 0.00003,
        "litellm_provider": "openai"
    }
    
    Args:
        raw_data: Raw LiteLLM pricing data
        fetched_at: ISO timestamp
        
    Returns:
        dict: Normalized models keyed by model_id
    """
    models: dict[str, ModelInfo] = {}
    
    data = raw_data.get("data", {})
    if not isinstance(data, dict):
        print(f"⚠ LiteLLM data is not a dict, got {type(data).__name__}")
        return models
    
    for model_key, model_data in data.items():
        try:
            if not isinstance(model_data, dict):
                continue
            
            # Skip sample/test entries
            if model_key.startswith("sample_spec"):
                continue
            
            # Get pricing (LiteLLM uses cost per token)
            input_per_million = to_per_million(model_data.get("input_cost_per_token") or 0)
            output_per_million = to_per_million(model_data.get("output_cost_per_token") or 0)
            if input_per_million is None or output_per_million is None:
                input_per_million = output_per_million = None
            
            # Skip models with no pricing data
            if input_per_million == 0 and output_per_million == 0:
                continue
            
            # Is any long-prompt price higher than its base price?
            steps: dict[int, dict[str, Any]] = {}
            for key, value in model_data.items():
                match = LITELLM_TIER_PATTERN.fullmatch(key)
                if match:
                    name = {"input_cost_per_token": "input", "output_cost_per_token": "output"}.get(match.group(1), "cache_read")
                    steps.setdefault(int(match.group(2)) * 1000, {})[name] = value
            tiers = build_tiers(
                input_per_million, output_per_million,
                to_per_million(model_data.get("cache_read_input_token_cost")), steps
            )
            
            # Get context limits
            max_input = int(model_data.get("max_input_tokens", 0) or 0)
            max_output = int(model_data.get("max_output_tokens") or model_data.get("max_tokens") or 0)
            
            # LiteLLM uses litellm_provider or we extract from key
            provider = model_data.get("litellm_provider", "") or extract_provider(model_key)
            
            # Known model name patterns (override incorrect mode classifications)
            model_name_lower = model_key.lower()
            
            is_image_by_name = any(p in model_name_lower for p in IMAGE_NAME_PATTERNS)
            
            # Embedding model patterns
            embedding_patterns = ["embedding", "embed"]
            is_embedding_by_name = any(p in model_name_lower for p in embedding_patterns)
            
            # Get model type from LiteLLM mode field
            mode = model_data.get("mode", "chat")
            
            # Override with name-based detection
            if is_image_by_name:
                model_type = "image_generation"
            elif is_embedding_by_name:
                model_type = "embedding"
            elif mode in ("chat", "completion", "responses"):
                model_type = "chat"
            elif mode in ("image_generation", "image_edit"):
                model_type = "image_generation"
            elif mode == "embedding":
                model_type = "embedding"
            elif mode in ("audio_transcription", "audio_speech"):
                model_type = "audio"
            elif mode == "video_generation":
                model_type = "video"
            elif mode == "rerank":
                model_type = "rerank"
            else:
                model_type = mode if mode else "chat"
            
            # Determine capabilities
            supports_vision = model_data.get("supports_vision", False) or False
            supports_fc = model_data.get("supports_function_calling", False) or False
            
            model_info = ModelInfo(
                provider=provider.lower() if provider else extract_provider(model_key),
                model_id=model_key,
                display_name=create_display_name(model_key),
                pricing=PricingInfo(
                    input_per_million=input_per_million,
                    output_per_million=output_per_million,
                    cache_read_per_million=to_per_million(model_data.get("cache_read_input_token_cost")),
                    cache_write_per_million=to_per_million(model_data.get("cache_creation_input_token_cost")),
                    tiered=bool(tiers),
                    tiers=tiers,
                    currency="USD"
                ),
                price_status=get_price_status(input_per_million, output_per_million),
                context_window=max_input,
                max_output_tokens=max_output,
                model_type=model_type,
                supports_vision=supports_vision,
                supports_function_calling=supports_fc,
                supports_streaming=True,
                category=categorize_model(model_key, model_type, input_per_million, output_per_million),
                sources={
                    "litellm": SourceInfo(
                        price_input=input_per_million,
                        price_output=output_per_million,
                        last_updated=fetched_at
                    )
                }
            )
            
            models[model_key] = model_info
            
        except (ValueError, TypeError, KeyError) as e:
            print(f"⚠ Skipping LiteLLM model {model_key}: {e}")
            continue
    
    return models


def merge_sources(
    openrouter_models: dict[str, ModelInfo],
    litellm_models: dict[str, ModelInfo]
) -> dict[str, ModelInfo]:
    """
    Merge models from both sources.
    
    Strategy:
    - If model exists in both, merge sources and use OpenRouter for capabilities
    - OpenRouter is considered more accurate for capabilities (vision, function calling)
    - Both price sources are preserved for comparison
    
    Args:
        openrouter_models: Models from OpenRouter
        litellm_models: Models from LiteLLM
        
    Returns:
        dict: Merged models
    """
    merged: dict[str, ModelInfo] = {}
    
    # Start with OpenRouter models (primary source)
    for model_id, model in openrouter_models.items():
        merged[model_id] = model
    
    # Add/merge LiteLLM models
    for model_id, litellm_model in litellm_models.items():
        if model_id in merged:
            # Model exists in OpenRouter - add LiteLLM as additional source
            existing = merged[model_id]
            existing.sources["litellm"] = litellm_model.sources.get("litellm")
            
            # Fill unknown cache prices, but only if both sources describe the same offer
            pricing, other = existing.pricing, litellm_model.pricing
            if pricing.input_per_million == other.input_per_million:
                if pricing.cache_read_per_million is None:
                    pricing.cache_read_per_million = other.cache_read_per_million
                if pricing.cache_write_per_million is None:
                    pricing.cache_write_per_million = other.cache_write_per_million
        else:
            # New model from LiteLLM
            merged[model_id] = litellm_model
    
    return merged


def inject_affiliates(
    models: dict[str, ModelInfo],
    affiliates_data: dict[str, Any]
) -> dict[str, ModelInfo]:
    """
    Add affiliate links to each model based on provider.
    
    Args:
        models: Dictionary of models
        affiliates_data: Affiliate configuration
        
    Returns:
        dict: Models with affiliate links added
    """
    providers = affiliates_data.get("providers", {})
    
    for model_id, model in models.items():
        provider = model.provider.lower()
        
        if provider in providers:
            provider_info = providers[provider]
            model.affiliate_links = {
                provider: provider_info.get("affiliate_link", ""),
                "openrouter": providers.get("openrouter", {}).get("affiliate_link", "")
            }
    
    return models


def build_providers_dict(affiliates_data: dict[str, Any]) -> dict[str, ProviderInfo]:
    """Build provider information dictionary from affiliates data."""
    providers: dict[str, ProviderInfo] = {}
    
    for provider_id, data in affiliates_data.get("providers", {}).items():
        providers[provider_id] = ProviderInfo(
            name=data.get("name", provider_id.title()),
            website=data.get("website", ""),
            pricing_page=data.get("pricing_page", ""),
            affiliate_link=data.get("affiliate_link", "")
        )
    
    return providers


def main() -> None:
    """
    Main entry point for the normalizer.
    
    Workflow:
    1. Load raw data from OpenRouter and LiteLLM
    2. Normalize each source to unified schema
    3. Merge sources
    4. Inject affiliate links
    5. Save to prices.json
    """
    print("=" * 60)
    print("LLM Price Tracker - Normalizer")
    print(f"Started at: {datetime.now(timezone.utc).isoformat()}")
    print("=" * 60)
    
    # Load raw data
    print("\n📂 Loading raw data...")
    
    openrouter_raw = load_json(CURRENT_DIR / "openrouter.json")
    print(f"✓ Loaded OpenRouter: {openrouter_raw.get('model_count', 0)} models")
    
    litellm_raw = load_json(CURRENT_DIR / "litellm.json")
    print(f"✓ Loaded LiteLLM: {litellm_raw.get('model_count', 0)} entries")
    
    affiliates = load_json(DATA_DIR / "affiliates.json")
    print(f"✓ Loaded affiliates configuration")
    
    # Normalize each source
    print("\n🔄 Normalizing data...")
    
    openrouter_fetched_at = openrouter_raw.get("fetched_at", datetime.now(timezone.utc).isoformat())
    openrouter_models = normalize_openrouter(openrouter_raw, openrouter_fetched_at)
    print(f"✓ Normalized OpenRouter: {len(openrouter_models)} valid models")
    
    litellm_fetched_at = litellm_raw.get("fetched_at", datetime.now(timezone.utc).isoformat())
    litellm_models = normalize_litellm(litellm_raw, litellm_fetched_at)
    print(f"✓ Normalized LiteLLM: {len(litellm_models)} valid models")
    
    # Merge sources
    print("\n🔀 Merging sources...")
    merged_models = merge_sources(openrouter_models, litellm_models)
    print(f"✓ Merged: {len(merged_models)} total models")
    
    # Inject affiliate links
    print("\n💰 Injecting affiliate links...")
    final_models = inject_affiliates(merged_models, affiliates)
    
    # Build final schema
    now = datetime.now(timezone.utc).isoformat()
    providers = build_providers_dict(affiliates)
    
    # Count models by category
    categories: dict[str, int] = {}
    for model in final_models.values():
        cat = model.category
        categories[cat] = categories.get(cat, 0) + 1
    
    # Convert Pydantic models to dicts for JSON serialization
    models_dict = {k: v.model_dump() for k, v in final_models.items()}
    providers_dict = {k: v.model_dump() for k, v in providers.items()}
    
    prices_data = {
        "generated_at": now,
        "models": models_dict,
        "providers": providers_dict,
        "metadata": {
            "total_models": len(final_models),
            "sources": ["openrouter", "litellm"],
            "last_scrape": now,
            "categories": categories
        }
    }
    
    # Save result
    print("\n💾 Saving normalized data...")
    save_json(CURRENT_DIR / "prices.json", prices_data)
    
    print("\n" + "=" * 60)
    print("✅ Normalization completed successfully!")
    print(f"   Total models: {len(final_models)}")
    print(f"   Categories: {categories}")
    print("=" * 60)


if __name__ == "__main__":
    main()
