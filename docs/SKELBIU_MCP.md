# skelbiu-mcp

An MCP server that lets AI agents scan [skelbiu.lt](https://www.skelbiu.lt) for new listings and judge whether
they are bargains.

## Tools

| Tool | What it does |
|---|---|
| `find_categories(keywords)` | Shows which categories match a keyword, with counts and `category_id`s. Use it to keep phone cases out of phone searches. |
| `search_listings(...)` | Searches by keywords, category, price range and sort order (`newest`/`relevance`/`renewed`) across one or more pages. "Wanted"/buying ads and service ads are filtered out by default. |
| `get_listing(listing)` | Returns full details: description, parameters, category, photos, views, seller, sale status, and the price history this server has seen. |
| `market_price(keywords, ...)` | Gives robust asking-price statistics (median, interquartile range), with an optional title-similarity filter. |
| `evaluate_deal(listing, ...)` | Checks one listing in depth: compares its price with similar live listings in the same category, then returns a verdict, score, red flags and comparables. |
| `add_watch` / `list_watches` / `remove_watch` | Manage saved searches. |
| `scan_watches(...)` | Returns only listings that are **new since the last scan**, plus price drops. Each one gets a quick bargain score. |
| `get_messaging_status()` | Checks the browser connection and Skelbiu login. |
| `get_conversation(listing)` | Opens a listing's chat and returns its messages (oldest first, `mine` = sent by you). May mark them read. |
| `prepare_message(listing, message)` | Checks that the chat can be used and previews the exact text without sending; returns a draft ID valid for 10 minutes. |
| `send_message(draft_id)` | One send attempt for a prepared draft, with user authorization. Then looks for the message in the chat (`delivered`); never retries uncertain delivery. |
| `get_listing_snapshot(url)` | Reads the original listing details and its own photo gallery for resale preparation. |
| `inspect_listing_form(title, category, attributes)` | Checks the authenticated selling account and category-specific fields without saving or publishing. |
| `prepare_listing(listing)` | Stores an exact local preview, ordered photo hashes, and a durable draft ID/approval hash. |
| `publish_listing(draft_id, approval_hash)` | Fills the normal browser form and submits once after human approval. Verifies the resulting item and records its URL; uncertain attempts are never automatically repeated. |

There is also a `bargain_hunt` prompt that walks an agent through the whole workflow.

### How bargains are evaluated

1. **Comparables.** It collects listings from the same leaf category, both fetched live and remembered from
   earlier scans. Each title is compared with a weighted token similarity: model numbers, capacities and variant
   words (`15`, `256gb`, `pro`, `max`) count 3×. Accessory and part listings (dėklas, stiklas, kroviklis,
   ekranas…) are excluded unless the target is one too. "Wanted"/buying and service ads are also excluded.
2. **Price baseline.** It takes the median after removing placeholder prices (1 €, 123 €…) and IQR outliers.
3. **Score.** 50 means priced at the median. Being below the median raises the score; a recent price cut adds a
   little. Red flags subtract points:
   - `for_parts_or_broken`, `locked` (iCloud), `replica`
   - `prepayment` (scam pattern)
   - `multi_variant` / `price_is_from` (the price is for the cheapest variant)

   Negations such as "be defektų" or "defektų nėra" are understood.
4. **Verdict.** One of:
   - `strong_bargain` (≥25 % below median), `good_deal` (≥12 %), `fair_price`, `overpriced`
   - `cheap_but_risky` (cheap, but red flags explain it)
   - `insufficient_data`, `no_price`, `not_a_sale`

   Each verdict comes with a `confidence` based on the sample size and price spread.

The numbers are evidence; the agent makes the final call after reading the description.

## Install / run

Requires [uv](https://docs.astral.sh/uv/).

```bash
uv sync
uv run skelbiu-mcp          # stdio MCP server
uv run pytest               # offline tests against saved HTML fixtures
```

### Claude Code

```bash
claude mcp add skelbiu -- uv run --project /path/to/pirikupas-3000 skelbiu-mcp
```

### Claude Desktop / other clients

```json
{
  "mcpServers": {
    "skelbiu": {
      "command": "uv",
      "args": ["run", "--project", "/path/to/pirikupas-3000", "skelbiu-mcp"]
    }
  }
}
```

## Configuration

| Env var | Default | Meaning |
|---|---|---|
| `SKELBIU_DB` | `~/.local/share/skelbiu-mcp/skelbiu.db` | SQLite file holding watches, observed listings and price history |
| `SKELBIU_MIN_INTERVAL` | `1.5` | Minimum number of seconds between requests to skelbiu.lt |
| `SKELBIU_CDP_ENDPOINT` | `http://127.0.0.1:9222` | Logged-in browser used for chat; empty disables messaging |

### Messaging

Messaging attaches to an **already running, logged-in Chromium browser** over CDP and drives the Skelbiu messenger
panel. It does not copy cookies or auth headers, or save browser storage. Log in to Skelbiu in that browser yourself
(CAPTCHA and 2FA included). Flipboard can also sign in again with a login you saved in its Settings (see [USAGE.md](USAGE.md)).
Keep CDP bound to loopback: it grants control of the browser.

Before sending it checks that exactly one conversation is open, that it belongs to the requested listing (or chat
id), and that there is exactly one composer and send control. An identical message you already sent is not sent
again.

## Notes

- skelbiu.lt sits behind Cloudflare. Plain HTTP clients get a challenge page, so the server uses
  [curl_cffi](https://github.com/lexiforest/curl_cffi) to present a real browser's TLS fingerprint. If you start
  seeing `Cloudflare challenge served` errors, slow down by raising `SKELBIU_MIN_INTERVAL`.
- Good deals sell fast: during testing, a listing 25 % under the median sold within an hour. To scan regularly,
  call `scan_watches` from a scheduled agent or a cron job.
- The more a watch has been scanned, the better its quick scores get, because the price baseline comes from
  everything the server has observed.
- It scrapes HTML, so markup changes on the site can break parsing. `tests/fixtures` holds real pages for
  regression tests.
- Use it responsibly. Keep request rates low, and respect skelbiu.lt's terms of service.
