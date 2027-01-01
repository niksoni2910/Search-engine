# Finance / NPCI news crawler

Finds new finance and fintech news every three hours (with a focus on NPCI),
downloads the articles, keeps only relevant ones, and saves each as a
Markdown file ready for llmwiki.

```
DISCOVER  SearXNG keyword searches (Google News RSS fallback) + fixed RSS feeds
DEDUPE    skip links already seen; skip near-identical headlines
FETCH     download the page (polite: robots.txt, per-site delay)
EXTRACT   pull out the article text with trafilatura (or from a PDF shown in the page)
FILTER    keyword match, context rules, junk words, age
CONTACTS  phone numbers, emails, UPI IDs, scam websites (full values retained)
SAVE      wiki_inbox/raw/<domain>/YYYY/MM/DD/<slug>.md (IST) with front matter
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
run_crawler.bat --dry-run --tiers hot --sources searxng
                                 try one source on its own (google, searxng, feeds)
run_full_update.bat              crawl, then update wiki pages, index and PageIndex
run_wiki_query.bat "question"    ask the archive (section 6)
```

Each run sends all 2,307 keywords plus 8 official-site queries through
SearXNG, using four concurrent query workers (`searxng.workers`) with a
3-second delay per worker. Searching took about 52 minutes on 31 December
2026; engine response times can make it longer. Google News searches only the NPCI core, NPCI product,
and Indian finance groups, including when SearXNG is unavailable. Every eligible new article is downloaded; there is no
per-run article cap. Downloads use six workers and remain polite to each
site (at least 3 seconds between requests to the same site).
Only one crawler runs at a time: a second one started meanwhile stops with
"another run is in progress" (`data\crawler.lock`; Windows releases
the lock when the crawler ends, even after a crash or power cut, so the file
staying behind is normal and blocks nothing). Since article downloads are
uncapped, an unusually large run can outlast the 3-hour schedule; the next
scheduled start will be refused rather than overlap it.

New articles appear in `wiki_inbox\raw\<domain>\<YYYY>\<MM>\<DD>\`, grouped by
domain (`payments`, `fraud-and-cybersecurity`, `policy-and-regulation`,
`companies-and-markets`, `global-finance`, `financial-services-and-technology`)
with date folders based on India Standard Time (IST). Existing articles keep
their current paths.

Every run writes its own log, in a folder per task under `logs\` (kept on this PC, not in git).
A file is named by the date and time of the run, for example `logs\crawler\2026-12-31_14-00-02_5120.log`.

| Folder | What a run's file holds |
|---|---|
| `crawler\` | what was saved, skipped or failed |
| `wiki_update\` | everything the update printed, with times |
| `questions\` | the question, the articles read, sentences left out of the answer and why, the outcome and the seconds taken (an `ask.py` session is one file) |
| `web\` | the web page's requests and failed questions, one file per start |
| `eval\` | what the eval printed, and beside it a `_questions` file for what it asked |

`questions\` records what people ask (phone, card and ID numbers are removed first). Each folder
keeps its newest 200 files.

## 3. Run it every three hours

```
schedule_every_3_hours.bat
```

This creates or replaces the Windows scheduled task `FinanceNewsCrawler`.
Each run calls `run_full_update.bat`: crawl first, then update the wiki
entries, relationships and PageIndex. Run `run_crawler.bat` alone if you
only want to crawl. The compatibility script `schedule_hourly.bat` now
also schedules every three hours. Remove the task with
`schtasks /Delete /TN "FinanceNewsCrawler" /F`.

Two things to set once, so runs happen even when nobody is at the PC:

- **Run when you're logged out:** by default a scheduled task only runs
  while you're logged in. Open Task Scheduler, double-click
  `FinanceNewsCrawler`, choose **Run whether user is logged on or not**,
  and enter your Windows password when Windows asks.
- **Ollama:** `run_full_update.bat` starts Ollama itself if it isn't
  running (it checks `http://localhost:11434` first).

Keywords in `config\keywords.yml` are searched in two pools:

