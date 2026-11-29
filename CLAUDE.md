# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A single-process bot that watches a list of Facebook groups (Florence/Prato area "free stuff" groups) for new posts matching keywords, and sends a Telegram alert when a match is found. It works by driving a real Chrome/Chromium instance with Selenium (there is no Facebook API involved) and scraping the top post of each group's feed.

## Running it

```bash
python main.py
```

- `start.bat` just runs the line above (used when launching on Windows).
- On first run, Chrome opens on the first configured group and the script pauses ~10s for a manual Facebook login; the session persists in the `chrome_profile/` directory (gitignored) so subsequent runs stay logged in.
- No `requirements.txt` exists; dependencies observed in code are `selenium`, `requests`, `psutil`.
- `main.py` hardcodes `options.binary_location = "/usr/bin/chromium"` and `Service("/usr/bin/chromedriver")`, i.e. it currently targets a Linux host (e.g. a Raspberry Pi — see commit "modifiche per rpi") even though development happens on Windows. Adjust these paths when running locally on Windows, or run it in the environment it's deployed to.
- There are no tests and no linter configured in this repo.

## Configuration files (all loaded/reloaded at runtime, not hardcoded)

- `groups.json` — list of `{name, url}` Facebook groups to monitor.
- `keywords.json` — words that trigger an alert when found in a post's text (case-insensitive substring match).
- `bad_keywords.json` — words that suppress an alert even if a keyword also matched (e.g. `"cerco"`, to skip "wanted" posts vs. "giving away" posts).
- `keywords.json` and `bad_keywords.json` are re-read from disk on every monitoring loop iteration (`reload_keywords()`), so they can be edited live without restarting the bot. `groups.json` is only read once at startup.
- `alerted_posts.json` — persisted set of post IDs already alerted on, used to avoid duplicate Telegram messages across restarts.
- `secrets.ini` (`[telegram] bot_token`) holds the bot token. Subscribed chats and their per-chat keywords live in `chats.json` (managed via Telegram commands /subscribe, /add, /remove, /keywords, /clear); `keywords.json` is only the default list given to new subscribers.

## Architecture: the scraping pipeline (`main.py`)

The core loop (`main()`) opens each group URL in turn, forces chronological sorting, and inspects only the single top post each cycle — it does not paginate or scroll. Per group, per cycle:

1. **Navigate**: `build_group_url()` appends `sorting_setting=CHRONOLOGICAL&locale=it_IT` to the group URL; `select_new_posts()` additionally tries to click Facebook's own sort-order UI ("Nuovi post") as a fallback, because the URL param isn't 100% reliable.
2. **Extract**: `get_top_post()` grabs the element `div[aria-posinset="1"]` and reads its `.text`.
3. **De-noise the raw text**: Facebook interleaves invisible Unicode formatting characters and scrambled single-character tokens into post text/timestamps specifically to defeat scrapers. This is handled by a chain of text-cleanup functions, in order:
   - `clean_facebook_text()` — strips Unicode categories `Mn`/`Me`/`Cf` (combining marks, enclosing marks, format chars).
   - `split_header_and_body()` / `looks_like_noise_segment()` — the post text looks like `<author><scrambled time>·<real content>`; this walks `·`-separated segments consuming everything that "looks like noise" (known UI labels like "Segui", or long runs of single-character tokens) until it finds the real body.
   - `extract_author()` — pulls the human author name out of the header using the same single-character-run heuristic.
   - `clean_description()` — trims the trailing UI footer (Mi piace/Commenta/Condividi), any embedded comment preview (which has its own name + relative-time pattern via `COMMENT_PREVIEW_RE` — relative times like "3 min" change between checks even for an unchanged post, which would otherwise defeat the dedup logic below), and trailing reaction/comment counters.
   
   If you need to adapt this to Facebook DOM/markup changes, the fragility is concentrated in these functions — the CSS selector (`div[aria-posinset="1"]`) and the sort-menu text hints in `select_new_posts()` are the other two spots likely to break first.
4. **Identify & dedupe**: `parse_header_meta()` splits the header into author / location ("si trova a") / relative time ("2 minuti fa", display only) / absolute publish date ("Venerdì 6 novembre 2026 alle ore 09:06", stable). The relative time must never end up in any ID: it changes every minute and used to cause the same post to be re-alerted repeatedly. `build_post()` produces `display_text` (text minus photo alt-text / UI noise) and `norm_text` (normalized, for comparison).
5. **Filter & alert**: `process_top_post()` requires a per-chat keyword match (`chats.json`), no shared `BAD_KEYWORDS` match, and no previous alert for the same chat according to `is_duplicate()`: same post URL, or same author + same publish date, or same author + similar text (`texts_match()`: containment or `SequenceMatcher` ≥ 0.85, also across different groups to suppress cross-posts), or no author + same group + similar text. `alerted_posts.json` is a list of structured records (old string entries are migrated on load; records older than 60 days are dropped). The Telegram message (`build_alert_message()`, HTML parse mode) puts the sentence around the keyword on the first line so it shows in the phone's notification preview.

`last_seen_ids[group_url]` additionally skips reprocessing an unchanged top post (it's checked before the keyword filter is consulted).

Between full cycles over all groups, the loop sleeps `CHECK_INTERVAL` (30s) seconds, printing a `.` per second as a progress indicator.

`chiudi_chrome()` kills any process with "chrome" in its name at startup, to ensure a clean single Chrome instance under Selenium's control — be aware this affects any other running Chrome/Chromium processes on the machine.

## Alternative source: `--source graphql` (experimental)

`python main.py --source graphql` (default is `--source dom`, the pipeline above) reads posts from the JSON Facebook sends to the browser instead of the rendered DOM: `/api/graphql/` responses (found via Chrome's `performance` log, bodies fetched with CDP `Network.getResponseBody`) plus `<script type="application/json">` blobs in the page HTML. `check_group_graphql()` examines every post found (not just the top one), uses the real `post_id` as ID (`fb:<post_id>`, so old text-based keys in `alerted_posts.json` don't match), and skips posts older than `GRAPHQL_MAX_POST_AGE` (or, without a creation date, everything on the first pass of a group). The extraction in `_collect_posts()` is heuristic because the JSON format is undocumented; if it finds no posts, run with `--graphql-dump DIR` to save the raw JSON and adapt it.

### `--tabs` (experimental, implies `--source graphql`)

`python main.py --headless --tabs [--tabs-interval 30] [--workers N]` keeps one tab open per group and, every `--tabs-interval` seconds, reloads all of them together (`run_tabs_cycle()`/`tabs_worker_loop()`): drain the network log, start the navigation of every tab (small random jitter between them), then visit each tab in turn (`Page.bringToFront`, wait for load, read the JSON that belongs to it). The `performance` log may mix requests of several tabs, so `pending` is shared across the tab visits and each tab claims the request ids whose body it can read via CDP. Dead tabs are recreated on the next cycle. With `--workers N` the groups are split round-robin across N Chrome instances, each with its own tabs. Costs more RAM (one Facebook renderer per group). Facebook login/block detection and the adaptive-interval scheduler: login/block detection is shared with the other modes (`handle_graphql_result()`), the adaptive scheduler is not used here.

## Unrelated script

`fontanelli.py` is a standalone, unrelated one-off script (queries the Overpass API for public drinking fountains in Florence) — it has no connection to the Facebook monitor and isn't invoked by `main.py`.
