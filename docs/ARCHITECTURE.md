# Architecture

The project collects finance and fintech news (with a focus on NPCI), keeps the articles that are relevant, and turns them into a local wiki that can be queried. Article text stays on this machine. A local Ollama model reads each article; nothing is sent to a remote model API.

One full pass is `python run_all.py`. It prepares the environment, starts search and the model if they are down, crawls, then updates the wiki. A failed step stops the later ones.

```mermaid
flowchart LR
  subgraph discover [Discover]
    SearXNG[SearXNG]
    Google[Google News RSS]
    Feeds[Fixed RSS feeds]
  end
  subgraph crawl [crawl.py]
    Dedupe[Dedupe]
    Fetch[Fetch and extract]
    Filter[Relevance filter]
    Save[Save Markdown]
  end
  subgraph wiki [wiki_update.py]
    Read[Summarise with Ollama]
    Index[News index]
    Pages[Wiki pages and PageIndex]
  end
  Ask[ask.py CLI]
  Query[wiki_query.py]
  Guard[guardrails.py]
  SearXNG --> Dedupe
  Google --> Dedupe
  Feeds --> Dedupe
  Dedupe --> Fetch --> Filter --> Save --> Read --> Index --> Pages --> Query
  Ask --> Query
  Guard -.-> Read
  Guard -.-> Query
```

## Configuration

| File | Role |
|---|---|
| `config/settings.yml` | Feeds, SearXNG, fetch politeness, filter windows, output folder, Ollama hardware profiles |
| `config/keywords.yml` | Search terms, context rules, junk headlines, weak terms, trusted names, business lines |
| `prompts/local_article.md` | How the model reads one article |
| `prompts/topic_merge.md` | How the model decides two topics are the same subject |
| `prompts/article_links.md` | How the model links a new article to an earlier one |
| `prompts/daily_wiki_update.md` | Prompt for the older Claude-CLI path, `wiki_update_claude.py` |

`crawler/config.py` loads both YAML files into a `Config`. Keyword groups fall into two pools, `hot` and `all`. Both pools are searched on every run. `A + B` terms are searched as the two words together and match an article that contains both.

## Crawl

`crawl.py` is the entry point. `crawler/pipeline.py` runs one pass: discover, dedupe, fetch, extract, filter, save. Only one crawl runs at a time (`data/crawler.lock`). A lock older than six hours is taken over.

### Discover

`crawler/discover.py` builds a list of candidate links from three sources.

- **SearXNG** (`searxng/`, Docker, `127.0.0.1:8888`). JSON search for every keyword. Two workers, a delay between queries on each worker. `searxng/make_settings.py` creates the local settings file from the example, including a secret key that is not committed.
- **Google News RSS.** Used for keyword search only when SearXNG cannot be reached. India edition for most groups, US edition for international groups. The `when:` operator follows the look-back window.
- **Fixed feeds.** Google News Business sections (India, US, UK), plus RBI, SEBI, the Federal Reserve, and the ECB. Section feeds only download items whose headline already contains a keyword.

Each keyword looks back to the last time that same query ran, with a 30-minute overlap and a minimum window (`filter.window_hours`, default 3 hours). The window is capped by `filter.max_age_days`. Feeds use the previous crawl as their look-back.

### Dedupe, fetch, filter, save

`crawler/store.py` keeps `data/crawler.db`, a SQLite record of every link already handled. Near-duplicate headlines are skipped as well. Known articles can be downloaded again, at most once per `versions.recheck_hours`, and saved as `<name>-v2.md` when the text has changed enough. Older files are left in place.

`crawler/fetch.py` downloads pages. It honours `robots.txt`, waits between requests to the same site, and identifies itself with `fetch.user_agent`. Google News links are decoded to the publisher URL one at a time. Trafilatura extracts the article text. With `filter.save_partial: false` (the current setting), a page without full text (paywalled, blocked or too short) is not saved; it is recorded as failed and retried up to `fetch.max_attempts`. With `true` it is saved as `status: partial` (headline and summary only).

`crawler/relevance.py` decides what is kept. An article needs one keyword, or weak finance terms from at least two different families. Ambiguous terms need their context words. Junk headline patterns and negative keywords are dropped first. `crawler/language.py` drops pages that are not English. `crawler/contacts.py` pulls phone numbers, emails, UPI IDs, and scam websites out of the text and labels each one official, scam-reported, or private.

`crawler/save.py` writes one Markdown file per article, with YAML front matter, under:

```
<output_dir>/raw/<domain>/<YYYY>/<MM>/<DD>/<slug>.md
```

Dates are India Standard Time. `crawler/taxonomy.py` picks the domain (`payments`, `fraud-and-cybersecurity`, `policy-and-regulation`, `companies-and-markets`, `global-finance`, `financial-services-and-technology`). `output_dir` defaults to `wiki_inbox` and is meant to sit inside an llmwiki workspace.

