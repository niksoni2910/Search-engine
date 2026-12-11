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
  Query[wiki_query.py]
  SearXNG --> Dedupe
  Google --> Dedupe
  Feeds --> Dedupe
  Dedupe --> Fetch --> Filter --> Save --> Read --> Index --> Pages --> Query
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

`crawler/fetch.py` downloads pages. It honours `robots.txt`, waits between requests to the same site, and identifies itself with `fetch.user_agent`. Google News links are decoded to the publisher URL one at a time. Trafilatura extracts the article text. Paywalled or blocked pages are kept as `status: partial` (headline and summary only).

`crawler/relevance.py` decides what is kept. An article needs one keyword, or weak finance terms from at least two different families. Ambiguous terms need their context words. Junk headline patterns and negative keywords are dropped first. `crawler/language.py` drops pages that are not English. `crawler/contacts.py` pulls phone numbers, emails, UPI IDs, and scam websites out of the text and labels each one official, scam-reported, or private.

`crawler/save.py` writes one Markdown file per article, with YAML front matter, under:

```
<output_dir>/raw/<domain>/<YYYY>/<MM>/<DD>/<slug>.md
```

Dates are India Standard Time. `crawler/taxonomy.py` picks the domain (`payments`, `fraud-and-cybersecurity`, `policy-and-regulation`, `companies-and-markets`, `global-finance`, `financial-services-and-technology`). `output_dir` defaults to `wiki_inbox` and is meant to sit inside an llmwiki workspace.

The run log is `logs/crawler.log`.

## Wiki update

`wiki_update.py` runs after a crawl. It will not start while another update holds `<output_dir>/.wiki_update.lock`. Hardware profiles live under `wiki:` in `config/settings.yml` (`mac_16gb`, `rtx_5080`). `auto` picks by operating system.

For each new file under `raw/`:

1. **Summarise.** One Ollama call (`prompts/local_article.md`) returns a topic, a short summary, NPCI relevance and impact, business lines, whether it is a law or a scam, organisations, and relations. `crawler/graph.py` maps free-form relation wording onto a fixed list of 25 types. A reply that does not match the schema is left for the next run.
2. **Store the record.** `entrystore.py` writes one row per article in `<output_dir>/wiki_entries.db`. Topic aliases, reviewed topics, and a merge log live in the same database. Raw files are never edited.
3. **Index.** `newsindex.py` updates `<output_dir>/news_index.db` for new or changed articles only.
4. **Link articles.** The model sees up to eight earlier articles from the last 30 days that share a topic, a story, or uncommon names, and may mark follows-up, reaction, or contradicts. Three further link types need no model: same circular, same scam identifier, and a rule that moved from proposed to in force.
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

Deleting `news_index.db` rebuilds it on the next wiki update. Deleting `data/crawler.db` makes the crawler treat every link as new.

## Questions

`wiki_query.py` answers from the index and the PageIndex.

1. Dates ("today", "this week", "since 1 December") and names in the question are read without the model.
2. Candidates come from the entity graph, a short walk of the PageIndex, and articles linked to those candidates. Full-text search is used only when that set is smaller than the article cap.
3. The model picks up to eight of those articles, reads them (passages, for a long article), and answers with numbered citations.

`run_wiki_query.bat` is the Windows wrapper. `--show-candidates` prints the shortlist and does not call the model. `--no-tree` skips the PageIndex walk.

## Evaluation

`eval/eval_wiki.py` measures the wiki build against hand-checked answers. It does not change `wiki_inbox`.

| Input | What is scored |
|---|---|
| `eval/merge_pairs.yml` | Merge precision, recall, and F0.5, before and after the subject check. Also whether the production shortlist (shared names and words, top 8) would have shown each real duplicate. |
| `eval/articles.yml` | Flag accuracy, positive-class precision and recall, macro-F1 for the category fields, topic clustering before and after merges, index story groups, and how many summary words also appear in the article. Only rows with `checked: true` count. |
| `eval/links.yml`, `eval/questions.yml`, `eval/keep.yml` | Used on a full run when the file exists: link precision, shortlist recall@k, and whether the crawl filter would keep a labelled item. |

Each run is written to `eval/results/`. `rescore` adds F0.5 and candidate-shortlist recall to results saved before those scores existed. `tests/test_eval_offline.py` checks the score arithmetic with no model.

## Processes and locks

| Command | What it starts |
|---|---|
| `setup.bat` | Creates `.venv` and installs `requirements.txt` |
| `run_all.py` | venv, SearXNG if Docker is up, Ollama if it is not answering, `crawl.py`, then `wiki_update.py` |
| `run_crawler.bat` | Crawl only |
| `run_wiki_update.bat` | Wiki update only |
| `run_full_update.bat` | Crawl, then wiki update. This is what the scheduled task calls |
| `schedule_every_3_hours.bat` | Windows task `FinanceNewsCrawler` |

SearXNG is optional. If it is down, keyword search falls back to Google News and the crawl continues. Ollama is required for the wiki update and for answers. The crawl can finish without it; new articles stay in `raw/` until the next update.

Two locks keep runs from overlapping: `data/crawler.lock` for the crawler, and `<output_dir>/.wiki_update.lock` for the wiki update. A second start exits instead of sharing the databases.
