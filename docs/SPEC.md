# Pirikupas 3000 (`flipboard`): specification

The original design document, October 2026. The README describes the current state; where they differ, the README is newer.

Flipboard is a self-hosted app that runs the whole flip cycle: find underpriced listings, buy them, prepare them,
resell them, and measure the real profit. It replaces the nanobot "LEGO flip" skill and its heartbeat.

## 1. Principles

1. **Code decides, models answer.** Models answer only narrow questions: a choice with a probability, an extracted
   value, or a piece of text. Every move between stages and every money-related action is decided by rules in code.
2. **No memory in model calls.** Each call is built from the database (card, listing, comparables, one question) and
   forgets everything afterwards. There is no conversation to compress.
3. **State lives in the database.** Workers read a card, do one step, write the result, and exit the step.
4. **Uncertain means stay.** An invalid output, low confidence, `unclear`, an unreadable chat, or a parse error never
   moves a card. The card is marked `needs_review` or `unchecked` instead.
5. **Money and physical actions are always human.** That covers approving offers, paying, buying, publishing,
   accepting a buyer, and handing over goods.
6. **Silence must mean "nothing found", never "broken".** Health is visible and monitored from outside.

## 2. Architecture

```
VPS (Tailscale only, nothing public)
├── flipboard web   127.0.0.1:8000   FastAPI + htmx board, JSON API, /mcp
│     ↑ tailscale serve (HTTPS, identity headers)  ← laptop
│     ↑ /mcp (scoped token, localhost)              ← nanobot
├── flipboard worker                 asyncio: job queue, heartbeat, repricing, outbox
│     → skelbiu_mcp (in-process import: client, parser, bargain, store)
│     → skelbiu_mcp.messaging (in-process; nanobot's logged-in Chrome over CDP 127.0.0.1:9222)
│     → Jev via OpenRouter (decisions)
│     → GPT-6.1 via Codex CLI, low effort (extraction, writing, escalation)
│     → existing Discord bot (gateway, outbound only)
└── SQLite  ~/.local/share/flipboard/flipboard.db  (+ nightly off-site backup)
```

- Repo: this repo. New package `src/flipboard/` next to `src/skelbiu_mcp/`, which it imports directly.
- Processes: two systemd units, `flipboard-web` and `flipboard-worker`, with `Restart=always`.
- One shared, rate-limited skelbiu client (`SKELBIU_MIN_INTERVAL`). Parallel search jobs queue behind it rather than
  running faster.

## 3. Sections

A section is a configuration profile. The engine, columns and rules are shared.

| | Tech (primary) | Shoes (secondary) | LEGO (kept, off by default) |
|---|---|---|---|
| Identity | `model` (fixed list), `storage_gb`, `ram_gb`, `chip` | `brand`, `model`, `style_code`, `size_eu` | `set_number` |
| Condition | `new / like_new / good / worn / for_parts`, `battery_pct`, `lock_status`, box, warranty | `deadstock / like_new / worn / beat`, box, receipt | `sealed / used_complete / used_incomplete / bulk` |
| Comparable match | model + storage + condition band | style_code + size (±0.5) + condition | set_number + sealed/used |
| Value sources | local asks (P35 target, P15 quick-sale floor), new retail + refurbished (ceiling) | resale platforms per size, Vinted, retail | BrickLink EU sold, retail if in production, local asks |
| Hard red flags | `locked`, `for_parts`, `stolen_risk`, `replica` | `fake_risk ≥ threshold`, `replica` | `missing_pieces`, `resealed_risk` |
| Min profit | ≥ 20 € and ≥ 10 % | ≥ 15 € | ≥ 10 € |
| Max days held | 21 | 45 | 60 |
| Sell channels | skelbiu.lt, FB Marketplace, ss.lv, OLX.pl | Vinted, skelbiu.lt | skelbiu.lt, Vinted, BrickLink |
| Extra gate | factory reset + account removal before Prepared | authenticity check before Agreed → Bought | none |

