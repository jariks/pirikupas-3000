# Pirikupas 3000

A self-hosted kanban board for flipping second-hand electronics in Lithuania. It watches
[skelbiu.lt](https://www.skelbiu.lt) and [Vinted](https://www.vinted.lt), works out what each listing should resell for,
pings you when the margin is good, helps negotiate, and tracks the item until it is sold.

**You approve every purchase and every opening message.** Code decides prices and stage changes; the AI model only
answers narrow questions and words messages.

![The board: listings move from Found to Done](docs/images/board.png)

*All screenshots show the built-in demo with invented listings, sellers and prices.*

## Try it in a minute

Needs [uv](https://docs.astral.sh/uv/). The demo uses no accounts, sends nothing and deletes its data when you stop it.

```bash
git clone https://github.com/jariks/pirikupas-3000 && cd pirikupas-3000
uv run python scripts/demo.py     # http://127.0.0.1:8000
```

## How it works

1. **Search.** The worker checks Skelbiu and Vinted for new listings.
2. **Evaluate.** It reads each listing, compares it with similar ones and estimates the profit. Weak or risky listings are
   discarded with the reason.
3. **Alert.** Good margins are posted to Discord.
4. 👤 **You approve** the price cap and the first message.
5. **Negotiate.** Replies are read and answered within your cap, by you or by the AI.
6. 👤 **You buy** and inspect the item.
7. **Prepare.** The app drafts the listing: text, photos and price.
8. 👤 **You approve** publishing.
9. **Sell.** The board tracks the item until it is sold and records the real profit.

## Features

### Finding deals

- Saved searches repeat on an interval, on Skelbiu, Vinted or both.
- Each listing is checked for model, storage, condition, battery health and warning signs such as iCloud lock, replica or
  prepayment.
- The resale estimate comes from similar listings, on the conservative side (35th percentile). Too few comparables means
  the card waits for your review instead of guessing.
- Offers that look too good to be true are discarded as likely scams. Every discard keeps its reason.

### Approving and negotiating

<img src="docs/images/card.png" align="right" width="330" alt="Card panel: valuation, seller profile, price caps and the first message">

- A candidate opens with its valuation, the seller's profile, suggested price caps and a drafted first message.
- Seller replies are read from the chat and classified: accepted, counter-offer, question, refused.
- You can let the AI negotiate a single card. Code picks every price and never goes above your cap; each reply is checked
  again before it is sent, and the number of replies is limited.
- Messages are sent once and then looked up in the chat. If delivery is unclear, the board asks you instead of resending.

<br clear="right">

<details>
<summary>Screenshot: a negotiation in progress</summary>
<img src="docs/images/negotiation.png" width="420" alt="Chat with a seller, their counter-offer and a suggested reply">
</details>

### Preparing and selling

![Prepare and Sell lanes](docs/images/sell.png)

- Checklists for inspection, factory reset and photos before an item can move on.
- One editable draft for Skelbiu and Vinted, with separate text and photo order for each site.
- Publishing happens only after you approve the exact text, photos and price.
- When an item is reserved, the board reminds you to take down the other listing.
- The board compares real profit with the estimate.

### Market research

![Market page: supply, demand, time to sell and margin per product](docs/images/market.png)

Follows listings of 77 products to measure what is worth flipping at all: supply, sales per week, days to sell and
margin. [How the numbers are calculated](docs/MARKET.md).

### On your phone, and just for fun

| Phone layout | LARP mode: same buttons, sillier labels |
|---|---|
| <img src="docs/images/mobile.png" width="230" alt="Phone layout of the board"> | <img src="docs/images/larp.png" width="620" alt="Science-fiction skin of the board"> |

## What works today

Status in December 2026, from the author's own server.

| Part | Status |
|---|---|
| Skelbiu search, evaluation, saved searches | ✅ Runs every day |
| Vinted search | ✅ Runs every day, but Vinted sometimes blocks or limits it; the board shows when |
| Discord deal alerts | ✅ Runs every day |
| Market research (Skelbiu) | ✅ Runs every day |
| Backups, connection checks, status bar | ✅ Runs every day |
| Messaging sellers and AI negotiation | 🟡 Works; used on only a few real deals so far |
| Publishing to Skelbiu | 🟡 Works; one real listing so far |
| Publishing to Vinted | 🟡 Built; the one real attempt could not be confirmed automatically |
| Buyer messages, reservation and sale steps | 🧪 Covered by tests, not yet proven on real sales |
| Agent access over MCP | 🧪 Built and tested, little real use |
| Shoes and LEGO rules | ⏸️ Profiles exist, switched off |

The offline test suite has over 600 tests.

## Integrations

| Service | Used for | How it connects |
|---|---|---|
| **Skelbiu.lt** | Search, chat, publishing | Web pages for search; your own logged-in Chrome for chat and publishing |
| **Vinted** | Search, chat, publishing | A separate Vinted MCP server (not included) plus the same Chrome |
| **OpenAI Codex CLI** | Reading listings, classifying replies, wording messages | Your ChatGPT login; the model is chosen in Settings |
| **Discord** | Deal alerts with *Approve & send* and *Dismiss* buttons, daily digest | Bot token |
| **MCP clients** (Claude Code, Claude Desktop, nanobot) | Search and judge Skelbiu listings; read the board and propose actions | Two MCP servers: `skelbiu-mcp` and `flipboard agent-bridge` |
| **Tailscale** | Private access from your own devices | `tailscale serve`; the board is never public |
| **healthchecks.io** | Alert when the server dies (optional) | Ping URL |

An agent connected to the board can search, add notes and make proposals. It cannot move cards, set prices or send
messages from the board.

The Skelbiu MCP server also works on its own: [tools and setup](docs/SKELBIU_MCP.md).

```bash
claude mcp add skelbiu -- uv run --project /path/to/pirikupas-3000 skelbiu-mcp
```

## Run it for real

```bash
uv sync
codex login                                        # model decisions
uv run flipboard search "iphone 13" --max 400      # queue a search
uv run flipboard worker --once                     # fetch and evaluate
FLIPBOARD_DEV=1 uv run flipboard web               # http://127.0.0.1:8000
```

`FLIPBOARD_DEV=1` turns off the login check, so use it only on your own computer. For a server, follow
[OPERATIONS.md](docs/OPERATIONS.md).

## Built with

Python 3.12, FastAPI, htmx, SQLite, Playwright and the MCP Python SDK. No front-end build step. The Python package and
commands are called `flipboard`, the project's earlier name; it has no connection to the Flipboard news app.

## Documentation

- [Usage](docs/USAGE.md): settings, alerts, negotiation, resale
- [Market research](docs/MARKET.md): metrics and method
- [Skelbiu MCP server](docs/SKELBIU_MCP.md): tools, scoring, configuration
- [Deployment and operations](docs/OPERATIONS.md): install, backups, firewall, monitoring
- [Specification](docs/SPEC.md): the original design

## Please note

This is a personal project, not affiliated with Skelbiu.lt or Vinted. It reads their websites, so a site change can break
it. Keep request rates low and check each site's terms before you use it.
