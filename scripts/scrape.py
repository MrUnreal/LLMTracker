"""
LLM Price Tracker - Scraper Module

Purpose: Fetch pricing data from OpenRouter API and LiteLLM GitHub repository.

Data Sources:
- OpenRouter API: https://openrouter.ai/api/v1/models
- LiteLLM: https://raw.githubusercontent.com/BerriAI/litellm/main/model_prices_and_context_window.json

Output:
- data/current/openrouter.json
- data/current/litellm.json
"""

import json
import time
import httpx
from pathlib import Path
from datetime import datetime, timezone
from typing import Any


# Configuration
OPENROUTER_API_URL = "https://openrouter.ai/api/v1/models"
LITELLM_RAW_URL = "https://raw.githubusercontent.com/BerriAI/litellm/main/model_prices_and_context_window.json"

# Paths
PROJECT_ROOT = Path(__file__).parent.parent
DATA_DIR = PROJECT_ROOT / "data"
CURRENT_DIR = DATA_DIR / "current"

# HTTP client configuration
REQUEST_TIMEOUT = 30.0  # seconds
USER_AGENT = "LLM-Price-Tracker/1.0 (https://github.com/MrUnreal/LLMTracker)"
MAX_ATTEMPTS = 4
BACKOFF_SECONDS = 2.0  # doubles after every failed attempt

# A response with fewer models than this share of the existing file is rejected
MIN_MODEL_RATIO = 0.5


def ensure_directories() -> None:
    """
    Create necessary directories if they don't exist.
    
    Creates:
    - data/current/
    - data/history/
    - data/changelog/
    """
    directories = [
        CURRENT_DIR,
        DATA_DIR / "history",
        DATA_DIR / "changelog",
    ]
    for directory in directories:
        directory.mkdir(parents=True, exist_ok=True)
        print(f"✓ Directory ensured: {directory}")


def save_json(filepath: Path, data: Any) -> None:
    """
    Save data to a JSON file with pretty formatting.
    
    The file is written under a temporary name and then moved into place, so a
    crash cannot leave a half-written file behind.
    
    Args:
        filepath: Path to the output file
        data: Data to serialize to JSON
        
    Raises:
        IOError: If the file cannot be written
    """
    tmp_path = filepath.with_name(filepath.name + ".tmp")
    try:
        with open(tmp_path, "w", encoding="utf-8", newline="\n") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        tmp_path.replace(filepath)
    finally:
        tmp_path.unlink(missing_ok=True)
    print(f"✓ Saved: {filepath}")


def fetch_json(url: str) -> Any:
    """
    GET a URL and parse the JSON body, retrying transient failures.
    
    Network errors, HTTP 429 and HTTP 5xx are retried with exponential backoff.
    Any other HTTP error fails at once, because a retry cannot fix it.
    
    Raises:
        httpx.HTTPError: If the request still fails after MAX_ATTEMPTS
        ValueError: If the response is not valid JSON
    """
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            with httpx.Client(timeout=REQUEST_TIMEOUT) as client:
                response = client.get(url, headers={"User-Agent": USER_AGENT})
                response.raise_for_status()
            break
        except httpx.HTTPStatusError as e:
            status = e.response.status_code
            retryable = status == 429 or status >= 500
            error = f"{url} returned status {status}: {e.response.text[:500]}"
        except httpx.RequestError as e:
            retryable = True
            error = f"Failed to fetch {url}: {e!r}"
        
        if not retryable or attempt == MAX_ATTEMPTS:
            raise httpx.HTTPError(error)
        
        delay = BACKOFF_SECONDS * 2 ** (attempt - 1)
        print(f"⚠ Attempt {attempt}/{MAX_ATTEMPTS} failed, retrying in {delay:g}s: {error}")
        time.sleep(delay)
    
    try:
        return response.json()
    except ValueError as e:
        raise ValueError(f"{url} returned invalid JSON: {e}") from e


def check_model_count(filepath: Path, new_count: int) -> None:
    """
    Refuse a response that is empty or lost most of its models.
    
    A truncated response would otherwise be recorded as a mass removal.
    
    Raises:
        ValueError: If the response must not replace the existing file
    """
    if new_count == 0:
        raise ValueError(f"Source returned no models, keeping existing {filepath.name}")
    
    if not filepath.exists():
        return
    
    with open(filepath, "r", encoding="utf-8") as f:
        old_count = len(json.load(f).get("data") or [])
    
    if new_count < old_count * MIN_MODEL_RATIO:
        raise ValueError(
            f"Source returned {new_count} models but {filepath.name} has {old_count}, "
            "keeping the existing file"
        )


