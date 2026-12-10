# eBay posting automation (v2)

Photograph an item on your phone and get back a reviewed eBay listing in a bulk-upload CSV.

```
phone photos ─► identify (Claude vision) ─► price (eBay comps + web research) ─► describe ─► review/approve ─► eBay CSV
                       photos published to Cloudflare R2 for eBay to fetch ──────────────────────────────┘
```

Books are the first category (Books 261186, Antiquarian & Collectible 29223). Other kinds
of items are added as category profiles in `lister/categories.py`.

## Setup (Windows, Python 3.11+)

```powershell
python -m venv .venv
.venv\Scripts\pip install -e ".[dev]"
copy config.example.toml config.toml   # seller defaults, R2 bucket, models
copy .env.example .env                 # API keys
```

Fill in `.env` with these keys:

| Key | Where it comes from | Used for |
|---|---|---|
| `ANTHROPIC_API_KEY` | console.anthropic.com | identify, price analysis, web research, description |
| `R2_ACCOUNT_ID`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY` | Cloudflare dashboard → R2 → Manage API tokens (Object Read & Write) | publishing listing photos |
| `EBAY_CLIENT_ID`, `EBAY_CLIENT_SECRET` | developer.ebay.com → production keyset | Browse API active-listing comps |
| `LISTER_ACCESS_TOKEN` | any long random string | lets your phone use the web UI |

**R2 bucket:** create the bucket and connect a custom domain to it (R2 → bucket →
Settings → Custom Domains). Then set `[r2].public_base_url` to that domain. The `r2.dev`
URLs work for testing, but Cloudflare rate-limits them and says not to use them in
production.

## Two ways to run the AI steps

Identify, price and describe can run in either of two modes. Choose with `[pipeline] llm` in
`config.toml`.

- **`agent`: a Claude Code or Codex session does the work on your subscription.** It does not
  use Anthropic API credit. Open a session in this folder and say, for example, "process the
  queue", "reprice my live listings" or "rewrite listing 177413428830".
  - The session follows [AGENTS.md](AGENTS.md); `CLAUDE.md` points Claude Code there.
  - It reads the photos itself and researches prices with its own web tools, giving more
    weight to rare-book dealers.
  - It returns JSON through `python -m lister agent ...`. The same checks and post-processing
    run as in API mode.
  - It never publishes or reprices without your go-ahead.
- **`api`: the background worker calls the Anthropic API.** Items are processed as soon as
  you queue them. This mode needs `ANTHROPIC_API_KEY` with credit.

### Multi-agent listing runs (agent mode)

In agent mode the session acts as an **orchestrator** and hands each book to a team of role
agents:

```
edition ─► condition ─► pricing ┐
                     └► description ┴─► assembly (code) ─► preview ─► your review
