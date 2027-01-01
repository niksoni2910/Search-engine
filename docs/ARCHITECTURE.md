# Architecture

The project collects finance and fintech news (with a focus on NPCI), keeps the articles that are relevant, and turns them into a local wiki that can be queried. Article text stays on this machine. A local model (Neutrino-2 by default; Strata, TensorFold and Ollama are alternatives) reads each article; nothing is sent to a remote model API.

One full pass is `python run_all.py`. It prepares the environment, starts search and the model if they are down, crawls, then updates the wiki. A failed step stops the later ones.

![Architecture diagram](architecture.svg)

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
  subgraph wiki [wiki/update.py]
    Read[Summarise with the local model]
    Index[News index]
    Pages[Wiki pages and PageIndex]
  end
  Ask[wiki/ask.py CLI]
  Query[wiki/query.py]
  Guard[wiki/guardrails.py]
  SearXNG --> Dedupe
  Google --> Dedupe
  Feeds --> Dedupe
  Dedupe --> Fetch --> Filter --> Save --> Read --> Index --> Pages --> Query
  Ask --> Query
  Query --> Check[Coverage check]
  Check --> Answer[Answer with citations]
  Check -.-> Unsure[Not found or did you mean]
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
| `prompts/topic_confirm.md` | The second look at one proposed merge |
| `prompts/article_links.md` | How the model links a new article to an earlier one |
| `prompts/daily_wiki_update.md` | Prompt for the older Claude-CLI path, `wiki/update_claude.py` |

`crawler/config.py` loads both YAML files into a `Config`. Keyword groups fall into two pools, `hot` and `all`. Both pools are searched on every run. `A + B` terms are searched as the two words together and match an article that contains both.

## Crawl

`crawl.py` is the entry point. `crawler/pipeline.py` runs one pass: discover, dedupe, fetch, extract, filter, save. Only one crawl runs at a time (`data/crawler.lock`). The operating system holds the lock and releases it when the process ends, even after a crash; the file itself stays behind and blocks nothing.

### Discover

`crawler/discover.py` builds a list of candidate links from three sources.

- **SearXNG** (`searxng/`, Docker, `127.0.0.1:8888`). JSON search for every keyword. Four workers (`searxng.workers`), a delay between queries on each worker. `searxng/make_settings.py` creates the local settings file from the example, including a secret key that is not committed. Bing often fails for a moment only, so the failed searches that Google News does not get are asked once more after all the others (`searxng.retry_failed`). If fewer than 5 of the first 50 are answered, the rest are left for the next run, because Bing may be down or limiting us.
- **Google News RSS.** Used for keyword search when SearXNG cannot be reached, and for each single search that came back with no results and at least one failed engine (blocked, rate-limited or broken; Bing reports an empty page as "parsing error"). At most `google_news.fallback_max_queries` such searches run, hot terms first, one at a time and alongside the SearXNG searches, and it stops after five refusals in a row. One failed engine is enough, because an engine can be blocked without saying so: on 29 December 2026 Brave returned nothing for a whole crawl and mostly reported no error, so it was taken out of `searxng.engines`. A search where every engine works and finds nothing does not trigger it. India edition for most groups, US edition for international groups. The `when:` operator follows the look-back window.
- **Fixed feeds.** Google News Business sections (India, US, UK), plus RBI, SEBI, the Federal Reserve, and the ECB. Section feeds only download items whose headline already contains a keyword. A feed that cannot be read does not stop the run; the feeds that failed are named in one warning at the end of the log.

Each keyword looks back to the last time that same query worked, with a 30-minute overlap: at least `filter.window_hours` (4) and at most `filter.max_age_hours` (48). A failed search is not counted, so the next run looks back further for it. SearXNG is asked for the past day, or for the past week when the look-back is over a day, and older results are dropped. When several searches find the same article, the longest look-back decides. An article too old for its search but within the limit is not remembered as old, because a search that failed until now may still need it. Feeds use the previous crawl as their look-back.

### Dedupe, fetch, filter, save