Initial tech scope: iPhones, MacBooks, iPads, AirPods, consoles. These are standardised, liquid and fit the
255-option limit for Jev choices.

Section config lives in `src/flipboard/sections/<name>.toml`: categories, keywords, model list, thresholds, costs,
channels and Jev questions.

## 4. Card lifecycle

### 4.1 Stages

| # | Stage | Lane | Owner of entry | Meaning |
|---|---|---|---|---|
| 1 | `found` | Acquire | code | discovered by a search job or watch |
| 2 | `candidate` | Acquire | code | evaluated, profit ≥ section threshold |
| – | `discarded` | Acquire | code | evaluated, below threshold or hard red flag (hidden, reviewable) |
| 3 | `approved` | Acquire | **you** | offer cap set |
| 4 | `contacted` | Acquire | code\* | first message sent |
| 5 | `negotiating` | Acquire | code | seller replied with a counteroffer or a question |
| 6 | `agreed` | Acquire | code | seller accepted ≤ cap (notify) |
| – | `lost` | Acquire | code | refused, unavailable or sold (notify) |
| 7 | `bought` | Acquire | **you** | paid; real cost entered |
| 8 | `inspected` | Prepare | **you** | checklist done; card re-valued |
| 9 | `prepared` | Prepare | **you** | cleaned, reset, photographed |
| 10 | `drafted` | Prepare | code | listing text + ask/floor price generated |
| 11 | `listed` | Sell | **you** | published; channel URLs recorded |
| 12 | `reserved` | Sell | **you** | buyer accepted; delist tasks created |
| 13 | `handed_over` | Sell | **you** | payment confirmed in bank; goods handed over |
| 14 | `done` | Sell | code | all delist tasks confirmed; profit realised |
| – | `liquidate` | Sell | code | past max days held; sell at quick-sale price |
| – | `archived` | any | **you** | dropped manually |

You can still record negotiation outcomes yourself, e.g. after a phone call (the caps still apply).

\* `approved → contacted`: you edit the drafted first message and press **Send via Skelbiu**; that click is the
authorization for that exact text. The worker sends it once, confirms it in the conversation, and moves the card.
You can also send it yourself and move the card by hand.

### 4.2 Transition rules

Transitions not listed here are forbidden. Every move is validated by `move(card, to, actor)`, where
`actor ∈ {code, human, agent}`. The `agent` actor (nanobot) can never move a card. It can only create proposals.

| From → To | Actor | Guard (all must hold) | Effect |
|---|---|---|---|
| found → candidate | code | extraction valid; identity P ≥ 0.80; no hard flag; comps ≥ N; profit ≥ threshold | — |
| found → discarded | code | any guard above fails *with a decisive reason* (not low confidence) | — |
| found → (stay, `needs_review`) | code | invalid output, low confidence, or too few comparables | — |
| candidate → approved | human | `offer_cap`, `total_cap` set; `offer_cap ≤ target − min_profit` | — |
| approved → contacted | human / code | outbox message delivered | heartbeat starts polling |
| contacted/negotiating → negotiating | code / human | code: intent ∈ {counter, question}, P ≥ 0.80 | internal only |
| contacted/negotiating → agreed | code / human | `price ≤ offer_cap`, `total ≤ total_cap`; code also needs intent = accepted, P ≥ 0.90 | notify once |
| contacted/negotiating → lost | code / human | code: intent ∈ {refused, unavailable}, P ≥ 0.90, or listing gone | notify once |
| agreed → bought | human | `real_cost` entered; shoes: authenticity ticked | heartbeat stops |
| bought → inspected | human | checklist complete | re-value; flag if profit < threshold |
| inspected → prepared | human | photos ≥ 4; tech: reset + account removal ticked | — |
| prepared → drafted | code | text generated and validated | — |
| drafted → listed | human | ≥ 1 channel URL | listing monitor starts |
| listed → reserved | human | buyer chosen; price ≥ floor (or explicit override) | delist tasks for other channels |
| reserved → listed | human | buyer fell through | — |
| reserved → handed_over | human | "payment received in bank" ticked | — |
| handed_over → done | code | all delist tasks confirmed | realised profit computed |
| listed → liquidate | code | days held > section max | notify; price = floor |
| any → archived | human | — | polling stops |

