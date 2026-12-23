# Using Pirikupas 3000

`src/flipboard/` (shown in the UI as **Pirikupas 3000**; package, CLI, env vars and services keep the `flipboard` name) is a kanban app that runs the whole flip cycle on top of this package: search → evaluate →
buy → prepare → sell. The spec is in [docs/SPEC.md](SPEC.md).

Its **Market** page measures which products are worth flipping at all: supply, demand, time to sell and margin per
catalog product, from daily scans and follow-up checks of listings ([docs/MARKET.md](MARKET.md)).

```bash
uv run flipboard search "iphone 13" --max 400     # queue a search
uv run flipboard worker --once                    # run one worker tick (search + evaluation)
uv run flipboard market report                    # market research table (see docs/MARKET.md)
FLIPBOARD_DEV=1 uv run flipboard web              # board on http://127.0.0.1:8000, agent MCP on :8001
```

The board has user-managed tabs (e.g. iPhone, ThinkPad, Nintendo). Each tab uses one rule profile from
`src/flipboard/sections/` and has its own watches. **Settings** holds the model choice (default `gpt-6-luna` at max
effort, falling back to `gpt-6.1-sol` at low when Codex reports the main model unavailable), your home city (sellers
elsewhere first get an "is it still available, would you ship it?" message), and Skelbiu/Vinted logins. Logins are
encrypted with a key in `/etc/flipboard/secret.key` (outside the database). When the chat session expires, the worker
signs in again with the saved Skelbiu login, at most once every 6 hours.

**Vinted:** watches can search Skelbiu, Vinted or both. Vinted search, item details and sending go through the Vinted
MCP that nanobot uses (`deploy/setup.sh` installs a root-owned copy in `/opt/vinted-mcp`); Vinted chats are read from
the logged-in browser's own JSON endpoints. Vinted buyer costs (fee + shipping) are added to the valuation, and
comparables stay the Skelbiu resale market.

**Deal alerts:** a watch re-runs on its interval (default 30 min). When a listing becomes a candidate and its
expected resale price (`target_price`) is at least *Deal alerts → markup* above what you'd pay (default 25 %; Vinted
buyer costs included; 0 turns alerts off), the worker posts a 🔥 message to the Discord offers channel once. The message
links the listing and the card, with *Approve & send* and *Dismiss* buttons that do the same as the board. Set your
Discord user ID in Settings to be @-mentioned so your phone buzzes.

**Approving and auto-negotiation:** on a candidate you edit the caps (pre-filled to keep the minimum profit) and the
first message, then press *Approve & send*. With *Let the AI negotiate* ticked (per card; default in Settings), seller
replies are classified and answered automatically: code decides every price (halfway steps, never above the offer
cap), the model only words the message in the seller's language, and the text is checked again before sending. Each
card gets at most `max_auto_messages` automatic replies. On agreement the card moves to Agreed and buying is yours.
Vinted messages never ask about delivery; Skelbiu sellers who ship get your delivery details from Settings when you
copy them.

Model decisions go through the Codex CLI (`codex login` first). With `FLIPBOARD_MESSAGING=1` the worker also reads
Skelbiu chats and delivers messages you approved in the board (see SPEC §4.4). Deployment: `sudo bash
deploy/setup.sh` on the server, from the repo root; it is re-runnable for updates.

Nanobot connects through a stdio bridge (its SSRF guard refuses loopback HTTP MCP URLs):

```json
"flipboard": {"type": "stdio", "command": "/opt/flipboard/.venv/bin/flipboard", "args": ["agent-bridge"],
              "env": {"FLIPBOARD_AGENT_TOKEN": "<contents of /var/lib/flipboard/agent.token>"}}
```

## Resale approval

Mark an item **Bought** to have the worker prepare a resale draft, download the original photos into
`<database directory>/media/<card id>/`, and preserve the original description. The suggested asking price is
`round(target_price × 0.85)` on both Skelbiu and Vinted. An unknown target needs a price entered; a price below
the existing profit floor needs an explicit checkbox during approval.

Open the card's **Resell on Skelbiu & Vinted** section to edit the shared text/price, select the ordered photos,
and review each site's category, condition and attributes. Vinted source snapshots preserve the original
storage, colour, SIM lock and condition and exclude avatars/recommendations from the photo selection. Supply
the actual packed parcel size. **Save resale details**, then **Check listing forms** when changing categories.
These checks show the authenticated account and real available choices. **Approve & publish saved details**
queues immutable publication snapshots for the chosen sites. Inspection/preparation checklists remain available;
approving resale can publish directly from any owned stage.

The worker calls each platform's MCP tools, records verified live URLs independently, and moves the card to
Listed after the first successful publication. A failure on the other site stays visible. Safe pre-submission
failures have a Retry button. If every attempt is blocked, editing the details clears those safe failed jobs and
requires approval again. A timeout or interrupted submission waits for manual reconciliation; inspect your
wardrobe/ads and paste the existing listing URL. It never blindly republishes. Paid promotion/checkout,
CAPTCHA, verification and unavailable mandatory fields stop publication and show an error.

`integrations/vinted-mcp/` installs the same four listing tools into the existing Vinted MCP. Its TypeScript
extension invokes the shared Python browser adapter over stdin, without a shell. Set `VINTED_LISTING_PYTHON`
if Flipboard's Python is not at `/opt/flipboard/.venv/bin/python`; the installed interpreter must contain this
package. The publishing registry defaults to `publishing.sqlite3` beside `FLIPBOARD_DB`, or the service user's
`~/.local/share/marketplace-publishing/` outside Flipboard; override with `MARKETPLACE_PUBLISH_DB`. Keep that registry across deployments. Override the photo archive with
`FLIPBOARD_MEDIA_DIR`. Both MCPs use their existing CDP browser sessions and never export login storage.