`crawler/store.py` keeps `data/crawler.db`, a SQLite record of every link already handled. Its `queue` table holds links that were found but have no result yet: a link goes in as soon as its search finishes and leaves when it is saved, filtered or failed. If a run is cut short, the next one finishes what is left before it searches, and does not repeat searches the interrupted run completed within the last hour (unless `--sources` is given). Leftover links are dropped after `filter.queue_hours` (24), or after three runs have started on them. An article's age is judged from the start of the run that found it, so it does not expire while it waits. Near-duplicate headlines are skipped as well: of the copies found in one run the best is downloaded, and up to `filter.spares_per_story` (3) others wait and are tried in turn only if it cannot be read (paywall, blocked, no date). An article that was read and rejected ends the story, since the others say the same. Known articles can be downloaded again, at most once per `versions.recheck_hours`, and saved as `<name>-v2.md` when the text has changed enough. Older files are left in place.

`crawler/fetch.py` downloads pages. It honours `robots.txt`, waits between requests to the same site, and identifies itself with `fetch.user_agent`. Google News links are decoded to the publisher URL one at a time. Trafilatura extracts the article text. When a page has almost no text but shows a PDF in a frame, as SEBI's circulars and orders do, the PDF is downloaded under the same rules and read with `pypdf` (up to 60 pages and 15 MB; a scanned PDF has no text and is not saved). A link that is itself a PDF is read the same way, recognised by its content; if the search gave no date, the day the file was made is used and the article is marked `date_from: pdf_file`. Feed dates with no time, such as SEBI's "24 Dec, 2026 +0530", count as the end of that day. A page without full text (paywalled, blocked or too short) is not saved; it is recorded as failed and retried up to `fetch.max_attempts`.

`crawler/relevance.py` decides what is kept. An article needs one keyword, or weak finance terms from at least two different families. Ambiguous terms need their context words. Junk headline patterns are dropped first. `negative_keywords` (names mistaken for UPI or BHIM) drop an article wherever they appear; `negative_topics` (off-topic subjects such as "recipe") do so only when the headline has no keyword and the feed is not kept in full. An article needs `filter.min_words` words (150), or `filter.min_words_official` (60) from official feeds and sites. `crawler/language.py` drops pages that are not English. `crawler/contacts.py` pulls phone numbers, emails, UPI IDs, and scam websites out of the text and labels each one official, scam-reported, or private.

`crawler/save.py` writes one Markdown file per article, with YAML front matter, under:

```
<output_dir>/raw/<domain>/<YYYY>/<MM>/<DD>/<slug>.md
```

Dates are India Standard Time. `crawler/taxonomy.py` picks the domain (`payments`, `fraud-and-cybersecurity`, `policy-and-regulation`, `companies-and-markets`, `global-finance`, `financial-services-and-technology`). `output_dir` defaults to `wiki_inbox` and is meant to sit inside an llmwiki workspace.

The run log is `logs/crawler.log`.

## Wiki update

`wiki/update.py` runs after a crawl. It will not start while another update holds `<output_dir>/.wiki_update.lock`. The model and its sizes come from a hardware profile (see Hardware profiles).

For each new file under `raw/` (`--first FILE` indexes the listed files before the rest):

0. **Screen.** An article whose text tries to instruct a model is not indexed; it is listed in `<output_dir>/quarantine.txt` (see Guardrails).
1. **Summarise.** One Ollama call (`prompts/local_article.md`) reads up to `max_chars` of the text (12,000 on the Mac profile, 60,000 on the RTX profile) and returns a topic, a short summary, NPCI relevance and impact, business lines, whether it is a law or a scam, organisations, and relations. `crawler/graph.py` maps free-form relation wording onto a fixed list of 25 types. A reply that does not match the schema is left for the next run.
2. **Store the record.** `wiki/entrystore.py` writes one row per article in `<output_dir>/wiki_entries.db`. Topic aliases, reviewed topics, and a merge log live in the same database. Raw files are never edited.
3. **Index.** `wiki/newsindex.py` updates `<output_dir>/news_index.db` for new or changed articles only.
4. **Link articles.** The model sees up to fifteen earlier articles, of any age, that share a topic, a story, or uncommon names, and may mark follows-up, reaction, or contradicts. Three further link types need no model: same circular, same scam identifier, and a rule that moved from proposed to in force.
5. **Merge topics.** New topic names are compared with existing ones that share uncommon names or words. The model merges real duplicates. Each proposed merge is then put to the model again on its own, with more headlines; when topics have already been merged in a chain, every one of them is compared with the page it would end up on. Merged names are remembered, so later articles land on the surviving topic.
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