### 4.3 Card fields

Identity: `id`, `section`, `source_listing_id`, `source_url`, `title`, `photos[]`.
Extraction: `facts` (JSON, section schema), `facts_confidence`, `flags[]`.
Valuation: `ask_price`, `target_price`, `floor_price`, `ceiling_price`, `costs_est`, `profit_est`, `comps_n`,
`comps_ids[]`, `valuation_confidence`, `valued_at`.
Buying: `offer_cap`, `total_cap`, `allowed_followups`, `last_seller_reply`, `last_seller_intent`, `intent_p`,
`chat_check_status ∈ {ok, unchecked, error}`, `chat_checked_at`.
Owning: `real_cost`, `bought_at`, `inspection` (JSON checklist), `days_held` (derived).
Selling: `channels[]` (`{name, url, status ∈ draft/live/delist_pending/removed}`), `list_price`, `sold_price`,
`sale_fees`, `shipping_cost`, `sold_at`, `profit_real`.
Meta: `stage`, `needs_review`, `review_reason`, `created_at`, `updated_at`.

Every change is also appended to `card_events` (who, from, to, inputs, model outputs with probabilities). This is the
audit log and the source for calibration.

### 4.4 Messaging (Skelbiu chat)

Skelbiu chat is a messenger panel (msg.tuk.lt) on top of skelbiu.lt pages. The worker drives the browser nanobot
already keeps logged in (CDP on 127.0.0.1:9222) through `skelbiu_mcp.messaging`; it never reads cookies or tokens.

- **Reading:** every 10 minutes (`FLIPBOARD_CHAT_POLL_MINUTES`) the worker opens the chat list and reads the list's
  own JSON (chat id, listing id, last message, unread count). Chats whose last message changed and that belong to a
  card are opened and their messages stored (`chats`, `chat_messages`). Opening a chat marks it read on Skelbiu.
  Side is derived from the list: the other person owns the listing → buy side; you own it → sell side (matched to
  the card through its skelbiu channel URL).
- **Classifying:** new messages from the other side go to the decider with the recent conversation:
  `seller_intent` on the buy side, `buyer_intent` + `scam_signals` on the sell side. Prices come from the text by
  code (`chat.amounts`), not from the model. Buy side: accepted (P ≥ 0.90) → `agreed` at the stated price or our
  last offer (caps checked by the guard); counter/question (P ≥ 0.80) → `negotiating` with a template counter draft;
  refused/unavailable (P ≥ 0.90) → `lost`; anything else → `needs_review`. Sell side: any link or scam signal →
  scam banner, Discord alert, no draft; a price below the floor is a lowball whatever the wording (decline draft);
  an offer ≥ floor or ready_to_buy → Discord alert, draft, and it counts as a serious inquiry for repricing;
  a question → Codex-written answer draft from the card facts.
- **Sending:** only text you approved with a Send button (`queue_message`, human only). Code limits: no links, no
  amount above the offer cap (buy), none below the floor (sell); stage and limits are checked again at delivery,
  and buy-side messages always go through the listing (which checks the chat id). Delivery is one attempt; afterwards the worker
  re-opens the chat and looks for the message. Not found → `uncertain`: up to 3 read-only checks, then a red banner
  with "Send again" (still skipped if the chat shows the message) or "Mark sent". It is never retried on its own.
  Identical messages up to 5 minutes older than the approval count as sent, so a clock difference with Skelbiu
  cannot cause a second send.