| Pool | What | Every run | Look-back |
|---|---|---|---|
| `hot` | NPCI itself, core UPI, the rails, RBI payments, NPCI leaders (the groups in `search.hot_groups`, 68 terms) plus 8 `site:` queries | all of it | since that query last ran |
| `all` | every other group plus the product × news-angle matrix (2,239 terms) | all of it | since that query last ran |

**Only new news.** Every keyword is searched every run. Search results are
checked against the time that query last worked, with a 30-minute overlap: at
least 4 hours back (`filter.window_hours`) and at most 48
(`filter.max_age_hours`). So after downtime or a failed search, the next
run picks up what was missed. A search that last worked over a day ago asks
SearXNG for the past week, and older stories are dropped. If Google News is used as the
fallback, its RSS query also uses Google's `when:` operator. Links already
handled are skipped. Feeds look back to the previous crawl, with the same limits.
A page dated only by day (no time) counts as the end of that day. There is
no per-run download cap.

**Interrupted runs are picked up.** Every link found is kept in
`data\crawler.db` until it has a result. If a run is cut short (crash, power
cut, closed window), just start the crawler again: it first finishes the
links that were left, then searches, skipping searches completed within the
last hour (all are repeated if you use `--sources`). Links are kept for 24 hours
(`filter.queue_hours`), and dropped after three runs have started on them.
The age limit is counted from the start of the run that found the article.
The log of the next run says when the unfinished run started, how many links
were left, and which links were dropped. An error or Ctrl+C is logged by the
run itself.

If Google News is used as fallback, international groups use its US
edition and the rest use India. SearXNG searches both pools with the
configured language. Search results without a date are checked against
the page's own date after download, so old stories aren't saved as new.

**`A + B` terms** (e.g. `HDFC Bank + payments`) are searched as "A B" and
match an article containing both A and B anywhere.

English only: `hindi.enabled` is `false`. All active keyword groups are
searched each run; there is no query-count cap.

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

