# 10. How it works

For anyone who wants to understand or change the code.

---

## The big picture

```
                     ┌──────────────── Raspberry Pi ─────────────────┐
Nasdaq screener ───▶ │ all ~7,000 prices, every minute               │
Yahoo Finance   ───▶ │ charts, 1-year history, company profiles      │──▶ browsers (index.html)
Finnhub (opt.)  ───▶ │ live trades for up to 45 stocks               │      on any device
                     │ price alerts, checked every 10 s              │──▶ ntfy.sh ──▶ phones
                     └───────────────────────────────────────────────┘
```

There are only two code files:

| File | What it does |
|---|---|
| `server.py` | A Python web server using the standard library plus `requests` and `websocket-client`. It downloads data, streams live trades, checks alerts, and serves the website and a JSON API on port 8000. |
| `index.html` | The whole website in one file (HTML, CSS and JavaScript). It uses [Chart.js](https://www.chartjs.org/) for charts. |

And one helper: `setup-autostart.sh` creates a **systemd** service (`/etc/systemd/system/stocktracker.service`) so the tracker starts on boot and restarts if it crashes.

## What runs inside `server.py`

`server.py` runs several jobs at the same time (threads):

| Job | What it does | How often |
|---|---|---|
| **Prices** | Downloads every US stock's price, change, market cap, sector and volume from Nasdaq's public screener in one request. If that fails on the first start, it falls back to Nasdaq's symbol lists (names only). | Every 60 seconds |
| **History crawl** | Downloads one year of daily prices from Yahoo for each stock, biggest companies first, plus the company profile (CEO, employees, website). It saves to `history.json` and `profiles.json` so it resumes after restarts, and pauses 2 minutes if Yahoo says to slow down. | One stock every ~0.6 s; each stock refreshed about once a day |
| **Live prices** | Keeps a WebSocket open to Finnhub and subscribes to the stocks people are looking at: index funds first, then what's on screen, then alert stocks. Drops stocks 30 s after nobody looks at them, and reconnects automatically. | Continuous |
| **Alerts** | Checks every alert against the latest price and sends notifications through ntfy.sh | Every 10 seconds |
| **Web server** | Serves `index.html` and the API below | On request |

## How the smart search works (`smartsearch.py`)

The search box finds what you meant, even if you misspell a company (`Teslla`), a ticker (`TLSA`) or a CEO (`elon mosk`). It does it in three steps.

**1. Clean up both sides.** Nasdaq writes names like "Coca-Cola Company (The) Common Stock". The search lowercases everything, ignores punctuation, treats "&" and "and" the same, and drops words like "Inc", "Corp", "The" and "Common Stock". So `the coca-cola company` and `Coca Cola` both become `coca cola`. If that matches a company, a ticker or a CEO, you get those results straight away.

**2. Find words spelled almost the same.** If there are fewer than 5 matches, the search looks for close spellings among every ticker, every word of every company name and every CEO name it knows (about 30,000 words). Checking all of them letter by letter would be slow on a Pi, so it uses two shortcuts to find likely ones first:
- **3-letter pieces:** `tesla` is made of `^te`, `tes`, `esl`, `sla`, `la$`. A misspelling like `teslla` shares most of those pieces.
- **One letter left out** (the trick a fast spell checker called *SymSpell* uses): for short words like tickers, `tlsa` and `tsla` both become `tla` when one letter is left out, so one-typo mistakes always meet.

**3. Rank them with a little AI: a "noisy channel" model.** This is the idea early spell checkers and search engines used for "Did you mean…". For each possible stock, it multiplies two things:

```
how likely you meant this stock  =  how likely that typo is   ×   how likely you were looking for this stock
                                    (the typo model)              (the popularity model)
```

- **The typo model** knows which mistakes people really make. Each change costs 1, but common slips cost less: a key right next to the correct one (`r`/`t`) 0.5, two letters swapped (`tesal`) 0.6, a letter typed twice or a double letter typed once (`teslla`) 0.5. Every extra mistake makes a stock about 12 times less likely.
- **The popularity model** prefers big companies (searching `appl` is more likely to mean Apple than a tiny company), and it **learns**: when you pick a result, the Pi remembers it in `search_memory.json`. Next time you type the same thing, that stock comes first, marked "⭐ You picked this before". The memory stays on your Pi.

Close spellings show up under **"Did you mean…"**. Brand names (Google, YouTube, Facebook, Instagram, WhatsApp, Snapchat) also find the company that owns them, even when misspelled (`goggle`).

Tested with 44 searches on a list of over 5,000 companies with CEO names: misspelled names, tickers, brands and CEOs, plus correctly spelled ones. All 44 found the right stock, each in under 20 ms (the first search after starting takes a little longer while the word index is built).

## How the % changes are worked out

- **1D:** from Nasdaq's numbers. With live prices, it's `live price ÷ yesterday's close − 1`, where yesterday's close = Nasdaq price − Nasdaq change.
- **1W, 1M, 6M:** compared with the close 5, 21 and 126 trading days ago, from the saved history.
- **YTD:** compared with the last close of the previous year.
- **1Y:** compared with the first close in the 1-year history.

## The API

All endpoints return JSON. Only `/api/alerts` and `/api/search/learn` accept POST, and only with `Content-Type: application/json`, so other websites can't change your alerts from someone's browser.

| Endpoint | Returns |
|---|---|
| `GET /` | The website (`index.html`) |
| `GET /api/status` | Number of stocks, last update, history progress, live status |
| `GET /api/screener?q=&sector=&mincap=&maxcap=&sort=&order=&offset=&limit=&symbols=` | Filtered and sorted stocks (max 200 per page) |
| `GET /api/sectors` | Today's change per sector, weighted by market cap |
| `GET /api/market` | The four index cards |
| `GET /api/search?q=` | Up to 15 matches by ticker, name or CEO, including close spellings (`"fuzzy": true`) and ones you picked before (`"learned": true`) |
| `GET /api/quote?symbol=` | One stock: price, changes, stats and profile |
| `GET /api/chart?symbol=&range=` | Chart points for `1d`, `5d`, `1m`, `6m`, `ytd`, `1y`, `5y` or `max` |
| `GET /api/live?symbols=` | Latest prices for the stocks on screen. Also tells the Pi which stocks to stream. |
| `GET /api/alerts?symbol=` | Your alerts, recent notifications and the ntfy topic |
| `POST /api/search/learn` | `{"q", "symbol"}`: you picked this stock after typing this, so suggest it first next time |
| `POST /api/alerts` | `{"action": "add", "symbol", "kind": "above"\|"below"\|"move", "value"}`, `{"action": "delete", "id"}` or `{"action": "test"}` |

## Settings you can change

Near the top of `server.py`:

| Setting | Default | Meaning |
|---|---|---|
| `PORT` | `8000` | The website's port |
| `SCREENER_REFRESH` | `60` | Seconds between full price downloads |
| `LIVE_MAX` | `45` | Max stocks to stream live (Finnhub's free limit is 50) |
| `LIVE_IDLE` | `30` | Seconds before an unwatched stock stops streaming |
| `CRAWL_DELAY` | `0.6` | Seconds between history downloads |
| `HISTORY_MAX_AGE` | `20 * 3600` | Re-download a stock's history after this many seconds |
| `ALERT_CHECK` | `10` | Seconds between alert checks |

After changing one, run `sudo systemctl restart stocktracker`. Note that `git pull` may conflict with your changes; run `git stash` before pulling and `git stash pop` after.

## Files the Pi creates

| File | Contents | In git? |
|---|---|---|
| `finnhub_key.txt` | Your Finnhub API key | ❌ Ignored, private |
| `alerts.json` | Alerts, notification log, ntfy topic | ❌ Ignored, private |
| `history.json` | Reference prices for each stock | ❌ Ignored |
| `profiles.json` | Company profiles | ❌ Ignored |
| `search_memory.json` | Which stock you picked after typing something (up to 1,000 searches) | ❌ Ignored, private |
| `venv/` | Python packages | ❌ Ignored |

## Data sources and rules

| Data | Source |
|---|---|
| Prices for all US stocks | Nasdaq's public stock screener |
| Charts, history, company profiles, index values | Yahoo Finance |
| Live trades (optional) | [Finnhub](https://finnhub.io) WebSocket (free plan) |
| Phone notifications | [ntfy.sh](https://ntfy.sh) |

These free sources are meant for **personal use**. Run your own copy for yourself and your household, and don't put it on the public internet.