- **Listing gone:** every 6 h each approved/contacted/negotiating listing is fetched; removed or not active → `lost`.

## 5. Decision layer

### 5.1 Who does what

| Task | Tool | Why |
|---|---|---|
| Price, title, URL, params | skelbiu parser | already structured |
| Numbers and codes in free text: battery %, storage, size, style code, counteroffer price | regex first, then LLM with strict schema | Jev cannot output free values |
| Categorical decisions: condition, intent, lock, model, fake risk, is_sale, same-item | **Jev** (choice + probabilities) | fast, cheap, calibrated |
| Writing: listing text, message drafts | LLM | needs text generation |
| Escalation when Jev confidence is low | reasoning LLM → ask Jev again with the added notes, or → `needs_review` | used only for rare hard cases |
| Profit, thresholds, transitions | code | deterministic |

All model access goes through one interface so providers can be swapped:

```python
class Decider(Protocol):
    async def choose(self, state: dict, question: str, options: list[str]) -> Decision: ...
# Decision = {choice, probs: dict[str, float], confidence, provider, model_version}
```

Implementations:
- `JevDecider`: OpenRouter (`https://openrouter.ai/api/v1`), model pinned to `typesafe/jev-1.13` (not `jev-latest`,
  so behaviour cannot change silently). Before relying on it, verify that OpenRouter returns Jev's probabilities. If
  it returns only the choice, call TypeSafe's own API for decisions that need thresholds.
- `CodexDecider`: the fallback. It also backs `Writer` and `Extractor`.

Model versions are pinned and recorded on every event.

LLM calls go through the Codex CLI using the existing ChatGPT login:

```
codex exec --ephemeral --skip-git-repo-check --sandbox read-only \
  -m gpt-6.1-sol -c model_reasoning_effort=low \
  --output-schema <schema.json> -o <result.json> - < prompt.txt
```

- Every call is one-shot: no tools, no session, and the schema is enforced. Output is validated again with Pydantic.
- Calls are serialised through a small queue with a concurrency of 1–2, because the subscription has rate limits.
  A rate-limit error pauses the queue and raises a health alert.
- Codex must be logged in on the server (`codex login --device-auth`), and the login lives in the worker user's
  `~/.codex`.
- Risk: the ChatGPT plan is meant for interactive coding, not backend use. If limits or terms become a problem, swap
  in an API key behind the same interface.

### 5.2 Jev questions (initial)

Listing evaluation (all sections):
- `is_sale`: sale / wanted / service / swap
- `condition`: section enum
- `lock_status` (tech): unlocked / locked / not_mentioned
- `model` (tech): fixed model list for the section
- `fake_risk` (shoes): low / medium / high
- `red_flags`: one choice question per flag (yes / no), e.g. prepayment_only, stock_photos, for_parts
- `same_item(target, comparable)`: yes / no. Used to clean the comparable set.

Seller replies (buy side):
- `intent`: accepted / counter / question / refused / unavailable / unclear

Buyer messages (sell side):
- `intent`: question / offer / lowball / ready_to_buy / scam / spam / unclear
- `scam_signals`: link_to_payment / courier_link / off_platform_payment / overpayment / none

### 5.3 Validation

- Every output is validated against the section schema with Pydantic. Failure → `needs_review`, never a move.
- Extracted numbers must be consistent: for example, a counteroffer price must appear in the message text, and
  battery % must be between 0 and 100.
- Results are cached by `(listing_id, content_hash, question, model_version)`. Unchanged listings are never
  re-evaluated.
- There is a daily budget cap per provider. When it is hit, evaluation pauses and an alert is sent; nothing is guessed.

### 5.4 Evaluation before go-live

`flipboard eval` runs the decision layer against `tests/labelled/*.jsonl`, about 50 hand-labelled listings and 30
replies per section, mostly in Lithuanian. It reports accuracy per question, a calibration table (do 0.9 answers turn
out right about 90 % of the time?), and latency and cost. Run it before enabling a section and before changing a
model version.