A question asking for news of a date opens only those days. A question without a date starts at the latest month and opens an older month only while more evidence is needed. Inside a month the walk is domain, then subject, then only the days that subject appears on. The walk has four model calls; after they are used up, branches already chosen are still opened, taking the children that share most words where there are too many.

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

An article longer than about 4,800 characters is divided into sections by the model: it is shown the text as numbered short passages, and says where each section starts and what to call it. The division is cached by the text's hash. If the call fails, the text is cut by size. `python wiki/update.py --resection` asks the model again for every article.

## Questions

`wiki/query.py` answers from the index and the PageIndex. `wiki/ask.py` (`scripts\ask.bat` on Windows) is the command-line front end: one question or an interactive session, with `/sources`, `/timing`, `/from`, `/to`, `/articles`, `/help`. An interactive session remembers its conversation until `/new` (see Conversations). On a terminal the answer streams letter by letter (`answer_events` and `wiki/typewriter.py`): the model's text is shown as it arrives, each sentence is checked when it is complete with the same per-sentence check as `scrub_citations`, and the terminal is corrected where the check changed or dropped it (ANSI cursor moves; nothing unchecked is left on screen, also if the model stops early). Replies are cached the same way whether streamed or not, and a cache hit appears at once.

Whether the archive covers a question is judged twice, both times without any list of words or thresholds that belong to one archive. First `guardrails.weak_evidence`: do the chosen articles share at least two of the question's words (cheap, no model). If they do, `wiki/clarify.py` `covers()` asks the model one short question with the articles' titles, dates, summaries and the first 2,000 characters of the text read (with 500 it took a detail it could not see for one the article lacks): are these about what is asked, or about a different subject, event, period, or does the question assume something none of them reports? The model writes its reason before the verdict, with room for 400 tokens: a reply cut off before the verdict counts as covered and would let the question through. A failed call counts as covered too, so the check can stop an answer but never break one (`--no-judge` skips it). When either check says no, `ask.py` does not just print "Not found": `similar_stories()` asks the model which of the top candidates are about the question's own subject (strictly; none is a normal reply), and `clarification()` turns them into one plain question. With similar stories it offers up to three short descriptions (one story each, never headlines or lists of names) to pick from, or a yes/no for one; with none it asks which company, organisation or product is meant. The pick re-runs the question on that article (`query.py --about ID`). `--no-clarify` turns the prompt off, and a run that cannot ask prints the choices as plain lines. `query.py --rewrite` additionally asks the model for extra search terms; it is off by default because the terms lowered recall in the eval.

Model replies to a question are saved for 30 days in `<output_dir>/wiki/reply_cache.db`, keyed on the whole request and the model's digest, so asking the same question over unchanged articles does not run the model again. `--no-cache` skips this. Every request also asks Ollama to keep the model loaded for 30 minutes (`wiki/replycache.py`).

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

1. **Read the question.** Personal numbers and addresses are masked. Dates and names are read without the model. A date limits the articles by publication date only when the question is about when the news came out ("today", "this week", "since 1 December", "news in March"). A data month or a due date ("trade deficit in October") filters nothing; `--from` and `--to` always do.
2. **Gather candidates** from the entity graph, and a walk of the PageIndex (up to four model calls). Links between these candidates are noted and count towards their score. Full-text search is a fallback: it runs when that set is smaller than the article cap, or when fewer than two candidate titles share three words with the question. For "latest" or "most recent" questions the newest reports of that kind are listed first.
3. **Pick articles.** See how articles are ranked, below. The model chooses up to eight from one line per candidate (date, title, short summary, linked items). Up to two linked articles and up to two siblings (the same title except for numbers, dates or months) are then added.
4. **Read the evidence.** Each article gets a share of about `num_ctx * 2` characters, up to 40,000 each; short ones are read whole. For a long document that does not fit, the first 4,800 characters are read and the model chooses further sections from their titles, in one call for all long documents. The model made those sections when the article was indexed (see News index).
5. **Answer and check.** The answer cites numbered sources and is checked statement by statement: each sentence and each line of a list on its own, so one bad item does not remove the rest. A sentence whose names or figures are not in its cited source is re-cited to the source, or pair of sources, that holds them, and otherwise removed. That check does not test meaning. With `check_meaning: true` in the profile (Neutrino-2), `wiki/meaning.py` then shows the model each cited sentence with the passages of its source that share most with it, and drops the sentence only when the source contradicts it; "unclear" and a failed call keep it. In a test, all 16 hand-written reversals (approved for rejected, who did what to whom, rose for fell) and 61 of 78 written by the model were caught, and of 88 correct sentences only two fragments were flagged, which are now skipped. The checks run beside the answer and add 2 to 4 seconds; `--no-meaning` skips them. A subtle change of meaning can still pass.