**What drops a relevant article:** a `negative_keywords` entry anywhere (names
mistaken for UPI or BHIM), or a `negative_topics` entry ("recipe", "playing
XI") when the headline itself has no keyword. Official feeds that are kept in
full ignore `negative_topics`. An article also needs 150 words
(`filter.min_words`), or 60 from an official feed or site
(`filter.min_words_official`), because RBI notices are often short. The log
gives the reason for every article dropped after download (`dropped (...)`)
and names those kept only by these exceptions (`kept ...`); the run summary
counts them as `kept_despite_word` and `kept_short_official`.

**PDF links** are read like articles (up to 15 MB and 60 pages; a scanned PDF
has no text and is dropped). If the search gave no date, the day the file was
made is used and the article is marked `date_from: pdf_file`, because that day
can be wrong: an old circular exported again looks new.

**Several publishers, one story:** only one copy is saved. If the chosen one
cannot be read (paywall, blocked, no date), up to three others are tried
(`filter.spares_per_story`). The log says `trying another publisher`, and
`saved_from_spare` in the run summary counts the stories this saved.

**Catch-all section feeds** (Google News Business) only download items
whose headline already contains a keyword (`needs_title_keyword: true`).

## 4. Files

| Path | What it is |
|---|---|
| `config\keywords.yml` | Search terms, context rules, junk words, trusted sites. Edit freely. |
| `config\settings.yml` | Full keyword searches, feeds, SearXNG, fetch and filter settings, output folder |
| `crawl.py` | Entry point |
| `crawler\` | Code: `discover`, `store` (dedupe database), `fetch`, `relevance`, `contacts`, `save`, `pipeline` |
| `prompts\daily_wiki_update.md` | Prompt for the Claude version, `wiki_update_claude.py` |
| `wiki_update.py`, `prompts\local_article.md` | Builds the wiki and the news index with a local Ollama model (section 6) |
| `newsindex.py` | The news index: full-text search, entity graph, stories (SQLite) |
| `wiki_query.py`, `run_wiki_query.bat` | Ask questions of the archive (section 6) |
| `crawler\entities.py` | Organisation, people, product and law names, from `keywords.yml` |
| `searxng\` | Docker setup for SearXNG; `start_searxng.bat`, `update_searxng.bat`, `stop_searxng.bat`. `settings.example.yml` is the template; the real `settings.yml` (secret key) stays out of git |
| `tests\`, `run_tests.bat` | Offline self-tests with fake pages and a fake model: run after editing keywords, settings or code |
| `push_to_github.bat` | Uploads the project to your GitHub repository (section 10) |
| `data\crawler.db` | SQLite memory of every link handled. Delete it to start fresh. |
| `<output_dir>\news_index.db` | The news index. Delete it to rebuild it on the next wiki update. |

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
tier: hot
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
status: full
words: 640
---

# NPCI tightens UPI fraud checks for high-value payments

<article text>
```

### Run everything with one command

```
python run_all.py          (Mac: python3 run_all.py)
```

It creates `.venv` and installs the requirements on the first run, starts
SearXNG (if Docker is running) and Ollama (if it isn't already), runs the
crawler, then the wiki update. Options: `--dry-run`, `--no-searxng`,
`--no-wiki`, `--wiki-only`. A failed step stops the later ones. Ollama is
left running afterwards.

### Article versions

A saved article is never overwritten or deleted. When a known article shows
up again, the crawler downloads it (at most once per `versions.recheck_hours`,
for `versions.recheck_days` after it was first seen, and no more than
`versions.max_per_run` per run). If the text has changed by more than
`1 - versions.similarity_below`, the new text is saved as an extra file in the
folder of the day it was found, named `<name>-v2.md`, with `version: 2` and
`previous_version: <path of the older file>` in its front matter. The older
file stays exactly as it was. An article with no date on the link or on its page
is dropped (`no_date` in the run summary). Set `versions.enabled: false` to
stop re-checking.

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
   - Every new article is done in one run (`max_files: 0` in the profile),
     including articles a crawl saves while the update is running, so the
     next run starts with nothing left over. `--max-files N` caps one run;
     `--dry-run` lists what's new.
   - Hardware profiles are in the `wiki:` block of `config\settings.yml`:
     `mac_16gb` and `rtx_5080`. `auto` picks by operating system;
     `--profile NAME` chooses one for a run.
   - `--model NAME` picks another Ollama model.
   - A failed article is retried on the next run.
   - Each article's record is one row in `<output_dir>\wiki_entries.db`
     (SQLite; older versions used `.wiki_entries.json`, which is moved in
     once and renamed `.wiki_entries.json.imported`). Pages are built from
     these records and only rewritten when their content changes, so don't
     edit them by hand.
   - **Topics stay tidy as they grow:** the model is shown the existing
     topics most likely to fit (topics of earlier articles naming the same
     organisations, topics sharing words with the headline, and the newest
     ones), not just the newest 80. After each run, new topics are compared
     with existing ones that share names or words, and the model merges real
     duplicates ("UPI scam cases" into "UPI fraud"). Each proposed merge is
     then asked about again on its own before anything moves; merged names are
     remembered so later articles land on the merged topic. Each topic is
     checked once; `--skip-topic-check` leaves it for a later run.
   - **A topic names the subject, not the headline:** a topic of more than
     six words or with `: ; ? !` gets one short follow-up asking only for a
     subject name ("SpiceJet", not "SpiceJet woes reveal risk..."). Articles
     read before this check that have such a topic are read again once.
     Headline-style topics that already exist are not offered to the model,
     so new articles don't keep landing on them.
   - **Same article, same answer:** every model call uses temperature 0 and
     a fixed seed (`MODEL_OPTIONS` in `wiki_update.py`), so NPCI relevance,
     horizon and law status don't change between runs of the same article.
   - The model also lists the main organisations, people and laws in each
     article, and up to 8 relations between them ("RBI → penalised → X",
     detail "Rs 2 crore for KYC lapses").
   - Only one wiki update runs at a time (`.wiki_update.lock`).

### The news index and asking questions (graph RAG)

Each wiki update also keeps `<output_dir>\news_index.db` up to date (only
new or changed articles are processed; about 5 ms each). It holds:

- **Full-text search** (SQLite FTS5, BM25) over headlines, summaries and the
  article text, split into passages.
- **Entities:** about 360 names from `keywords.yml` (banks, apps,
  regulators, people, laws, payment systems; "Reserve Bank of India" = RBI)
  plus names the model reports. One page per entity named in two or more
  articles, in `wiki\entities\`, and an overview in `wiki\entity-graph.md`.
- **Relations** reported by the model, and names that appear together.
  The model picks each relation from a fixed list of 25 types
  (`crawler\graph.py`: partnered with, launched, penalised, issued rules for,
  invested in, ...), with the article's own words kept as `detail`. Any
  other wording is mapped onto the list, and "X was fined by RBI" is turned
  round to "RBI penalised X", so the same fact from many articles adds up
  instead of being spelled 50 ways.
- **Clean names:** amounts, dates and descriptions ("Rs 2,000", "fintech
  firms", "Aug 1, 2026") are not stored as names. Spelling variants share
  one node ("KFin Technologies Limited" = "KFin Technologies",
  "J. Swaminathan" = "RBI Deputy Governor Swaminathan J."), and an article
  that names both "GVMC" and "Greater Visakhapatnam Municipal Corporation"
  merges the acronym into the full name for good.
- **Stories:** articles about the same event within 3 days are grouped
  (headlines weighted by how rare their words are, plus shared uncommon
  names and the model's topic), so 5 "Navi raises $100m" articles are one
  story and look-alike "X IPO allotment status" headlines are not. Words
  are compared by their stem ("suspended" = "suspends" = "suspension"), and
  an article that continues two stories joins them into one.

`wiki\pageindex\` is the tree for browsing and for the query tool, filed
by year, month and day like `raw\`:

```
pageindex\index.json            the years
pageindex\2026\index.json       that year's months, with size and biggest topics
pageindex\2026\12\index.json    that month's domains and subjects (the model's
                                topics), each listing the days it appears on
pageindex\2026\12\08.json       one day: domain -> topic -> story -> article
```

A question about today or this week opens only those day files. A
question without a date always starts from the latest news: months are
opened newest first, and an older month only while more evidence is
needed, because news is often updated and the latest article should be
seen before older ones. Inside a month the model goes domain -> subject,
and only the days that subject appears on are opened, so a story running
across the month is still found without loading the whole month. Answers
number their sources newest first, and when articles disagree the latest
is treated as the current position.

When the question gives a date or period and nothing relevant is found
there, the search moves to the most recent earlier articles (newest first)
and the answer starts by saying that nothing was found for the date asked. Each run rewrites
only the days that changed (plus their month and year index). An article
can sit under two domains (say Fraud and Payments) and under each of its
business lines.
`wiki\relationships.json` is the entity graph.

**Links between articles** (`wiki\article-links.md`, and `links` on each
article in the `pageindex` day files):

- *Judged by the model:* after the summaries, each new article is shown up to
  15 earlier articles, of any age, that share its topic or story,
  the same uncommon names, or names the graph already connects to its own
  (no search involved). One short model call says which of them it
  **follows up**, is a **reaction to**, or **contradicts**. Done once per
  article; the first run also does the articles already in the wiki.
  `--skip-links` leaves it for a later run.
- *By rule, no model:* **same circular** (two articles quoting the same
  RBI/NPCI/SEBI circular number), **same scam identifier** (the same
  fraudster's UPI ID, number or site in two scam stories), and **rule moved
  on** (the same rule reported as proposed, then in force).

Ask a question:

```
run_wiki_query.bat "What did the RBI deputy governor say about AI agents?"
run_wiki_query.bat "UPI fraud cases this week"
run_wiki_query.bat --show-candidates "PhonePe IPO"     shortlist only, no model
run_wiki_query.bat --from 2026-12-01 --to 2026-12-07 "FASTag"
```

**In the browser:** run `start_neutrino.bat`, then `start_web.bat`. It opens http://127.0.0.1:8765, where you can
ask questions and browse the saved articles. Only this PC can reach it. See "Web page" in docs/ARCHITECTURE.md.

For many questions in a row use the interactive command-line tool (`ask.bat`, or `python ask.py`):

```
ask.bat "What did the RBI change in its final directions?"    one answer, then exit
ask.bat                                                      interactive: type questions, /help for commands
ask.bat --no-sources "FASTag annual pass"                     answer without the source list
```

In the interactive session `/sources on|off`, `/from DATE`, `/to DATE`, `/articles N`, `/fast on|off`,
`/show` and `/quit` change the settings for the following questions. It uses the same engine as
`wiki_query.py`, so the answers are the same.

1. Dates ("today", "this week", "last 10 days", "since 1 December", "in
   November") and names in the question are read without the model.
2. Candidates come from the entity graph (articles naming those
   organisations or people, relations about them, and names one step away),
   from a short walk down the tree, and from the articles those candidates
   are linked to. Very common names (RBI, NPCI, UPI) count only when the
   question names nothing more specific. Full-text search is only a
   fallback, used when these find fewer articles than `--max-articles`.
3. The model picks up to 8 articles from that shortlist, reads them (the
   best-matching passages of very long ones), and answers with [1], [2]
   citations. Relations and links between those articles are passed along
   as hints.

At most about 8 model calls per question (`--no-tree` saves up to 6). A
bad model reply is retried once, and made-up article ids are ignored.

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

## 7. SearXNG for keyword search

The `searxng\` folder holds a ready Docker setup: JSON output on, the
limiter off, and reachable only from this PC (127.0.0.1:8888).

1. Install **Docker Desktop** for Windows (it uses WSL 2) and start it.
2. Run `start_searxng.bat`. The first start downloads the image.
3. Open http://localhost:8888 and try a search to see that it works.
4. Run `run_crawler.bat --check-searxng`. It should print `OK` and a
   result count.
5. In `config\settings.yml`, keep `searxng.enabled: true`.
6. Run `run_crawler.bat --dry-run`. The log shows
   `searxng found N links`. Google News keyword searches run for the
   searches that found nothing in SearXNG while an engine was failing (`fallback_max_queries`), or for all if
   SearXNG is unavailable.

Every run sends both keyword pools to SearXNG, using four concurrent
workers with a 3-second delay per worker. This takes about an hour
for the current list; actual timing depends on engine response times.
Results are deduplicated before downloading. If SearXNG is down, the run
logs a warning and sends only the Google News groups in settings.yml
(NPCI core, NPCI products, and Indian finance). Links are saved as each
search finishes, so stopping a run does not throw away what it already
found. Docker Desktop
restarts SearXNG by itself when it starts.

Bing sometimes answers too late or with an empty page. Failed searches
that do not go to Google News are therefore asked once more, after all
the others. The log shows the result:
`searxng: retried 965 failed searches, 610 now answered`. If fewer than 5
of the first 50 are answered, the crawler stops retrying and logs a
warning. This can add about 20 minutes to a run with many failures; set
`searxng.retry_failed: false` to turn it off.

The `searxng.tiers` setting is `[hot, all]`. The normal crawler run
searches both keyword pools completely; use `--tiers hot,all` to force
the complete keyword set in a manual run.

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
`config\settings.yml` (now `bing news`; Brave returned nothing for a whole crawl; Qwant answers
"Suspended: access denied", so it is left out).

After changing SearXNG's settings, or when an engine shows parsing
errors, run `update_searxng.bat`: it downloads the latest SearXNG and
restarts it. Stop it with `stop_searxng.bat`.

## 8. Good behaviour and limits

- Respects `robots.txt`, waits 3 s between requests to the same site,
  and identifies itself. Put a real contact address in `fetch.user_agent`.
- Does not get around paywalls. Paywalled stories are not saved.
- Save articles for internal research only; don't republish full text.
- Google News links are decoded to the real article URL with
  `googlenewsdecoder`. If Google changes its format and decoding fails,
  the article is not saved; the link is retried later.
  Links are decoded one at a time (`fetch.google_decode_workers: 1`); when
  Google answers "429 Too Many Requests" the crawler waits 20 s, then 60 s
  (`fetch.google_retry_waits_sec`) and tries the same link again.
- If many searches fail with errors in the log, Google may be limiting
  you: raise `google_news.delay_sec` and run again later.

## 9. Fixing things

| Symptom | Fix |
|---|---|
| The log ends with "N of M feeds could not be read", or `--check-feeds` shows FAIL | Open the feed's URL in a browser. If it fails there too, the site is at fault: look for a new URL on the site and update `feeds` in settings.yml, or wait. On 1 January 2027 all RBI feeds returned 404, although RBI's own RSS page still listed them |
| Lots of irrelevant articles | Add a headline pattern to `junk_titles` (checked before download), words to `negative_topics`, or an ambiguous term to `context_required`. Pages not in English are skipped automatically (Hindi too, unless `hindi.enabled`) |
| Missing articles you expected | Add the term to a keyword group in keywords.yml; check `--stats` and the log for `filtered` reasons |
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

## 11. Testing the answers (evals)

**On a new machine, do not run the evals first.** The question files are not in
git: each person writes their own, about the articles in their own archive. Do
this in order:

1. Crawl and update the wiki, so there is an archive to ask about (sections 2
   and 6).
2. Create the question files in `eval\`, writing your own questions.
3. Then run the evals.

`raws` lists the article files that answer a question, written as in the news
index (paths starting `raw/`). Only list articles that really answer it.

| File | What goes in it |
|---|---|
| `questions.yml` | Questions the archive can answer |
| `followups.yml` | Questions that need several reports, with the facts the answer must contain |
| `not_found.yml` | Questions the archive cannot answer. Check that it really has nothing on them |
| `paraphrases.yml` | Questions from `questions.yml` in other words (optional) |
| `typos.yml` | Questions from `questions.yml` with typing mistakes (optional) |

```yaml
# questions.yml (paraphrases.yml looks the same)
- question: Why was SpiceJet stock suspended?
  k: 8                      # how many articles may be picked
  raws:
  - raw/2026/12/10/16/bse-suspends-spicejet-stock-trading-....md

# followups.yml
- question: Which auditor resigned from SpiceJet, and when?
  k: 8
  note: The expected answer, in your own words.
  facts: [["auditor name", "other wording"], ["5 december"]]   # one list per fact
  raws:
  - raw/financial-services-and-technology/2026/12/11/....md

# not_found.yml
- question: What did Zerodha announce about brokerage charges?
  kind: absent    # absent, offscope, near, wrongdate, future, falsepremise or mixed

# typos.yml: `original` and `raws` must match the entry in questions.yml
- question: Why was SpicJeet stock suspened?
  original: Why was SpiceJet stock suspended?
  k: 8
  raws:
  - raw/2026/12/10/16/bse-suspends-spicejet-stock-trading-....md
```

Then:

```
.venv\Scripts\python.exe eval\eval_wiki.py run --only questions    finds the right articles?
.venv\Scripts\python.exe eval\eval_wiki.py run --only followups
.venv\Scripts\python.exe eval\eval_wiki.py run --only notfound     says "Not found" when it should?
.venv\Scripts\python.exe eval\eval_wiki.py run --only answers      whole answers (slow)
.venv\Scripts\python.exe eval\eval_wiki.py run --only questions --file eval\typos.yml
```

**The article labelling test does not work on a new machine yet.** It needs
copies of the labelled articles in `eval\articles\`, which are not in git, so
a plain `eval_wiki.py run` (everything at once) stops with a missing file. Use
`--only` as above. `--only merges` needs no local files.

## Guardrails

`guardrails.py` applies these. They are pattern-based: they lower risk and do not remove it.

- Article text is fenced as data in the model's prompt, and the model is told not to follow instructions in it.
- An article that contains text aimed at a model is not indexed (listed in `wiki_inbox/quarantine.txt`) and is left out of answers.
- Links and HTML are removed from answers.
- Email addresses, phone, card, Aadhaar, PAN numbers and UPI IDs typed into a question are masked before use.
- Only regulator and government web addresses are marked OFFICIAL.
- The model is told not to give investment, tax or legal advice.
- If the articles found share almost none of the question's words, the answer is "Not found".

Personal data inside stored articles is not masked.