## 6. Valuation

```
target  = section resale estimate (conservative percentile of matched comparables, other sources applied)
ceiling = min(new retail, refurbished price)          if available
target  = min(target, ceiling × section_ceiling_factor)
floor   = max(real_or_expected_cost + min_profit, quick_sale_price)
quick_sale_price = P15 of matched comparables − channel fees   ("what it sells for fast"; no buyback source)
profit  = target − ask_or_cap − costs_est
costs_est = section defaults (transport, packaging, channel fees) — configurable
```

- Minimum comparables per section (default 5). Fewer → `insufficient_data` → `needs_review`, never `candidate`.
- Comparables are matched on extracted identity fields and filtered by Jev `same_item`, with the existing
  `bargain.py` outlier and placeholder removal on top.
- Calibration: `profit_real − profit_est` per section is tracked. A per-section correction factor is computed from
  `done` cards once at least 10 exist.

## 7. Selling

### 7.1 Pricing

- Resale approval drafts default to `round(target × 0.85)` on both marketplaces. A price below `floor` requires
  explicit human approval. The legacy generated-text path uses `target × 1.05` and remains floor-clamped.
- Repricing schedule (code): if there is no `ready_to_buy`/`offer` inquiry within N days (tech 5, shoes 10), drop the
  price by X % (tech 5 %, shoes 7 %). It never goes below `floor`. Each step is a proposal you apply on the channel; the
  card tracks whether it was applied.
- Past `max_days_held` → `liquidate`: notify and set the price to the quick-sale price.

### 7.2 Publishing

- Items you own and still sell (bought → drafted, listed, liquidate) receive local resale drafts automatically.
  Original descriptions, source attributes and ordered photos are preserved; images are archived as files.
  Title, price and category are shared. Skelbiu uses the original description and photos; Vinted gets its own
  description (paraphrased once by the worker, editable, never overwritten once you typed it) and its own photo
  selection, because Vinted flags reused text/photos as duplicates. You can upload your own photos (re-encoded,
  EXIF removed); Vinted switches to them. Each platform has its own drag-to-order photo list.
- An uncertain attempt can be resolved with the live URL, or, after you checked the marketplace, as "not
  published", which also clears it in the publishing registry so a newly approved attempt is allowed.
- The card provides category/condition/parcel controls and real attribute choices inspected from the browser.
  A human approves an immutable snapshot for each selected platform. Only then does the worker call the
  platform MCP's `prepare_listing` and `publish_listing` tools.
- Skelbiu and Vinted use their normal authenticated browser forms. A successful item page is verified and its
  URL recorded independently. The first success moves an owned card to Listed. Safe failures can be corrected
  and approved without reposting a successful channel. Ambiguous submissions are never automatically retried.
- `resale_drafts` stores editable previews/media; `resale_publications` stores approvals/results. A separate
  durable publishing registry suppresses duplicate attempts across MCP process restarts. Other channels remain manual.

### 7.3 Inquiries

- Buyer messages are read from the Skelbiu messenger by the worker and classified by the decider.
- `scam` / any `scam_signals` → card banner, no draft reply, Discord alert. Never click links.
- `lowball` (offer < floor) → an automatic polite decline draft. It does not count as a "serious inquiry" for
  repricing.
- `offer ≥ floor` / `ready_to_buy` → surfaced to you with a draft reply.
- `question` → a draft answer generated from the card facts. You send it (phase 1).

### 7.4 Double-sale protection

`reserved` creates a delist task for every other live channel. The card shows a red banner until every task is
confirmed, and `done` is blocked until then.

## 8. Notifications (Discord)

- Reuses the existing nanobot Discord bot token and offers channel. Messages are posted with the REST API
  (outbound only), so no public endpoint and no gateway connection are needed. Only the worker posts deal notifications; nanobot stops posting offers.
  Optional extra channels: one per section, plus `#alerts`.
