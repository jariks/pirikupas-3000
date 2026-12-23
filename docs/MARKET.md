# Market research

Status: in daily use since 2026-11-29

The aim is to find out which products are worth flipping at all, using measured supply, demand and time to sell,
before any buying. The buy/negotiate pipeline stays in place but is no longer the focus.

## What it measures, per product

| Metric | Meaning | Source |
|---|---|---|
| Supply | listings up now | scan; for big markets: site total × share of read results that really are this model (≈) |
| New / week | new listings | scan (newest-first, so every new listing is seen) |
| Sold / week | demand | confirmed sales in fully visible markets; big markets: new / week × P(sold ≤ 30 d) (≈) |
| Days of supply | supply ÷ daily sales: days to clear today's stock | derived |
| Days to sell | median days from posting to sale | Kaplan–Meier over followed listings |
| Sold ≤ 7 d / ≤ 30 d | chance a listing sells within 7 / 30 days | Kaplan–Meier |
| Ask / Sold at / Buy at | median ask now, median last ask of sold listings, 20th percentile of first asks | scan + checks |
| Margin, € / week | sold × 0.95 − buy − 7 €, and margin × sales per week | derived; ranking key |
| Price cuts, views / day | share of listings that dropped their price; attention | scan + checks |

Rows need ≥ 5 confirmed sales over ≥ 7 days ("ok") or ≥ 15 over ≥ 14 days ("good") before they are ranked.

## How it collects data

Marketplaces do not publish sales, so the tracker keeps its own panel of listings (tables `market_products`,
`market_listings`, `market_snapshots` in the board database):

1. **Scans.** The worker scans one catalog product per tick, at least 2 minutes apart, each about once a day:
   search newest-first within the product's price band, up to 12 pages of 25. Titles are matched to the product
   (all tokens of a match phrase, no excluded tokens, no accessories, no wanted/service ads, price in band).
   - When the whole result list fits, the scan is *complete*: every listing is followed, and one that disappears is
     checked at once.
   - Big markets (e.g. "iphone 13", 700+ results) stop as soon as a page brings nothing new, and only a sample is
     followed: 12 of the first scan's stock, then 3 new listings per scan, chosen by a fixed hash of the id.
2. **Follow-up checks.** One listing page every 30 seconds at most. Each followed listing is re-opened every 3 days,
   for up to 90 days. A sold Skelbiu page says "Parduota per <time>", the exact time from posting to sale, so rare
   checks cost latency, not accuracy. Not found or inactive counts as removed. Removals are not counted as sales.
3. **Survival estimate.** Days to sell uses Kaplan–Meier with delayed entry. Listings still up or removed count as
   "not sold yet" until we last saw them, and stock that was already up at the first scan enters at its age. That
   way slow sellers are not forgotten, which they would be if we averaged only the sales we saw.

Budget with the default catalog: about 75 products × 1–12 pages a day plus at most ~2 800 checks a day (in practice
a few hundred), all through the shared client with `SKELBIU_MIN_INTERVAL` between requests. Nothing is posted,
messaged or bought.

## Catalog

`src/flipboard/market/catalog.toml` (override with `FLIPBOARD_MARKET_CATALOG`): about 75 products, all with a
resale value under 1 000 €. Groups: phones, tablets/laptops/e-readers, wearables, audio, gaming, GPUs,
cameras/drones, watches, home & tools. Tune a product with `flipboard market scan <key> --dry-run`, which prints
every title read, marking with `+` the ones that match, and stores nothing.

## Use

```bash
uv run flipboard market catalog                 # the products
uv run flipboard market scan steam-deck         # scan now (default: the most overdue product)
uv run flipboard market scan iphone-13 --dry-run
uv run flipboard market check --limit 20        # follow-up checks now
uv run flipboard market report [--json]         # ranked table
```

The board's **📈 Market** page (`/market`, JSON at `/api/market`) shows the ranked table with group filters and
sortable columns. Each product links to a page with its sold listings (time to sale, last ask, views), its
listings up now, its removals and its scan history.

Settings (env): `FLIPBOARD_MARKET=0` turns the worker step off; `FLIPBOARD_MARKET_SCAN_HOURS` (24),
`FLIPBOARD_MARKET_GAP_SECONDS` (120), `FLIPBOARD_MARKET_CHECK_GAP_SECONDS` (30), `FLIPBOARD_MARKET_FOLLOW_DAYS` (3);
`FLIPBOARD_MARKET_VINTED=1` also scans products whose `platforms` include `vinted` (through the Vinted MCP; sold
items show as sold there, but without a duration).

## Limits

- The sold price is the last ask; the deal itself is often lower (the margin takes off 5 %).
- One product row mixes storage sizes and conditions. Split a product in the catalog when its price spread is wide.
- "Removed" can hide a sale the seller did not mark as sold, so demand is a lower bound.
- Skelbiu's search matches loosely, so big markets rely on the matched share for supply.