def scrape_openrouter() -> dict[str, Any]:
    """
    Fetch model data from OpenRouter API.
    
    The OpenRouter API returns a list of models with pricing information.
    Each model includes:
    - id: Model identifier (e.g., "openai/gpt-4o")
    - pricing: Object with prompt and completion costs per token
    - context_length: Maximum context window size
    - top_provider: Provider information
    
    Returns:
        dict: Raw API response containing model data
        
    Raises:
        httpx.HTTPError: If the API request fails
        ValueError: If the response is not valid JSON
    """
    print(f"\n📡 Fetching OpenRouter API: {OPENROUTER_API_URL}")
    
    data = fetch_json(OPENROUTER_API_URL)
    
    # Validate response structure
    if not isinstance(data, dict):
        raise ValueError(f"Expected dict response, got {type(data).__name__}")
    
    models = data.get("data")
    if not isinstance(models, list):
        raise ValueError("Response has no 'data' list")
    
    print(f"✓ OpenRouter: Retrieved {len(models)} models")
    
    # Add metadata
    return {
        "source": "openrouter",
        "fetched_at": datetime.now(timezone.utc).isoformat(),
        "api_url": OPENROUTER_API_URL,
        "model_count": len(models),
        "data": models
    }


def scrape_litellm() -> dict[str, Any]:
    """
    Fetch model pricing data from LiteLLM GitHub repository.
    
    LiteLLM maintains a comprehensive JSON file with pricing for various models.
    The format is a dictionary where each key is a model name and value contains:
    - input_cost_per_token: Cost per input token (not per million)
    - output_cost_per_token: Cost per output token
    - max_tokens: Maximum output tokens
    - max_input_tokens: Maximum input tokens
    - litellm_provider: Provider name
    
    Returns:
        dict: Raw pricing data from LiteLLM
        
    Raises:
        httpx.HTTPError: If the request fails
        ValueError: If the response is not valid JSON
    """
    print(f"\n📡 Fetching LiteLLM data: {LITELLM_RAW_URL}")
    
    data = fetch_json(LITELLM_RAW_URL)
    
    # Validate response structure
    if not isinstance(data, dict):
        raise ValueError(f"Expected dict response, got {type(data).__name__}")
    
    print(f"✓ LiteLLM: Retrieved {len(data)} model entries")
    
    # Add metadata
    return {
        "source": "litellm",
        "fetched_at": datetime.now(timezone.utc).isoformat(),
        "source_url": LITELLM_RAW_URL,
        "model_count": len(data),
        "data": data
    }


def main() -> None:
    """
    Main entry point for the scraper.
    
    Workflow:
    1. Ensure output directories exist
    2. Fetch data from OpenRouter API
    3. Fetch data from LiteLLM GitHub
    4. Save both to data/current/ directory
    
    Raises:
        Exception: If any scraping operation fails
    """
    print("=" * 60)
    print("LLM Price Tracker - Scraper")
    print(f"Started at: {datetime.now(timezone.utc).isoformat()}")
    print("=" * 60)
    
    # Step 1: Ensure directories exist
    ensure_directories()
    
    # Step 2: Scrape OpenRouter
    try:
        openrouter_data = scrape_openrouter()
        check_model_count(CURRENT_DIR / "openrouter.json", openrouter_data["model_count"])
        save_json(CURRENT_DIR / "openrouter.json", openrouter_data)
    except Exception as e:
        print(f"❌ OpenRouter scraping failed: {e}")
        raise
    
    # Step 3: Scrape LiteLLM
    try:
        litellm_data = scrape_litellm()
        check_model_count(CURRENT_DIR / "litellm.json", litellm_data["model_count"])
        save_json(CURRENT_DIR / "litellm.json", litellm_data)
    except Exception as e:
        print(f"❌ LiteLLM scraping failed: {e}")
        raise
    
    print("\n" + "=" * 60)
    print("✅ Scraping completed successfully!")
    print("=" * 60)


if __name__ == "__main__":
    main()