- Sent through an outbox table: `(id, card_id, kind, idempotency_key, payload, status ∈ pending/sent/uncertain, attempts)`.
  Each message carries a nonce derived from the idempotency key with `enforce_nonce`, so Discord drops duplicates;
  an `uncertain` delivery is checked against the channel history (by nonce) before any retry.
- Notify on: agreed, lost, scam detected, liquidate, buyer offer ≥ floor, health alerts, daily digest.
- Never notify on: unchanged results, internal errors (those go to health), counteroffers in progress.
- Buttons are used where safe: "Approve at cap X" and "Mark sent". They map to human transitions and are
  authenticated by Discord user ID.

## 9. Nanobot integration (MCP)

Nanobot runs on the same VPS and reaches `http://127.0.0.1:8001/mcp` with a bearer token through
`flipboard agent-bridge`, a stdio MCP server it starts itself (nanobot's SSRF guard refuses loopback HTTP MCP URLs, and
whitelisting loopback would open every local service to its web tools). The agent server is a separate app with no
human routes. Nanobot keeps skelbiu-mcp's `prepare_message`/`send_message` (same fixed code as the worker; a send needs
the user's approval of the exact text in chat), but card negotiations go through the board, where only the worker
sends.

| Tool | Allowed |
|---|---|
| `list_board(section?, stage?)`, `get_card(id)`, `get_stats()`, `get_health()` | yes |
| `start_search(section, keywords, price_min, price_max, only_new, save_as_watch)` | yes |
| `add_note(card_id, text)` | yes |
| `propose(card_id, action, params, reason)` → appears in the board's "Proposals" list | yes |
| any stage move, setting caps, sending messages, marking bought/sold | **no** |

Nanobot reads untrusted text (listings and messages), so its token is treated as untrusted. A prompt injection can
at most create a proposal that you then reject.

## 10. Access and security

- Tailscale on the laptop and the VPS. An ACL allows only the laptop to reach the VPS. VPS key expiry is disabled.
- `tailscale serve --bg 8000` serves `https://<vps>.<tailnet>.ts.net` with an automatic certificate.
- The app binds `127.0.0.1` only and trusts the `Tailscale-User-Login` header, which must match a configured login.
  That login gets the `human` role. There is no separate password.
- Nanobot token: random, stored in a file with mode 0600, `agent` role only.
- Public firewall: deny all incoming traffic. SSH goes over Tailscale only. The provider console is the emergency
  fallback.
- Secrets (skelbiu session, Discord token, OpenRouter key) are stored in `/etc/flipboard/env` (0600) and loaded by
  systemd. Nanobot never sees them.
- CSRF token on board forms; `Host` header checked.
- Header forging: any local process that can reach `127.0.0.1:8000` could send a fake `Tailscale-User-Login`.
  `deploy/setup.sh` adds an iptables owner rule so the nanobot user cannot connect to port 8000; nanobot only
  reaches the agent port 8001. Run nanobot as its own user.

## 11. Health and failure handling

Health strip at the top of the board: last successful scan, last chat check, parse errors (24 h), decision failures
(24 h), outbox backlog, LLM/Jev spend today.

| Failure | Detection | Response |
|---|---|---|
| skelbiu HTML change | 0 results on a normally busy search, or parser exceptions | health alert; the search is marked failed, not "no results" |
| Cloudflare block | `BlockedError` | exponential backoff, alert after 3 in a row |
| Worker dead | healthchecks.io ping every tick; external alert if missed for 2 h | systemd restart |
| Messaging session expired | read fails | cards → `chat_check_status = unchecked`; one alert |
| Model output invalid / low confidence | validation | `needs_review` |
| Provider outage / budget hit | errors, spend counter | pause evaluation, alert, switch to fallback decider if configured |
| Crash mid-send | outbox `uncertain` | verify before retry |
| DB loss | — | nightly `sqlite3 .backup` copied off-site; restore tested once |

