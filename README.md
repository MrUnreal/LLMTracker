# 💰 LLM Price Tracker

**Compare pricing for 5,700+ AI models from OpenRouter and LiteLLM. Updated every 6 hours.**

🌐 **[Live Site](https://mrunreal.github.io/LLMTracker/)** · 📊 [Compare Models](https://mrunreal.github.io/LLMTracker/compare.html) · 🧮 [Cost Calculator](https://mrunreal.github.io/LLMTracker/calculator.html)

---

## Features

| Feature | Description |
|---------|-------------|
| 📊 **Model Comparison** | Side-by-side comparison of 5,700+ models with sorting and filtering |
| 🧮 **Cost Calculator** | Estimate monthly costs based on your token usage, with price history charts per model |
| 🏷️ **Host Comparison** | See what each provider charges for the same model |
| 🎨 **Media Prices** | 1,900+ image, video and audio models priced per image, second or other unit |
| 🔍 **Model Finder** | Find models by category, price range, or context window |
| 📈 **Price Changes** | Track historical price changes over time |
| 🔌 **Free API** | Access raw JSON data for your own applications |

## Data Sources

Pricing data is aggregated from:

- **[OpenRouter](https://openrouter.ai/)** — about 490 models with real-time pricing
- **[LiteLLM](https://github.com/BerriAI/litellm)** — 5,100+ priced model entries

Models listed by both sources are merged into one entry. Where a model has time-of-day pricing, its listed price is the peak price.

Data is automatically updated every 6 hours via GitHub Actions.

## Raw Data

Access the pricing data directly as JSON (no authentication required):

```
https://raw.githubusercontent.com/MrUnreal/LLMTracker/main/data/current/prices.json
```

The repository has these data files:

- `data/current/prices.json`: current prices for every model
- `data/changelog/latest.json`: what this run changed, compared with the previous run
- `data/changelog/YYYY-MM-DD.json`: net changes of that day, compared with the last snapshot of an earlier day
- `data/history/YYYY/MM/DD.json`: the full price data as it was on that day

See the [data documentation](https://mrunreal.github.io/LLMTracker/api.html) for schema details.

## How It Works

1. **GitHub Actions** scrapes pricing APIs every 6 hours
2. **Data is normalized** into a unified schema and committed to Git
3. **Price changes** are detected and logged in the changelog
4. **Static website** is regenerated, deployed to GitHub Pages, and a summary of price changes is sent once a day

The deploy step is called explicitly from the scrape workflow. Commits pushed with the default `GITHUB_TOKEN` do not trigger other workflows, so the push trigger in the deploy workflow would never run for them.

No databases, no servers — just Git as the source of truth.

## Development

```bash
pip install -r requirements-dev.txt
python scripts/scrape.py
python scripts/normalize.py
python scripts/detect_changes.py
python scripts/generate_site.py
python -m pytest tests
```

The scripts run in this order and write into `data/` and `website/`. The scrape step needs network access.

## Alerts

`scripts/send_alerts.py` sends one summary a day, with the net changes of the previous UTC day. It goes out with the first update after midnight UTC. A day with nothing to report is skipped, and a summary that could not be sent is included in the next one (up to 7 days back). `data/alerts.json` records the last day each channel was told about.

Configure these repository secrets:

- `WEBHOOK_URL` or `DISCORD_WEBHOOK_URL`: Discord webhook
- `SLACK_WEBHOOK_URL`: Slack webhook
- `BUTTONDOWN_API_KEY`: Buttondown API key for subscriber email

Subscriber email also needs the repository variable `BUTTONDOWN_SEND` set to `true`. Without it, email is not sent to subscribers.

Net price changes under 5% are counted but not listed. Set the repository variable `ALERT_MIN_PERCENT` to change that (`0` lists everything). A price that drifts in steps smaller than this is never listed.

To preview the summary of the last finished day without sending anything:

```bash
python scripts/send_alerts.py --dry-run
```

## License

MIT License

---

<sub>If this tool saves you money, consider [buying me a coffee](https://buymeacoffee.com/mrunrealgit) ☕</sub>