```

The parts of a run:
- **Roles:**
  - Each role has a fixed system prompt in `lister/roles/` and a JSON schema in `lister/crew.py`.
  - Each has a recommended model: Opus for edition and pricing, Sonnet for condition and
    description.
  - Claude Code agent definitions are in `.claude/agents/`; Codex ones are in `.codex/agents/`.
- **Code checks:** code enforces the rules that must hold whichever model ran the role:
  - the condition grade for the book's age (40 or more years is "older");
  - the title format;
  - the photo order;
  - the required price sources;
  - eBay's required fields.
- **Quality check:** the orchestrator checks the result against `lister/roles/checklist.md` and
  sends corrections back to the agent responsible.
- **Questions:** questions for you never stop the run. They are collected in the preview.

To start a run:
- **Claude Code:**
  1. Run `claude` in this folder. Run `claude --chrome` instead if the pricing agent should use
     Terapeak in your logged-in browser.
  2. Say "run the multi-agent listing on the queue".
- **Codex:**
  1. Run `codex` in this folder.
  2. Say the same thing.
  3. For the edition and pricing agents, set `model` in `.codex/agents/*.toml` to your strongest
     model.

Either way, the session follows [AGENTS.md](AGENTS.md) (Workflow A).

**Preview:**
- **Where:** `data/previews/listings.html`, rebuilt after every run. While `lister serve` is
  running it is also at `/preview`.
- **Each listing shows:** title, open questions, edition, condition, description, price with
  linked comps, then photos in listing order.
- **Menu:** a hamburger menu switches between new runs and a read-only snapshot of your live
  eBay listings. Refresh the snapshot with `python -m lister run snapshot`.

Live listings, including ones made in Seller Hub, are managed with `python -m lister ebay ...`:

| Command | What it does |
|---|---|
| `listings` | Lists your active listings |
| `reprice` | Changes the price; Best Offer thresholds follow |
| `end` | Ends the listing |
| `adopt` | Brings a listing under app control so it can be rewritten and re-published |

## Daily use

```powershell
.venv\Scripts\python -m lister serve
```

1. On your phone, open the printed `http://<pc-ip>:8765/?token=...` address. Your phone must be on the same Wi-Fi.
   To use it away from home, run a [Cloudflare Tunnel](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/) to the same port.
   This needs `LISTER_ACCESS_TOKEN` in `.env`: without a token the UI only listens on 127.0.0.1 and
   refuses requests that arrive through a tunnel or proxy.
2. Tap **+ New item**, then take photos: cover, spine, back, title page, copyright page, and any flaws.
   Add notes for anything the photos can't show. Tap **Done · next item**.
3. The background worker uploads the photos to R2. It then identifies the item, finds comparable listings, suggests a price, and writes the description.
4. Open each item under **Review**. Check the warnings, compare against the linked comps, edit anything that's wrong, then tap **Save & approve**.
5. Tap **Export N approved to eBay CSV** and upload the file at Seller Hub → Reports → Uploads.

### Publishing straight to eBay (instead of the CSV)

**Publish N approved to eBay** creates live listings through the Sell Inventory API. It uses your
business policies by the names in `[seller]`, an inventory location built from `location` and
`postal_code`, and the item's SKU as the eBay custom label. Publishing an item again revises its
live listing; it does not create a duplicate. The eBay item number is shown on the item page.

To set it up once:
1. Go to developer.ebay.com → Application Keys → **User Tokens** for the Production keyset.
   Add an eBay redirect URL with OAuth enabled.
2. Put its RuName in `.env` as `EBAY_RUNAME`.
3. Run `python -m lister ebay-login`, approve access in the browser, and paste back the URL you
   land on. This saves `EBAY_REFRESH_TOKEN`, which is valid for about 18 months. Revoke it any time
   in your eBay account settings.

Seller Hub can only make limited edits to listings created through the API, so revise them by
re-publishing from the app.

## Cross-posting to Facebook Marketplace and Craigslist

Neither site lets an individual seller post with software. Craigslist's terms allow posting only
through its own site and apps, and Meta's terms bar automated access to Facebook. So the app does
everything except the posting itself, and keeps track of where each item is up so nothing sells
twice.

1. **Post.** Once an item is approved or listed, its page has a **Post on Facebook Marketplace**
   and a **Post on Craigslist** panel. Each holds a shorter title, the local price (eBay price
   × `[channels] local_price_factor`, rounded to whole dollars), the matching condition, and the
   description as plain text without the shipping lines. Tap a field to copy it. **Save / share
   photos** hands the photos to your phone's share sheet in order; on a computer it downloads a
   zip instead. Then tap **I posted it**, with the post's link if you like.
2. **Sold on eBay.** While `serve` runs, the app checks eBay for new orders every
   `[sync] interval_minutes` (read only). A sold item moves to **Sold**, and the home page lists
   every Facebook or Craigslist post that still needs taking down. Set `[alerts] ntfy_topic` to
   get the same note on your phone through [ntfy](https://ntfy.sh).
3. **Local buyer.** **Local buyer coming: hold** withdraws the eBay listing until pickup.
   **Buyer fell through** puts the same listing back up. **Record local sale** marks it sold and
   ends the eBay listing if it is still up. Each of these changes your live eBay listing.

Items keep a short `Ref BK-…` line at the end of local posts, so you can find the item from a
buyer's message.

Command-line equivalents:

| Command | What it does |
|---|---|
| `python -m lister ingest <folder>` | Queues items from a folder. Each subfolder is one item, and an optional `notes.txt` in it becomes the item's notes. This replaces the old `batch-image-sets` flow. |
| `python -m lister process [SKU ...] [--steps identify,price]` | Processes queued or failed items without starting the server. |
| `python -m lister list [review approved ...]` | Lists items, optionally filtered by status. |
| `python -m lister export` | Writes the approved items to a CSV. |
| `python -m lister publish [SKU ...]` | Publishes approved items live on eBay through the API. |
| `python -m lister ebay-login` | Authorizes API publishing for your seller account, one time. |
| `python -m lister kit SKU [facebook\|craigslist] [--show]` | Writes the post kit (`listing.txt` and photos in order) to `data/kits/SKU/`. |
| `python -m lister posted SKU facebook --url <link>` | Records that you posted the item there. |
| `python -m lister sync` | Checks eBay for new orders (read only) and lists posts to take down. |
| `python -m lister takedown` | Lists sold items that are still posted somewhere. |
| `python -m lister ended SKU craigslist` | Records that a post was taken down. |
| `python -m lister hold SKU` / `release SKU` | Withdraws the eBay listing for a local buyer / puts it back. |
| `python -m lister sold SKU facebook [--price 18]` | Records a local sale and ends the eBay listing. |

Runtime data is kept in `data/` and is gitignored:
- `originals/`: your photos, never modified.
- `derived/`: resized JPEGs with GPS and other metadata removed.
- `lister.db`: the item records.
- `exports/`: the dated CSV files.
- `kits/`: Facebook and Craigslist post kits.
- `sync_state.json`: when eBay orders were last checked.

## How pricing works

For each item, the price step:
- collects **current eBay asking prices** from the Browse API, searching by ISBN and by a search query;
- runs a **Claude web-search pass** that looks for recent *sold* prices and dealer asking prices;
- passes both to Claude, which weights sold prices above asking prices, adjusts for edition and condition, and returns a suggested price, a range, and a rating for each comp.

The review screen links to every comp.

eBay no longer gives new developers access to sold-listing data: the Finding API's
`findCompletedItems` has been retired and Marketplace Insights is restricted. To add a
dedicated sold-comps provider, write a source in `lister/pricing.py` that returns
`Comp(source="ebay_sold", ...)` and list it in `[pricing].sources`.

## Layout

| Path | Contents |
|---|---|
| `lister/categories.py` | eBay categories, item specifics, condition IDs |
| `lister/identify.py` | step 1: vision cataloguing (structured output) |
| `lister/pricing.py` | step 2: comps sources and price suggestion |
| `lister/describe.py` | step 3: description writer and HTML renderer |
| `lister/export.py` | Seller Hub CSV columns and validation |
| `lister/pipeline.py` | step runner, background worker, export |
| `lister/channels.py` | Facebook / Craigslist post kits and where each copy is posted |
| `lister/sync.py` | eBay order sync, hold, release and local sales |
| `lister/photos.py` | photo normalization and R2 publishing |
| `lister/web/` | FastAPI and Jinja UI (capture, review, export) |
| `lister/crew.py` | multi-agent runs: role schemas, age and grade rules, briefs, corrections |
| `lister/assemble.py` | assembly: title, photo order, description HTML, checks |
| `lister/preview.py`, `lister/templates/` | the HTML preview and the live-listing snapshot |
| `lister/roles/` | fixed role prompts and the orchestrator checklist |
| `.claude/agents/`, `.codex/agents/` | role agent definitions (model, effort) |
| `legacy/` | the v1 scripts and workbooks, kept for reference |

## Tests

```powershell
.venv\Scripts\python -m pytest
```

The tests stub out the Claude and eBay calls, so they cost nothing to run. GitHub Actions runs
them on every push (`.github/workflows/tests.yml`).
