# DataHound

**A multi-agent data pipeline that watches payment-app and money-transfer complaints filed
with the U.S. Consumer Financial Protection Bureau (CFPB), flags companies whose complaints
suddenly spike, predicts which complaints end with money back, links companies to CFPB
enforcement actions, and writes a brief in which every number is checked against the data.**

[![CI](https://github.com/AmpanaJayaram/datahound-/actions/workflows/ci.yml/badge.svg)](https://github.com/AmpanaJayaram/datahound-/actions/workflows/ci.yml)
[![Payments radar](https://github.com/AmpanaJayaram/datahound-/actions/workflows/radar.yml/badge.svg)](https://github.com/AmpanaJayaram/datahound-/actions/workflows/radar.yml)

<!-- LIVE-RESULTS:START -->
**Latest live run (December 2026, 36 months of real CFPB data):**

| | |
|---|---|
| Complaints collected | **140,402 of 140,402** the API reports (none missing, none duplicated, 0 failed rows) |
| Enforcement actions indexed | 386, from 17 listing pages; 60 detail pages parsed by 6 spawned agents |
| Spikes flagged | 64 company-months across 26 companies; the largest is Early Warning Services (Zelle) in January 2025 at 16,521 complaints, 479x its usual month, weeks after the CFPB sued it on December 20, 2024 |
| Who gets money back | ROC-AUC **0.851** on 26,566 complaints from 8 later months it never saw, vs 0.795 for a company-only baseline; the top tenth it ranks get relief 34.1% of the time vs 8.9% overall (3.8x) |
| Enforcement links | 15 complained-about companies also appear in CFPB actions, with $5.47 billion in civil penalties between them |
| Brief checked by the critic | 126 numbers, **126 grounded** (score 1.0) |

![A live run, replayed from its event log](docs/demo.gif)

Full report: [`reports/latest/brief.md`](reports/latest/brief.md) ·
[facts](reports/latest/facts.json) · [run summary](reports/latest/RUN.md)
<!-- LIVE-RESULTS:END -->

## Why this exists

Complaints are an early warning. A wave of "money not available when promised" or "fraud
or scam" complaints about one payment app usually shows up months before a regulator acts
or a bank's own fraud numbers move. The data is public, but turning it into a weekly signal
takes four different jobs that usually live in four different scripts:

1. **Collecting** from an API and from web pages without getting blocked or being rude.
2. **Cleaning** data you did not create, and refusing to continue when it is broken.
3. **Analysing** it with methods that hold up on messy, spiky counts.
4. **Reporting** it so that a reader can trust every number, even when an LLM wrote the prose.

DataHound does all four as separate agents with one job each, coordinated by an
orchestrator that handles parallelism, retries, caching and lineage.

## Architecture

```mermaid
flowchart LR
    subgraph Collect
        A[cfpb_complaints<br/>API, month slices] --> V[validator<br/>schema + quality gate]
        C[enforcement_crawler<br/>robots-aware crawl]
    end
    V --> S[enforcement_scout<br/>decides what to fetch]
    C --> S
    S -. spawns at run time .-> D1[enforcement_detail]
    S -. spawns .-> D2[enforcement_detail]
    S -. spawns .-> D3[...]
    V --> SP[spike_detector<br/>robust z-score]
    V --> R[relief_model<br/>logistic regression]
    V --> L[enforcement_linker]
    SP --> L
    S --> L
    L --> REP[reporter<br/>facts + brief + charts]
    SP --> REP
    R --> REP
    REP --> CR[critic<br/>every number grounded?]
```

| Agent | Job |
|---|---|
| `cfpb_complaints` | Pulls complaints from the CFPB search API in monthly slices, paginating by what the server actually returns. |
| `enforcement_crawler` | Crawls the enforcement-actions index, obeying robots.txt and a per-host rate limit. |
| `validator` | Pydantic schema, normalisation, de-duplication, quarantine of bad rows, and a quality gate that stops the run. |
| `enforcement_scout` | Reads the clean complaints, picks the enforcement actions worth reading (respondent matches a top company, or the summary is about payments) and **spawns** one `enforcement_detail` task per batch. |
| `enforcement_detail` | Fetches and parses action pages: forum, docket, status, products, civil penalty and redress. |
| `spike_detector` | Company-by-month counts, median/MAD robust z-score against each company's own last 12 months. |
| `relief_model` | Predicts "closed with monetary relief" from what is known at filing time, tested on later months only. |
| `enforcement_linker` | One profile per company: volume, growth, relief rate, on-time rate, spikes, enforcement history. |
| `reporter` | Builds `facts.json`, the markdown brief and charts. An optional LLM writes the summary in a draft, critique, revise loop. |
| `critic` | Independently checks that every number in the brief exists in `facts.json`, and fails the run if not. |

### What the orchestrator does

* Reads the pipeline from [YAML](pipelines/payments_radar.yaml), checks for unknown agents and cycles (Kahn's algorithm) before anything runs.
* Runs independent tasks in parallel, retries failures with backoff, and applies per-task timeouts.
* **Dynamic fan-out**: an agent can add tasks at run time. A task only counts as finished when everything it spawned has finished, and its dependents see the whole family's output.
* **Quality gates**: a `QualityGateError` is never retried and skips everything downstream, so bad data cannot produce a confident-looking report.
* **Content-addressed cache**: a task is fingerprinted by agent version, parameters and the hashes of its inputs. Unchanged tasks are restored instead of re-run, including the tasks they spawned.
* **Lineage**: `manifest.json` records every task's status, attempts, timing, metrics, parent and the hash of every artifact it read and wrote; `events.jsonl` is the full timeline.

### What the crawler does

* **robots.txt per RFC 9309**, written from scratch because Python's `urllib.robotparser` ignores `*` and `$` wildcards and uses first-match instead of longest-match. consumerfinance.gov's own file has `Disallow: *form-id=*`, which the standard library gets wrong.
* **Per-host rate limiting** that honours `Crawl-delay`, doubles its interval on 429/503 and eases back on success (AIMD).
* **Retries** for timeouts, connection errors, 429 and 5xx with exponential backoff, full jitter and `Retry-After` in either seconds or HTTP-date form. Other 4xx are not retried.
* **Disk cache with revalidation**: stale pages are re-requested with `If-None-Match` / `If-Modified-Since`, so an unchanged page costs a 304.
* Streams bodies with a size cap, normalises and de-duplicates URLs, strips tracking parameters, and keeps a count of every outcome.

## Measured results

### Offline benchmarks (reproducible: `datahound bench`)

Every benchmark runs locally, with fixed seeds, against a fake of the CFPB site that
[misbehaves on purpose](src/datahound/bench/fakesite.py). Raw output is in
[`benchmarks/results.json`](benchmarks/results.json).

**Crawling a hostile site.** 60 detail pages; the server fails 15% of requests with 503,
answers 429 to anyone faster than 60 requests a second, stalls 5% of responses, and links
to pages robots.txt forbids. Mean of 3 runs; the fake server's timing is real, so figures
move a little from run to run.

| Crawler | Pages recovered | robots.txt violations | 429s triggered | Requests |
|---|---:|---:|---:|---:|
| Naive `asyncio.gather` | 2.0 / 60 | 1.3 | 24.0 | 28 |
| Naive + 3 fixed-delay retries | 24.3 / 60 | 8.0 | 184.3 | 218 |
| **DataHound** | **60 / 60** | **0** | **0.7** | 78 |

Retrying harder without slowing down makes things worse: the naive crawler with retries
sends almost 3x the requests, triggers 184 rate-limit responses and still loses most pages.

**Finding spikes.** 50 trials x 40 companies x 36 months of Poisson counts with trend and
seasonality, 2,057 injected spikes of 2x to 4x.

| Detector | Precision | Recall | F1 |
|---|---:|---:|---:|
| Mean and standard deviation (z >= 3) | 0.575 | 0.865 | 0.687 |
| **Median and MAD (robust z >= 3.5)** | **0.848** | **0.983** | **0.909** |

The mean/std detector misses a company's second spike because the first one inflates the
standard deviation for a year. Median and MAD barely move.

**Catching invented numbers.** Correct summaries with one number swapped for a wrong one
(x0.6 to x2.0), across 3 data sets: the critic caught **42 of 46 (91%)** with **0 false
alarms** on 6 clean texts. All four misses were wrong figures that happened to equal another
true figure in the facts, the known limit of checking values without context.

**Caching.** The full pipeline offline: 5.4 s and 155 HTTP requests cold, **0.21 s and 0
requests** warm (13 of 15 tasks restored; the reporter and critic always re-run).

### Live run

The [Payments radar workflow](.github/workflows/radar.yml) runs the pipeline on live CFPB
data every Monday and commits the result to [`reports/latest/`](reports/latest/):
[`brief.md`](reports/latest/brief.md), [`facts.json`](reports/latest/facts.json), the
[run summary](reports/latest/RUN.md) and the full [manifest](reports/latest/manifest.json).

**What the live API taught the collector.** The first live run "succeeded" and was wrong:
it kept 42,425 unique complaints out of about 180,000 rows fetched, because the API
ignores the `frm` offset and returns the same first page every time. Each fix was found from
the run's own logs and then built into the offline fake site, so the tests now fail the way
the real API does:

1. Windows are split by days until each fits in one page (`date_received_max` turned out
   to be inclusive, so the windows no longer overlap).
2. A single day bigger than a page (a mass-complaint event in January 2025 brought up to
   14,490 in one day) is paged with `search_after` cursors taken from each hit's sort values.
3. A day deeper than the search index's 10,000-row window is finished from the other end,
   in ascending order, until the two halves meet.
4. Every window that comes back short of the API's own count is logged, and the run
   reports `records` next to `available`, so a gap can't hide behind a green check.

## Run it

```bash
git clone https://github.com/AmpanaJayaram/datahound-.git && cd datahound-
pip install -e ".[dev]"
make test      # 40 tests, offline, about 20 seconds
make bench     # the benchmarks above
make run       # live CFPB data -> reports/latest/
```

`datahound agents` lists the agents; `datahound run --help` shows the options (`--force`
ignores the cache, `--max-parallel` sets concurrency).

### LLM (optional and pluggable)

The pipeline needs no LLM and no API key. To have a model write the summary paragraph,
copy `.env.example` to `.env` and pick a provider:

| `DATAHOUND_LLM` | What it uses |
|---|---|
| `none` (default) | Deterministic template |
| `anthropic` | Claude via the official SDK (`pip install -e ".[anthropic]"`) |
| `openai` | Any OpenAI-compatible endpoint |
| `ollama` | A local model, free, nothing leaves your machine |
| `github` | GitHub Models, free with a GitHub token |

Whatever the provider, the critic checks the model's draft. If a number cannot be found in
the facts, the draft goes back with the list of bad figures; after two failed revisions the
template is used. The model can improve the writing, never the numbers.

## Responsible collection

* Only public data: the complaint database is published under CC0 and the enforcement
  pages are public records allowed by the site's robots.txt.
* One request per second per host by default, a descriptive User-Agent with a link to this
  repository, robots.txt checked before every request, and a day-long cache so weekly
  runs mostly re-download nothing.
* No personal data is collected beyond what the CFPB itself publishes; complaint narratives
  are not downloaded.

## Project layout

```
src/datahound/
  crawler/      robots.txt, rate limiter, fetcher, frontier, crawler
  core/         agent contract, artifact store, orchestrator
  agents/       the ten agents
  sources/      CFPB query builders and HTML parsers
  bench/        fake site and benchmarks
  grounding.py  the number checker used by the reporter and critic
  llm.py        pluggable LLM providers
pipelines/      pipeline definitions
tests/          unit tests plus full-pipeline tests against the fake site
```

## License

MIT. Data: CFPB Consumer Complaint Database (CC0) and CFPB enforcement action pages (public).