The run log is `logs/crawler.log`.

## Wiki update

`wiki_update.py` runs after a crawl. It will not start while another update holds `<output_dir>/.wiki_update.lock`. Hardware profiles live under `wiki:` in `config/settings.yml` (`mac_16gb`, `rtx_5080`). `auto` picks by operating system.

With `wiki.full_text_only: true` (the current setting) headline-only files are skipped, and any already indexed are dropped from the wiki. The files stay on disk.

For each new file under `raw/` (`--first FILE` indexes the listed files before the rest):

0. **Screen.** An article whose text tries to instruct a model is not indexed; it is listed in `<output_dir>/quarantine.txt` (see Guardrails).
1. **Summarise.** One Ollama call (`prompts/local_article.md`) returns a topic, a short summary, NPCI relevance and impact, business lines, whether it is a law or a scam, organisations, and relations. `crawler/graph.py` maps free-form relation wording onto a fixed list of 25 types. A reply that does not match the schema is left for the next run.
2. **Store the record.** `entrystore.py` writes one row per article in `<output_dir>/wiki_entries.db`. Topic aliases, reviewed topics, and a merge log live in the same database. Raw files are never edited.
3. **Index.** `newsindex.py` updates `<output_dir>/news_index.db` for new or changed articles only.
4. **Link articles.** The model sees up to fifteen earlier articles, of any age, that share a topic, a story, or uncommon names, and may mark follows-up, reaction, or contradicts. Three further link types need no model: same circular, same scam identifier, and a rule that moved from proposed to in force.
5. **Merge topics.** New topic names are compared with existing ones that share uncommon names or words. The model merges real duplicates. A shared subject that does not appear in both names or headlines is rejected. Merged names are remembered, so later articles land on the surviving topic.
6. **Write pages.** `wiki/` is rebuilt from the records: topic pages, entity pages, contact lists (markdown and CSV), `article-links.md`, `relationships.json`, and the PageIndex. A page is rewritten only when its content changes.

`crawler/entities.py` finds organisation, person, product, and law names from `keywords.yml`, plus names the model reports. Very common names (NPCI, RBI, UPI) are hubs and do not by themselves tie two articles together.

### PageIndex

`wiki/pageindex/` is a tree the query tool walks, filed like `raw/`:

```
pageindex/index.json                 years
pageindex/<year>/index.json          months
pageindex/<year>/<month>/index.json  domains and subjects, and which days they appear on
pageindex/<year>/<month>/<day>.json  domain, then topic, then story, then article
```

A question with a date opens only those days. A question without a date starts at the latest month and opens an older month only while more evidence is needed. Inside a month the walk is domain, then subject, then only the days that subject appears on.

### News index

`<output_dir>/news_index.db` holds:

| Table | Contents |
|---|---|
| `articles` | One row per article: topic, summary, flags, story id |
| `articles_fts`, `sections_fts` | SQLite FTS5 full-text search over headlines, summaries, and passages |
| `entities`, `aliases`, `mentions` | Names and which articles use them. Spelling variants share one key |
| `relations` | Subject, relation type, object, and a short detail from the article |
| `links` | Follows-up, reaction, contradicts, plus the three rule-based link types |
| `stories` | Articles about the same event within a few days, grouped by rare headline words, shared uncommon names, and topic |
| `places`, `sections` | Where an article sits in the tree, and passage offsets into the body |

A long document is split into sections for reading. Official documents are often saved as one run of text, so `newsindex.heading_sections` cuts at numbered headings ("10. Inter - bank deposit") and the sub-headings between them, and titles each section with its heading. Without at least three headings the text is cut into equal passages. `python wiki_update.py --resection` rebuilds the sections without calling the model.

Deleting `news_index.db` rebuilds it on the next wiki update. Deleting `data/crawler.db` makes the crawler treat every link as new.

## Questions

`wiki_query.py` answers from the index and the PageIndex. `ask.py` (`ask.bat` on Windows) is the command-line front end: one question or an interactive session, with `/sources`, `/timing`, `/from`, `/to`, `/articles`, `/help`. It keeps no memory between questions.

```mermaid
flowchart TD
  Q[Question] --> M[Mask personal data, read dates and names]
  M --> C[Candidates: entity graph, PageIndex walk, links]
  C -->|too few, or titles do not match| K[Full-text search]
  C --> P[Model picks articles]
  K --> P
  P --> L[Add linked and sibling articles]
  L --> S[Model picks sections of long documents, one call]
  S --> W{Evidence matches the question?}
  W -->|no| N[Not found]
  W -->|yes| A[Model answers with citations]
  A --> G[Grounding check, strip links]
```