## 12. Data model (SQLite, new tables)

`sections`, `search_jobs` (params, status, started/finished, found/new counts, error), `cards`, `card_events`,
`channels`, `delist_tasks`, `proposals`, `outbox`, `decisions_cache`, `health_events`.
The existing `listings`, `price_history`, `watches`, `watch_listings` tables stay and remain the observation store.

## 13. Board UI

- Section tabs (Tech · Shoes · LEGO · +), a health strip, a dashboard row (money tied up, realised profit this month,
  average days held, ROI per section, predicted-vs-real gap), and a "+ New search" panel (keywords, min/max €, only new,
  save as watch).
- Three lanes: Acquire · Prepare · Sell. Columns owned by you are highlighted. Dragging is allowed only for human
  transitions; anything else snaps back with the reason.
- Card: title, photo, key facts, ask/target/floor, profit (worst-case for tech), comps n + confidence, flags, days held.
- Discarded cards are collapsed with their reason, so the filter can be audited.
- Stack: FastAPI, Jinja + htmx, SortableJS. No SPA build step.

## 14. Build order and status

1. **Engine** — done: schema, `move()` + transition table, card events, section config loader (`tests/test_engine.py`).
2. **Acquire, Tech only** — done: search jobs + worker, regex extraction, `CodexDecider` (batched questions, cached,
   daily budget), valuation, board UI with drag and drop, card panel, "+ New search" (`tests/test_acquire.py`,
   `tests/test_web.py`). Tested live on skelbiu.lt ("iphone 13", 48 listings → 2 candidates).
3. **Jev:** `JevDecider`, the labelled eval set, the `flipboard eval` command; switch decisions once eval passes.
   `flipboard eval` exists; labelled data and `JevDecider` are open (need an OpenRouter key).
4. **Buying flow** — done: messaging through the logged-in browser (`skelbiu_mcp/messaging.py`, rewritten for the
   messenger panel; tested offline and read-tested live), send approval + verified delivery, reply classification,
   counter drafts, listing-gone check (`src/flipboard/chat.py`, `tests/test_chat.py`, `tests/test_messaging.py`).
   Not yet tested live: an actual send (needs a real offer you approve).
5. **Prepare + Sell lanes:** checklists, re-valuation, drafts (Codex), channels, delist tasks, repricing proposals,
   liquidation, dashboard, buyer inquiries (scam/lowball/offer/question) — done.
6. **Deploy** — done (Ubuntu 24.04) on 2026-10-21: `flipboard` system user, `/opt/flipboard`,
   `/etc/flipboard/env`, units `flipboard-web`, `flipboard-worker`, `flipboard-firewall` (rejects uid `user`, which
   runs nanobot, on port 8000), Codex CLI system-wide, nanobot's config has the `flipboard` MCP entry.
7. **Shoes**, then re-enable **LEGO** (BrickLink source).

## 15. Decisions and open questions

Decided (2026-10-20):
- Jev: via OpenRouter (`typesafe/jev-1.13`).
- LLM: GPT-6.1 (`gpt-6.1-sol`), low reasoning effort, through the Codex CLI with the existing ChatGPT login.
- Tech floor: market-based quick-sale price (P15 of comparables), not a buyback service.
- Discord: reuse the existing bot.
- No bookkeeping export.

Decided (2026-10-21):
- One server: nanobot, its Chrome and the worker run on the same machine.
- Messaging: there is no separate messaging MCP; skelbiu-mcp's messaging module drives nanobot's logged-in Chrome.
  The worker imports it directly. Nanobot keeps its own skelbiu MCP for now (its old messaging tools are broken by
  the messenger redesign; remove them or update that install when you want nanobot fully out of messaging).

Open:
1. Is the OpenRouter response for Jev returning probabilities? This needs one test call with your key.
