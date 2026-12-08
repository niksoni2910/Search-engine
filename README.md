# Finance / NPCI news crawler

Finds new finance and fintech news every hour (with a focus on NPCI),
downloads the articles, keeps only relevant ones, and saves each as a
Markdown file ready for llmwiki.

```
DISCOVER  Google News RSS searches + fixed RSS feeds (+ SearXNG, optional)
DEDUPE    skip links already seen; skip near-identical headlines
FETCH     download the page (polite: robots.txt, per-site delay)
EXTRACT   pull out the article text with trafilatura
FILTER    keyword match, context rules, junk words, age
CONTACTS  phone numbers, emails, UPI IDs, scam websites (full values retained)
SAVE      wiki_inbox/raw/YYYY/MM/DD/<slug>.md with front matter
```

## 1. Setup (once)

Needs Python 3.10 or newer on Windows.

```
cd C:\Users\AI\Downloads\finance-news-crawler
setup.bat
```

## 2. Try it

```
run_tests.bat                    offline self-test (no internet), ends with ALL TESTS PASSED
run_crawler.bat --check-feeds    test that every feed URL works
run_crawler.bat --dry-run        list what it would fetch, save nothing
run_crawler.bat                  real run
run_crawler.bat --stats          how many links were saved / filtered / failed
run_crawler.bat --check-searxng  test SearXNG (see section 7)
run_crawler.bat --refetch-partial  retry articles saved headline-only because
                                 their Google News link wasn't decoded
run_crawler.bat --dry-run --tiers tier1 --sources searxng
                                 try one source on its own (google, searxng, feeds)
```

The first real run makes about 200 searches (the rest follow over the next hours) and
fetches up to 150 articles, so allow 25-35 minutes. Later hourly runs are
shorter. Links beyond the 150-article cap are picked up on the next runs.

Articles appear in `wiki_inbox\raw\<YYYY>\<MM>\<DD>\`. The log is
`logs\crawler.log`.

## 3. Run it every hour

```
schedule_hourly.bat
```

This creates a Windows scheduled task called `FinanceNewsCrawler`. It
runs while you're logged in. Remove it with
`schtasks /Delete /TN "FinanceNewsCrawler" /F`.

Each run decides for itself what's due:

| Tier | What | Edition | How often | Searches per run | Looks back |
|---|---|---|---|---|---|
| tier1 | NPCI and every group company (NIPL, NBBL, NBSL, NTSL), their leaders, core rails (68) + `site:` NPCI/RBI/PIB | India | every hour | next 36 | 1 day |
| tier2 | NPCI in depth: every product in the catalogue, features, rules, fraud, partners, countries (410) | India | every 3 hours | next 70 | 1 day |
| impact | What affects NPCI's business in India: rules, named banks/apps/gateways/telecoms, tech and security, demand, Indian financial laws (central and state), court rulings, financial crime, scam types, pricing and market structure, ATMs and cash, fraud infrastructure, data privacy and telecom rules, regulators and officials, industry leaders, ~60 member banks ("bank + UPI"), bank and fintech UPI apps, payment infrastructure vendors (544) | India | every 3 hours | next 90 | 1 day |
| npci_matrix | Every NPCI product and company combined with every news angle: fraud, scam, outage, new rules, charges, limit, launch, court, ban, record, refund... (641, built from `matrix:` in keywords.yml) | India | every 3 hours | next 80 | 2 days |
| impact_global | What affects it from abroad: card networks, wallets, global payment firms, foreign payment systems and NIPL partners, global bodies, global events, agentic-commerce protocols (168) | International (US) | every 3 hours | next 50 | 1 day |
| global | Worldwide markets, macro, central banks, regulation, payments, banking, fintech, crypto (187) + Fed/ECB/BIS/IMF `site:` | International (US) | every 3 hours | next 60 | 1 day |
| tier3 | Indian finance: banking, credit, markets, economy, tax, insurance, pensions, fintech, regulation (340) | India | every 6 hours | next 60 | 2 days |

**Search budget:** at most `google_news.max_queries_per_run` (220) searches
per run. When several tiers fall due at once, lower-priority tiers wait
an hour (tier1 always runs), so busy hours spread out.

**`A + B` terms** (e.g. `HDFC Bank + payments`) are searched as "A B" and
match an article containing both A and B anywhere.

English only: `hindi.enabled` is `false`. Rotation means every term is
searched at least once inside its look-back window, so no day is skipped.
If you add many terms, raise `queries_per_run` or `when` (see the comment
in `config\settings.yml`).

**Catch-all and official feeds** are read on every run, whatever the tier:

- Google News **Business** sections for India, the US and the UK. These
  pick up finance stories that no keyword search asked for.
- RBI press releases, notifications, publications and speeches, the
  Federal Reserve and the ECB (all kept), and SEBI (kept when relevant).

**What counts as relevant:** an article is kept if it contains at least
one keyword (any tier term or `match_only` word), or, failing that,
general finance words from at least two different `weak_terms` lines
(e.g. "lenders" and "interest rates"). Those articles show
`weak_matches:` in their front matter instead of `matched_keywords:`.

**SearXNG** runs only the tiers in `searxng.tiers` (tier1 by default),
because each SearXNG search takes several seconds.

**Run time:** about 4,000 searches a day, at most ~200 in one run. A normal
hour takes about 10-20 minutes; a busy hour up to about 30.

## 4. Files

| Path | What it is |
|---|---|
| `config\keywords.yml` | Search terms, context rules, junk words, trusted sites. Edit freely. |
| `config\settings.yml` | Schedule per tier, feeds, SearXNG, fetch and filter settings, output folder |
| `crawl.py` | Entry point |
| `crawler\` | Code: `discover`, `store` (dedupe database), `fetch`, `relevance`, `contacts`, `save`, `pipeline` |
| `prompts\daily_wiki_update.md` | Prompt for the Claude version, `wiki_update_claude.py` |
| `wiki_update.py`, `prompts\local_article.md` | Builds the wiki with a local Ollama model (section 6) |
| `searxng\` | Docker setup for SearXNG; `start_searxng.bat`, `update_searxng.bat`, `stop_searxng.bat`. `settings.example.yml` is the template; the real `settings.yml` (secret key) stays out of git |
| `tests\`, `run_tests.bat` | Offline self-tests with fake pages and a fake model: run after editing keywords, settings or code |
| `push_to_github.bat` | Uploads the project to your GitHub repository (section 10) |
| `data\crawler.db` | SQLite memory of every link handled. Delete it to start fresh. |

## 5. What a saved article looks like

```markdown
---
title: NPCI tightens UPI fraud checks for high-value payments
source: Mint
source_domain: www.livemint.com
source_type: indian_business_news
url: https://www.livemint.com/...
published: '2026-12-07T08:00:00+00:00'
fetched: '2026-12-07T15:00:00+05:30'
matched_keywords: [National Payments Corporation of India, UPI fraud, NPCI]
tier: tier1
npci_mentioned: true
npci_entities: [NPCI]
npci_business_lines: [UPI]
impact_areas: [technology_and_security]
contacts:
- {type: phone, value: 1800-120-1740, category: official, context: "Users can call the UPI helpline 1800-120-1740."}
- {type: phone, value: '9876543210', category: scam_reported, context: "Fraudsters posing as bank staff called from 9876543210."}
- {type: phone, value: '98111 22233', category: private}
found_via: google_news
query: NPCI
status: full          # or "partial": headline/summary only (paywall, video, blocked)
words: 640
---