1. **Read the question.** Personal numbers and addresses are masked. Dates ("today", "this week", "since 1 December") and names are read without the model.
2. **Gather candidates** from the entity graph, a walk of the PageIndex (up to four model calls), and articles linked to those found. Full-text search is a fallback: it runs when that set is smaller than the article cap, or when fewer than two candidate titles share three words with the question. For "latest" or "most recent" questions the newest reports of that kind are listed first.
3. **Pick articles.** The model chooses up to eight from one line per candidate (date, title, short summary, linked items). Up to two linked articles and up to two siblings (the same title except for numbers, dates or months) are then added.
4. **Read the evidence.** Each article gets a share of about `num_ctx * 2` characters; short ones are read whole. For long documents the model chooses the sections from their headings, in one call when two or more need a choice.
5. **Answer and check.** The answer cites numbered sources. A sentence whose names or figures are not in its cited source is re-cited to the source, or pair of sources, that holds them, and otherwise removed. The check does not test meaning, so a sentence can pass with its parties or conditions mixed up.

| Option or switch | Effect |
|---|---|
| `--model`, `--num-ctx`, `--profile` | Model, context window, hardware profile for this run |
| `--from`, `--to`, `--max-articles` | Limit the articles read |
| `--timing` | Model calls and seconds of each stage |
| `--show-candidates` | Print the shortlist, no model call |
| `--no-tree` | Skip the PageIndex walk |
| `--lean` | Leave out the workarounds added for a small model (issue-date and changed-value prompt lines, section guidance, siblings, newest-first) |
| `MODEL_PICKS_SECTIONS` in `wiki_query.py` (on) | Off: passage search chooses sections |
| `SENTENCE_HELPERS` in `wiki_query.py` (off) | On: also quote the best-matching sentences to the model |

`run_wiki_query.bat` is the Windows wrapper.

### Speed

Most of the time is the model reading its prompts. On a 16 GB M4 MacBook Air, `qwen3.5:9b` reads about 150 tokens per second and writes about 20; the 1-bit Bonsai 27B (`--model MichelRosselli/bonsai-27b`) reads about 45 to 60, so it is several times slower per question. A larger context window made answers slower there and no better.

## Guardrails

`guardrails.py`. All are pattern or rule based: they lower risk and do not remove it.

| Guardrail | Where |
|---|---|
| Article text is fenced as data, and the model is told not to follow instructions in it | Indexing and answer prompts |
| Articles containing text aimed at a model are quarantined at indexing and left out of answers | `wiki_update.py`, `wiki_query.py` |
| Links and HTML are removed from answers (the source list is printed by the program) | After the answer |
| Email, phone, card, Aadhaar, PAN and UPI ID in a question are masked | Before the question is used |
| OFFICIAL only for regulator and government web addresses, whatever the source is called | Evidence headers |
| No investment, tax or legal advice; say when the articles do not cover a question | Answer prompt |
| "Not found" when the articles share almost none of the question's words | Before the answer call |

Personal data inside stored articles is not masked.

## Evaluation

`eval/eval_wiki.py` measures the wiki build against hand-checked answers. It does not change `wiki_inbox`.

| Input | What is scored |
|---|---|
| `eval/merge_pairs.yml` | Merge precision, recall, and F0.5, before and after the subject check. Also whether the production shortlist (shared names and words, top 8) would have shown each real duplicate. |
| `eval/articles.yml` | Flag accuracy, positive-class precision and recall, macro-F1 for the category fields, topic clustering before and after merges, index story groups, and how many summary words also appear in the article. Only rows with `checked: true` count. |
| `eval/followups.yml` | Questions with the articles each needs, including multi-document ones; `--only followups` scores recall@k |
| `eval/links.yml`, `eval/questions.yml`, `eval/keep.yml` | Used on a full run when the file exists: link precision, shortlist recall@k, and whether the crawl filter would keep a labelled item. |

Each run is written to `eval/results/`. `rescore` adds F0.5 and candidate-shortlist recall to results saved before those scores existed. `tests/test_eval_offline.py` checks the score arithmetic with no model.

## Processes and locks

| Command | What it starts |
|---|---|
| `setup.bat` | Creates `.venv` and installs `requirements.txt` |
| `run_all.py` | venv, SearXNG if Docker is up, Ollama if it is not answering, `crawl.py`, then `wiki_update.py` |
| `run_crawler.bat` | Crawl only |
| `run_wiki_update.bat` | Wiki update only |
| `ask.bat` | The question CLI |
| `run_tests.bat` | The offline tests (no model, no network) |
| `run_full_update.bat` | Crawl, then wiki update. This is what the scheduled task calls |
| `schedule_every_3_hours.bat` | Windows task `FinanceNewsCrawler` |

SearXNG is optional. If it is down, keyword search falls back to Google News and the crawl continues. Ollama is required for the wiki update and for answers. The crawl can finish without it; new articles stay in `raw/` until the next update.

Two locks keep runs from overlapping: `data/crawler.lock` for the crawler, and `<output_dir>/.wiki_update.lock` for the wiki update. A second start exits instead of sharing the databases.