### How articles are ranked

The program chooses up to 25 candidates using points; the model then chooses up to eight of those.

**1. Collect candidates** from: articles that mention a name in the question, articles the PageIndex walk reaches, and keyword search (only when there are fewer than eight, or fewer than two titles share three words with the question).

**2. Score.** An article found several ways adds up its points.

| Signal | Points |
|---|---|
| Names a specific entity from the question | 1.0 (0.3 if only very common names were found) |
| Question words in its title, for articles matched by name | up to 1 per word, more for rarer words; at most 2 in total |
| Found by the PageIndex walk | 1.0 |
| Found by keyword search | up to 0.6, less for lower positions |
| Each extra way it was found, including a link to another candidate | 0.3 |
| Recency, counted back from the newest candidate | 0.4 within 3 days, 0.25 within 14, 0.1 within 60 |

The highest 25 go forward, newer first on a tie. For "latest" or "most recent" questions, up to three of the newest reports with matching titles are moved to the top.

**3. Model pick.** The model sees one line per candidate: `id | date | title | first 160 characters of the summary | linked: ...`, in points order but without the points or full text. It returns up to eight ids, possibly fewer or none. It is told to take direct answers first, cover both sides of a comparison, and prefer newer articles only on a tie. If the call fails twice, the top eight by points are used.

**4. After the pick.** Up to two linked articles and two siblings from the same 25 are added, within eight in total. The set is sorted newest first, so `[1]` in an answer is the latest article, not the best match.

An article can be missed by ranking below 25, or by being passed over because its title and summary do not show what is inside. `--show-candidates` prints the 25.

| Option or switch | Effect |
|---|---|
| `--model`, `--num-ctx`, `--profile` | Model, context window, hardware profile for this run |
| `--from`, `--to`, `--max-articles` | Limit the articles read |
| `--timing` | Model calls and seconds of each stage |
| `--stream`, `--no-stream` | Show the answer as it is written (default when printing to a terminal). On a terminal it appears letter by letter; each sentence is checked against its cited source when it is complete, and a sentence the check changes (a source number corrected) or drops is erased and replaced on screen, so what is left is the same text as without streaming. Into a pipe or file there is nothing to erase, so each checked sentence is written once complete |
| `--show-candidates` | Print the shortlist, no model call |
| `--no-tree` | Skip the PageIndex walk |
| `--lean` | Leave out the workarounds added for a small model (issue-date and changed-value prompt lines, section guidance, siblings, newest-first) |
| `MODEL_PICKS_SECTIONS` in `wiki/query.py` (on) | Off: passage search chooses sections |
| `SENTENCE_HELPERS` in `wiki/query.py` (off) | On: also quote the best-matching sentences to the model |

`scripts\run_wiki_query.bat` is the Windows wrapper.

### Speed

Most of the time is the model reading its prompts. On the Mac, the default Bonsai model reads about 45 to 60 tokens per second and writes about 20, so a question takes 3 to 7 minutes. The earlier default, `qwen3.5:9b`, reads about 150 tokens per second and answers in 1 to 2 minutes, but got fewer of the test questions right. A larger context window is slower (about 17 to 25 percent) and lets the model read more of each long document.

### Conversations

A question can lean on the ones before it ("why the second one?", "and HDFC?"). `clarify.complete_question()` shows the model the conversation and the new message, and gets back one question that stands alone; candidates, coverage check, answer and sentence check then work on that question exactly as if it had been typed, and the output says `Read as: ...`. Earlier answers are never used as evidence, only to understand the question. A message that already stands alone is used word for word, and so is one the model completes with a name or figure that nobody mentioned, or when the call fails.

The memory follows the context window: as many of the newest exchanges as fit in `num_ctx` characters, about a third of the window (131,072 characters with Neutrino-2 at 131k). It is a call of its own, so it takes nothing from the articles. In a test of 44 messages, 42 were read correctly, and all 13 that stood alone were left untouched. It adds about a second to a follow-up, and about 5 seconds when the memory is full.