# NPCI tightens UPI fraud checks for high-value payments

<article text>
```

## 6. Connecting to llmwiki

1. Set up llmwiki (local mode).
2. In `config\settings.yml`, set `output_dir` to a folder inside llmwiki's
   workspace, e.g. `C:/Users/AI/llmwiki/workspace/news`.
3. Install [Ollama](https://ollama.com), then once:
   `ollama pull qwen3.6:35b` on the Windows PC (`ollama pull qwen3.5:9b` on the Mac)
4. After a crawl, run `run_wiki_update.bat` on Windows, or
   `python3 wiki_update.py` on a Mac. A local model reads each new article,
   one at a time, and the script builds the pages in `<output_dir>\wiki\`.
   Nothing in `raw\` is changed, and no article text leaves the computer.
   - `--dry-run` lists what's new; `--max-files N` caps a run.
   - Hardware profiles are in the `wiki:` block of `config\settings.yml`:
     `mac_16gb` and `rtx_5080`. `auto` picks by operating system;
     `--profile NAME` chooses one for a run.
   - `--model NAME` picks another Ollama model.
   - A failed article is retried on the next run.
   - Pages are rebuilt from `<output_dir>\.wiki_entries.json` every run,
     so don't edit them by hand.

### Contacts (phone numbers, emails, UPI IDs, websites)

The crawler looks for contact details in every article and saves them
in the front matter as `contacts:`. Each one gets a label from the words
around it:

| Label | What | Stored as |
|---|---|---|
| `official` | Helplines (1930, 1800 numbers), grievance and nodal officers, press and investor contacts, regulator addresses | in full, with the sentence it came from |
| `scam_reported` | Numbers, emails, UPI IDs and websites that the story says were used in a scam | in full, with the sentence |
| `private` | Anyone else: victims, accused, people quoted | full value, without surrounding sentence |

Websites are kept only when the story is about a scam or an official
channel. Money amounts, Aadhaar-style and card-style numbers, and the
news site's own addresses are ignored. Obfuscated addresses such as
`cgm [at] rbi [dot] org [dot] in` are read correctly.

Every `wiki_update` run also builds:

- `wiki\contacts\official-contacts.md` and `.csv`
- `wiki\contacts\scam-identifiers.md` and `.csv`
- `wiki\contacts\private-contacts.md` and `.csv`

There is one row per identifier, with how many articles mention it,
first and last seen, the latest sentence (except private contacts) and the
sources. Articles saved before this feature are scanned too. Scam
identifiers are what the press reported, not verified, so check them before
blocking or acting on any. Turn contacts off with `contacts.enabled: false` in
`config\settings.yml`.

Company and IPO contact blocks ("Company Contact Details", "Phone: ...")
count as official. Example IDs in how-to articles (`username@oksbi`) and
links to other news stories are ignored.

```
.\run_contacts_report.bat              report of today's articles that have contacts
.\run_contacts_report.bat 2026-12-08   one day   (--all for everything)
.\run_crawler.bat --refresh-contacts   re-check saved articles after a rule change
```

The report is `<output_dir>\articles_with_contacts_<day>.md`: a contents
list, then each article with a contacts table and its full text.

`wiki_update_claude.py` is the earlier version that uses the `claude` CLI.
Use one or the other on a given wiki folder.

## 7. Adding SearXNG (optional second search source)

The `searxng\` folder holds a ready Docker setup: JSON output on, the
limiter off, and reachable only from this PC (127.0.0.1:8080).

1. Install **Docker Desktop** for Windows (it uses WSL 2) and start it.
2. Run `start_searxng.bat`. The first start downloads the image.
3. Open http://localhost:8080 and try a search to see that it works.
4. Run `run_crawler.bat --check-searxng`. It should print `OK` and a
   result count.
5. In `config\settings.yml`, set `searxng.enabled: true`.
6. Run `run_crawler.bat --dry-run --tiers tier1`. The log shows
   `google news found N links` and `searxng found N links`.

After that, every run sends the same keywords to both sources and
removes duplicates before downloading. If SearXNG is down, the run logs
a warning and continues with Google News only. Docker Desktop restarts
SearXNG by itself when it starts.

The current `searxng.tiers` setting covers all crawler search tiers.
Scheduled runs still follow the normal query rotation and search budget;
forcing all tiers in one run adds a four-second pause between SearXNG
queries and can take considerably longer.

| `--check-searxng` says | Fix |
|---|---|
| cannot connect | Docker Desktop isn't running, or run `start_searxng.bat` |
| 403 Forbidden | `json` missing under `search.formats` in `searxng\core-config\settings.yml`; restart |
| 429 Too Many Requests | `server.limiter` must be `false` in the same file; restart |
| engines not answering (CAPTCHA) | That engine blocked you. List the engines that work in `searxng.engines`, e.g. `"bing news,duckduckgo news"` |

Engines: `searxng\core-config\settings.yml` switches off the engines
that were blocked or broken on this network (Google News, DuckDuckGo
News, Reuters) and switches on Brave News and Qwant News. The crawler
asks only the engines listed in `searxng.engines` in
`config\settings.yml` (now `bing news,brave.news,qwant news`).

After changing SearXNG's settings, or when an engine shows parsing
errors, run `update_searxng.bat`: it downloads the latest SearXNG and
restarts it. Stop it with `stop_searxng.bat`.

## 8. Good behaviour and limits

- Respects `robots.txt`, waits 3 s between requests to the same site,
  and identifies itself. Put a real contact address in `fetch.user_agent`.
- Does not get around paywalls. Paywalled stories are saved as
  `status: partial` with just the headline and summary.
- Save articles for internal research only; don't republish full text.
- Google News links are decoded to the real article URL with
  `googlenewsdecoder`. If Google changes its format and decoding fails,
  the headline is still saved (as `partial`) with the Google link.
- If many searches fail with errors in the log, Google may be limiting
  you: raise `google_news.delay_sec` or lower `queries_per_run`.

## 9. Fixing things

| Symptom | Fix |
|---|---|
| `--check-feeds` shows FAIL for an RBI feed | Find the current feed URL on rbi.org.in and update `feeds` in settings.yml, or remove it |
| Lots of irrelevant articles | Add words to `negative_keywords`, or an ambiguous term to `context_required` |
| Missing articles you expected | Add the term to a tier in keywords.yml; check `--stats` and the log for `filtered` reasons |
| Everything shows `already_seen` | Expected after the first run; only new links are fetched |
| Want to re-fetch everything | Delete `data\crawler.db` |
| Company network blocks requests | Set `HTTPS_PROXY` before running, e.g. `set HTTPS_PROXY=http://proxy:8080` |

## 10. Putting it on GitHub

1. Install Git for Windows (https://git-scm.com/download/win) if `git --version`
   doesn't work, then set your name once:
   `git config --global user.name "Your Name"` and
   `git config --global user.email "you@example.com"`.
2. On github.com create a **new, empty repository** (Private recommended;
   no README, no .gitignore, no licence).
3. Run `push_to_github.bat https://github.com/YOUR-NAME/REPO.git`.
   Git opens a browser window to sign in the first time.
4. Later, run the same command again to push new changes.

Not uploaded (see `.gitignore`): `.venv`, `data` (link database), `logs`,
`wiki_inbox` (saved articles) and `searxng\core-config\settings.yml`
(it holds SearXNG's secret key). On a new machine, `start_searxng.bat`
creates that file from `settings.example.yml` with a fresh key. The push
script refuses to run if the secret file is ever about to be uploaded.