`ask.py` keeps the conversation while it runs. The web page keeps the last 50 in the browser's own storage on this PC, sends the current one along (`query.py --history-stdin`), and can reopen or delete them.

## Web page

`start_web.bat` runs `web/server.py` (standard library only) and opens `http://127.0.0.1:8765`. The page, `web/index.html`, has two views: **Ask** (the answer as it is written, sources, and the "do you mean" choices) and **News** (search and filter the saved articles, and read one with its linked articles and story). Browsing needs only the index; asking needs the model server.

Each question runs `wiki/query.py` as its own process, so the page gets the same coverage and sentence checks as the command line, and Stop or closing the page ends the process. At most two questions run at once. The server listens on `127.0.0.1` only, refuses requests from other web sites, opens the database read-only and puts archive and model text on the page as text, never as HTML. It has no login: do not expose it to a network as it is.

## Hardware profiles

The system is the same on both machines; the profile under `wiki:` in `config/settings.yml` sets the model and sizes. `wiki.profile: auto` picks `mac_16gb` on a Mac and `rtx_5080` otherwise, and `--profile NAME` overrides it for one run.

| | `mac_16gb` | `rtx_5080` |
|---|---|---|
| Machine | MacBook Air M4, 16 GB unified memory | Windows PC with an RTX 5080 |
| Model | `MichelRosselli/bonsai-27b` (1-bit, 4.4 GB) | `qwen3.6:35b` (23 GB) |
| Context (<code>num_ctx</code>) | 16,384 tokens | 65,536 tokens |
| Evidence shared by the chosen articles | about 32,000 characters | about 131,000 characters |
| Article text read when indexing (<code>max_chars</code>) | 12,000 characters | 60,000 characters |
| Articles per wiki update (<code>max_files</code>) | 50 | 0: all new articles |
| Reasoning (<code>think</code>) | off | off |
| Measured speed | reads about 45 to 60 tokens/s, writes about 20; a question takes 3 to 7 minutes | not measured |
| Commands | `.venv/bin/python wiki/ask.py`, `wiki/query.py`, `wiki/update.py` | `scripts\ask.bat`, `scripts\run_wiki_query.bat`, `scripts\run_full_update.bat` |

The settings file calls the RTX machine a "32 GB GPU", but an RTX 5080 has 16 GB. The 23 GB model would then run partly from system memory and slowly. Check with `nvidia-smi` and `ollama ps` before relying on that profile.

## Model server

The second profile is `rtx_5080_strata` (`--profile rtx_5080_strata`): Strata (installed under `%LOCALAPPDATA%\Strata`) serving Qwen3.6-35B-A3B (`UD-Q4_K_XL`, about 22 GB, part of it held in system memory) as `qwen3.6-35b-a3b-ud-q4_k_xl` on port 8081 with a 65,536-token window (`--context 64k`; `num_ctx` in the profile must match). `start_strata.bat` starts it (1 to 2 minutes to load, then it runs in the background; stop it with `strata launch --stop`). It needs most of the GPU: with another model server loaded it refuses to start ("a context of 65536 tokens does not fit on this graphics card"), so stop TensorFold or unload Ollama first. Answers stream from it (server-sent events), structured output works, and its text is intact for characters such as ’ and —.

The default profile, `rtx_5080_neutrino`, serves Neutrino-2 (FermionResearch/Neutrino-2, a 26.4B reasoning model compressed to 4.8 GB, built on Inkling-2-Mini) through Fermion Research's own server: `start_neutrino.bat` runs `fermion serve neutrino-2 --ctx 131k` from a separate environment (`C:\Users\AI\fermion-env`, `pip install -U fermion-research`), OpenAI-compatible at `http://127.0.0.1:8000/v1`, about 96 s to start the first time (it downloads the weights and a cuBLAS library). Structured output, streaming and the thinking switch all work; a call takes about 0.4 s and a whole question about 10 s. It needs a GPU of its own: stop Strata first (`strata launch --stop`). Its server does not hold the model strictly to a JSON schema: about 1 long reply in 15 had a stray character, so `wiki/backend.py` shows the model a complete reply that does not parse, or lacks a required field, together with the form it should have, and asks once more (4 of 61 section calls failed before, none after; about 1 coverage verdict in 110 came wrapped in a copy of the schema and was missed). Thinking stays off for picking articles because it lowered recall (questions 86% against 91%, follow-ups 92% against 99%). With thinking off it ignores the answer prompt's instruction to cite (13 cited sentences in 56 answers), so the profile sets `think: false` for picking articles and the coverage check but `answer_think: low` for the answer (a profile option: the answer step's thinking, defaulting to `think`); then it cites (86 cited sentences, all supported) and a question takes about 15 s instead of 10.

The other engines stay as profiles for comparison. `rtx_5080_tensorfold`: TensorFold's native Windows build serving `Qwen3.5-9B-MLX-4bit` as `qwen35-9b` on port 8090 with a 32,768-token window (`--context` in the bat file; `num_ctx` in the profile must match, since the server fixes the window at start; 1.17 GiB per stream on top of the 5.27 GiB weights). The eval scores are the same at 16,384 and 32,768, because the eval only scores the title pick; the larger window lets `query.py` read about 65,000 characters of evidence instead of about 32,000. `start_tensorfold.bat` starts it (stop Strata and unload any Ollama model first; the 9B needs about 6 GB of VRAM). The build is from source under `C:\Users\AI\tf-win` (Zig 0.17.0, CUDA 13.2 compiler, Visual Studio C++; `zig build native install -Dsm=120`), plus `tfgrammar.dll` (`zig build grammar -Dxgrammar=DIR`, xgrammar v0.2.8), which structured output needs: without it every request that carries a JSON schema gets HTTP 400. On the RTX 5080 the 20-article benchmark averaged 4.1 s per article (WSL build: 4.6 s) and the eval scored 93% on questions and 88% on follow-ups. `wiki/model.py` holds the one function that makes these calls.

By default every model call goes to Ollama. `wiki/backend.py` can send the same requests to any server with an OpenAI-style chat API instead: set `backend: openai` and the server's `url` in a profile of `config/settings.yml` (a commented example is there). Callers still build Ollama-style requests; `backend.post()` converts them to `/v1/chat/completions` and turns the reply back, so the rest of the code is unchanged. The key is read from `TENSORFOLD_API_KEY` or `OPENAI_API_KEY`.

What does not carry over: `num_ctx` (an OpenAI-style server fixes the context when it starts, for example `tensorfold run MODEL --serve --port 8090 --context 16384`), `keep_alive` (the server stays loaded) and Ollama's own options. `think` becomes `chat_template_kwargs.enable_thinking`, `format` becomes a JSON-schema `response_format`, and `num_predict` becomes `max_tokens`. The reply cache keys on the model entry from `/v1/models` instead of Ollama's digest.

Tried on the Mac (MacBook Air M4, 16 GB, December 2026), with the 20-article sample in `eval/bench_summaries.py`:

| Server and model | Result |
|---|---|
| TensorFold, `mlx-community/Qwen3.5-9B-MLX-4bit` | Worked: 20 of 20 articles, 48.9 s each, topics and summaries close to the Ollama run's, NPCI flag the same on 18 of 20. Slower than the Ollama update (about 29 to 40 s per article, not run on the same sample). |
| TensorFold, `prism-ml/Bonsai-27B-mlx-1bit` | Refused to load: "the native Qwen (27B class) engine cannot load ... (BadAffine)". |

TensorFold limits Metal on this Mac to about 10.7 GiB, so a second model, or Ollama with a model loaded, can push it into "critical memory pressure" and it then answers 503. Free Ollama's model first (`curl localhost:11434/api/generate -d '{"model":"NAME","keep_alive":0}'`). Port 8080 may already be taken; the tests used 8090. Strata was installed but not tested.

### Ollama settings on the Mac

Three settings were changed for the 16 GB Mac and made permanent by a login item:

| Variable | Value | Why |
|---|---|---|
| `OLLAMA_KV_CACHE_TYPE` | `q8_0` | the context cache at 8 bits: 544 MiB instead of 1024 MiB at 16,384 tokens |
| `OLLAMA_FLASH_ATTENTION` | `1` | needed for the 8-bit cache |
| `LLAMA_ARG_CACHE_RAM` | `0` | turns off the saved-prompt store, which the hybrid Bonsai model could not reuse anyway |

`~/.ollama/apply-env.sh`, run by `~/Library/LaunchAgents/local.ollama-env.plist` at login, sets them and restarts Ollama once if it started without them. It has not been tested through a reboot. To undo: `launchctl bootout gui/$(id -u)/local.ollama-env; rm ~/Library/LaunchAgents/local.ollama-env.plist ~/.ollama/apply-env.sh`, then `launchctl unsetenv` each variable and restart Ollama.

## Guardrails

`wiki/guardrails.py`.

| Guardrail | Where |
|---|---|
| Article text is fenced as data, and the model is told not to follow instructions in it | Indexing and answer prompts |
| Articles containing text aimed at a model are quarantined at indexing and left out of answers | `wiki/update.py`, `wiki/query.py` |
| Links and HTML are removed from answers (the source list is printed by the program) | After the answer |
| Email, phone, card, Aadhaar, PAN and UPI ID in a question are masked | Before the question is used |
| OFFICIAL only for regulator and government web addresses, whatever the source is called | Evidence headers |
| No investment, tax or legal advice; say when the articles do not cover a question | Answer prompt |
| "Not found" (plus a "did you mean" question) when the articles share almost none of the question's words, or the model says they are about something else than asked | Before the answer call |

Personal data inside stored articles is not masked.

## Evaluation

`eval/eval_wiki.py` measures the wiki build against hand-checked answers. It does not change `wiki_inbox`.

| Input | What is scored |
|---|---|
| `eval/merge_pairs.yml` | Merge precision, recall, and F0.5, before and after the second look. Also whether the production shortlist (shared names and words, top 8) would have shown each real duplicate. |
| `eval/articles.yml` | Flag accuracy, positive-class precision and recall, macro-F1 for the category fields, topic clustering before and after merges, index story groups, and how many summary words also appear in the article. Only rows with `checked: true` count. |
| `eval/followups.yml` | 24 questions with the articles each needs, including multi-document ones; `note` holds the expected answer, checked against the article text. `--only followups` scores recall@k. A profile with its own file, `eval/followups_<profile>.yml` (the Mac has `followups_mac_16gb.yml`), uses that instead |
| `eval/questions.yml` | 39 questions, each with the `raws` that answer it and the `k` they must appear within; `--only questions` scores recall@k and "at least one gold article". 12 are the original set (SpiceJet, Tata Sons, Reliance, digital euro and others). 22 cover single stories not used before (IPO listings, RBI directions, stablecoin rules, scams, state schemes, courts). 5 are harder: vague wording, several stories at once, or a date ("Which companies made their stock market debut on 18 December?"). `--file eval/paraphrases.yml` runs the first 12 reworded; `--rewrite` adds the model's extra search terms. |
| `eval/not_found.yml` | 32 questions the archive cannot answer, in 7 kinds: `absent` (a company or event with no article, checked against the index), `offscope` (not news at all), `near` (names something the archive has but asks for a fact or year it does not hold), `wrongdate` (a date outside the archive), `future`, `falsepremise` (assumes an event that did not happen), `mixed` (one entity in the archive, one not). `--only notfound` runs the retrieval as `query.py` does and applies the "Not found" gate (nothing picked, fewer than two shared question words, or the model's coverage check; `--no-judge` leaves the model out to show what it adds). A date with nothing on it that falls back to the nearest earlier articles counts as handled, because the answer says so. It reports the share stopped per kind, the **false alarm** rate (the gate firing on the 39 answerable questions of `questions.yml`), and the prompts the user would get instead of a bare "Not found", checked for being a question with at most three short choices. The gate reads the articles' whole text, more than `query.py` reads. |
| `--only answers` | Runs `query.py` end to end (about 30 s a question) on the follow-ups that have `facts` and on `not_found.yml`: **facts** (each `facts` entry is a list of acceptable wordings, such as a date or amount, written alike before comparing: `December 10, 2026` = `10 December`, `\u20b91,200` = `Rs 1,200`); **citations** (each sentence citing [n] shares at least two content words with that article, a rough word check); **declines** (for unanswerable questions, the model reads the reply and says whether it declines or answers; stock phrases only if that call fails). Answers are saved in `eval/results/` to read when a check fails. |
| `eval/typos.yml` | 19 of the `questions.yml` questions with one or two typing mistakes (swapped, missing, doubled or neighbouring letters) and the same gold articles. Run `--only questions --file eval/typos.yml` and compare with the same questions typed correctly; the gap is what typos cost. |
| `eval/links.yml`, `eval/keep.yml` | Used on a full run when the file exists: link precision, and whether the crawl filter would keep a labelled item. |

Gold sets are built from the news index: take a story (`articles.story_id`), write a question the story answers, and list its `raw` paths; every fact in a `note` is read from the article body, not from a summary. Only articles that really answer the question belong in `raws`, because a missing gold article counts as a miss. The picker, not the model's answer, is what is scored. A question with a single article or a clear name scores near 100%; the hard ones are the ones that move. Latest runs. Strata (Qwen3.6-35B-A3B): 94% over 39 questions and 94% over 24 follow-ups, with at least one gold article found in 100% and 96%. Typing mistakes: the same 19 questions score 95% typed correctly and 82% with typos (at least one gold article: 100% against 90%); two questions with a misspelt name ("SpicJeet", "Aotmberg") found nothing. Not found: the gate (words, then the model's coverage check) stops all 32 unanswerable questions, in seven kinds, and none of the 39 answerable ones. With `--no-judge` (words only) it stops about 78%. Answers (`--only answers`, a full answer per question): 90% of the expected facts are in the answer and every fact in 83% of the 24 follow-ups; 100% of 106 cited sentences are supported by the article they cite; all 32 unanswerable questions are declined. Neutrino-2, the default, with a 65k window: 92% and 99% on questions and follow-ups, 94% typed correctly and 84% with typos, all 32 unanswerable questions stopped with 0 false alarms, 96% of facts and every fact in 96%, 100% of 87 cited sentences supported (it cites only with `answer_think: low`, see Model server), all 32 declined. TensorFold (Qwen3.5-9B): 92% and 92% on questions and follow-ups, 91% / 78% typed correctly / with typos, all 32 stopped with 1 false alarm; its 88% of facts and 79% for every fact are from before the coverage check was given more text, because the server now hangs on one section-picking request (about 13,000 characters with a JSON schema) and cannot finish the answers test. Building the wiki from 150 labelled articles, Neutrino-2 (2.9 s per article at 32k) against Strata (10.7 s): NPCI relevance 92% and 96% correct, horizon 79% and 70%; both find under half of the law articles (recall 42% and 46%). A reply that never arrives (hung or failed request) is retried once, then listed as "no reply" and left out of the scores; a Strata reply that fails its own schema check (HTTP 502 `structured_output_failed`) counts as a bad reply, which the callers already retry. Two control questions were fixed in this round: one used "this week", which drifts with today's date, and its gold list had three unrelated articles.

Each run is written to `eval/results/`. `python eval/report.py` turns the latest run of each test into `eval/results.html` (scores, the questions that missed, typo and not-found breakdowns, and a model/engine comparison); run it again after an eval. `rescore` adds F0.5 and candidate-shortlist recall to results saved before those scores existed. `tests/test_eval_offline.py` checks the score arithmetic with no model.

## Processes and locks

| Command | What it starts |
|---|---|
| `scripts\setup.bat` | Creates `.venv` and installs `requirements.txt` |
| `run_all.py` | venv, SearXNG if Docker is up, Ollama if it is not answering, `crawl.py`, then `wiki/update.py` |
| `scripts\run_crawler.bat` | Crawl only |
| `scripts\run_wiki_update.bat` | Wiki update only |
| `scripts\ask.bat` | The question CLI |
| `start_web.bat` | The web page (see Web page) |
| `scripts\run_tests.bat` | The offline tests (no model, no network) |
| `scripts\start_searxng.bat` | Starts SearXNG (Docker) |
| `scripts\run_full_update.bat` | Crawl, then wiki update. This is what the scheduled task calls |
| `scripts\schedule_every_3_hours.bat` | Windows task `FinanceNewsCrawler` |

SearXNG is optional. If it is down, or its engines fail, keyword search falls back to Google News and the crawl continues. Ollama is required for the wiki update and for answers. The crawl can finish without it; new articles stay in `raw/` until the next update.

Two locks keep runs from overlapping: `data/crawler.lock` for the crawler, and `<output_dir>/.wiki_update.lock` for the wiki update. A second start exits instead of sharing the databases.
