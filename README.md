# GitScour 🔭

> A high-performance, queryable knowledge base of public GitHub repositories with at least 500 stars categorized by domain, subsystem, and artifact distinction. Hosted on **GitHub Pages**, with scheduled catalog refreshes.

![GitScour Preview](https://img.shields.io/badge/Status-Live%20Preview-success?style=for-the-badge)
![Hosting Cost](https://img.shields.io/badge/Hosting%20Cost-%240.00%2Fmo-blue?style=for-the-badge)

See the [catalog snapshot report](docs/CATALOG_SNAPSHOT.md) for the pack date, exact counts, and changes since the previous refresh. The web Explorer shows the actual loaded count and snapshot date; the Changelog lists new catalog entries.

---

## ⚡ Core Architecture

GitScour eliminates traditional backend database costs by combining static pre-indexing with in-browser query execution:

1. **Ingestion & Classification Pipeline (`pipeline/`):**
   * Deterministic taxonomy engine classifying repositories across 4 orthogonal dimensions:
     * **Artifact Type:** `Library / SDK`, `Developer Tool / CLI`, `Framework`,
       `System Service / Engine`, `Curated List / Docs`, `Template / Starter`, and
       `Application / Service` — the fallback bucket when no rule fires.
     * **Domain / Genre:** `Databases & Storage`, `AI & Machine Learning`, `Cloud & Infrastructure`, `Security & Cryptography`, `Developer Tooling & Compilers`, `Web Platforms`.
     * **Architectural Subsystem:** `Vector Database`, `Distributed SQL Engine`, `LLM Inference & Serving`, `Service Mesh`, etc.
     * **Primary Language & Runtime**.
   * Labels curated lists and learning resources separately so Explorer users can filter by artifact type.

2. **Web Explorer & In-Browser SQL Studio (`web/`):**
   * **Explorer Mode:** Client-side filtering across domains, subsystems, star thresholds, languages, license tiers, and topics. Inspectors fetch only their Tier-2 detail shard; large domains are split into smaller files by repository ID. The **Newest repositories** quick filter sorts by GitHub creation date; **Recently pushed** sorts by latest push. **Rising** shows additions and star changes since the previous snapshot (additions can include older projects newly found by search). Sort, activity and minimum signal are preserved in shareable URLs; the readable fallback keeps search and filters available if the packed index cannot load.
   * **Search latency:** a 2026-12-26 catalog smoke run measured **0.08–0.95 ms medians** across its three representative ranked queries (`sql vector`, `simd`, `raft`); `web/smoke-test.mjs` reports current medians and hard-fails any ranked query above **50 ms**. See the [catalog snapshot](docs/CATALOG_SNAPSHOT.md) for current repository counts and GitHub sweep coverage.
   * **Topic cloud & Ecosystems tab:** per-domain topic cloud from `facets.topics_by_domain`, plus a co-occurrence graph (`topic-map.json`: term frequency >= 25, pair count >= 10, top-10 edges per topic) built at pack time by `pipeline/topicmap.py` — click a node to filter the catalog.
   * **SQL Studio Mode:** WebAssembly SQL execution console allowing arbitrary queries
     (`SELECT`, `WHERE`, `ORDER BY`, `LIMIT`) with one-click CSV export; mutation
     statements (`INSERT`, `UPDATE`, `DROP`, ...) are rejected — the console is
     read-only over Tier-1. Creation and push timestamps are queryable as `created_at` and `pushed_at`. The guard validates **every** `;`-separated statement, not
     just the leading one: `db.exec` runs the whole script, so a prefix-only check let
     `SELECT 1; DROP TABLE repos` through. A `WITH` statement must end in a top-level
     `SELECT`; SQLite also accepts `WITH … DELETE/UPDATE/INSERT`, which are rejected.
   * **History & Rising:** per-rebuild star snapshots (`history/<date>-stars.json`, byte-identical same-day re-runs) diffed into `changelog.json` — added/removed rows and |delta| movers feed the *Rising* tab, the Explorer shelf, and the inspector's momentum sparkline. One snapshot only = honest seeded-baseline note, never invented deltas.
   * **Inspire (blueprints):** eight curated blueprints in `web/src/blueprints.json` (seeds verified against the packed catalog) completed by the deterministic `blueprint-engine.mjs`; stack generation is reproducible from the URL `?seed=` parameter (mulberry32 — no `Math.random`). Pool synergy is the **mean over pair scores** from `synergy-core.mjs`, so 2-slot and 6-slot stacks are comparable, with a protocol matrix derived from `COMPATIBILITY_RULES` (Postgres-compatible <-> pg drivers, OpenAI-compatible <-> OpenAI clients, ...).

3. **Automation (`.github/workflows/`):**
   * `backfill_123k.yml` (monthly) sweeps GitHub Search for public repositories at or above 500 stars,
     reconciles known repositories missing from search, rebuilds the artifacts, and opens a
     pull request from the result. A manual run on a non-`main` branch commits verified results
     to that branch instead, without deploying. If packaging or validation fails after
     harvesting, dispatch again with the failed run's `checkpoint_run_id` to reuse its
     completed harvest on the same branch and UTC date.
   * `deploy.yml` (weekly + on push) deploys *exactly* the catalog committed to `main` after `verify_catalog.py` passes. It no longer harvests during the build:
     regenerating shards from a partial index during deploy is how the deployed Tier-2
     data could drift away from the repository.
   * Both workflows run the same gate lane before deploying/harvesting: deterministic
     unit tests, `verify_catalog.py`, the repo-wide **zero-LLM guardrail**
     (`pipeline/check_zero_llm.py` — the build fails if any scanned source wires up an
     LLM provider SDK, import, or call form; every feature ships deterministic and
     rule-based with zero model calls), an **undeclared-identifier guard**
     (`npm run lint` → ESLint `no-undef` over `web/src`), then the artefact smoke test
     (`web/smoke-test.mjs`).
   * The lint step is the gate that matters most for the UI: `vite build` only
     *parses*, and the smoke test exercises the decode by re-implementing it, so an
     undeclared identifier in a component is invisible to both until a browser
     throws. `no-undef` flagged exactly the nine sites of the two runtime-breaking
     bugs this repo shipped (an unbound `data` in the packed-index unpack and an
     undeclared `minSignal` in the Min Signal slider) and nothing else.

4. **Signal score (pack-time, auditable):** one 0–100 integer per repository written
   to `catalog-packed.json` as the parallel `signal` array and used by the Explorer's
   *Signal* sort and *Min Signal* slider. Pure arithmetic -- no LLM, no network:

   ```
   signal = round(45 · stars_pct
                + 25 · push_recency
                + 20 · fork_ratio_pct
                + 10 · has_release)
   ```

   | Term | Definition |
   |---|---|
   | `stars_pct` | Percentile rank of the row's star count among all catalog rows. |
   | `push_recency` | `exp(-age_days / 548)` over the last push (≈2-year decay). No push data = **0.5** (unknown, never assumed dead). |
   | `fork_ratio_pct` | Percentile rank of the `(forks+1)/(stars+1)` ratio. |
   | `has_release` | 1 when the curated quickstart carries a real install command (`pip install`, `npm install`, `cargo install`, `docker pull`, ...), else 0 (default `git clone` stub). |

   Weights sum to 100; every term is monotone in its input. The formula is pinned by
   `tests/test_signal.py` (bounds, monotonicity, per-term contributions).

---

## 🎨 Design System — Obsidian Dark

The UI is monochrome by design: depth comes from a four-step surface ladder and
1px white hairlines, never from colored fills, and every number is set in
monospace with tabular figures.

| Surface | Value | Used for |
| --- | --- | --- |
| `--obs-base` | `#07080a` | Page canvas, 3D canvas backdrop |
| `--obs-inset` | `#050608` | Inputs, code blocks, stat wells |
| `--obs-surface` | `#0c0e12` | Cards, panels, modal body |
| `--obs-raised` | `#101216` | Sticky bars, modal chrome, hover |
| `--obs-line` | `rgba(255,255,255,0.08)` | Hairline border (Tailwind `border` default) |
| `--obs-ink` | `#eceef2` | Primary text, inverted buttons |

There is no purple/indigo accent anywhere in the app, including the 3D galaxy —
domain hues are desaturated so clusters separate without glowing. Semantic
colors are reserved for state and muted to match (`signal.ok`, `signal.star`,
`signal.warn`, `signal.risk`, `signal.info`). Tokens live in
`web/src/index.css`; the Tailwind mirror (`bg-obs-*`, `text-obs-*`) is in
`web/tailwind.config.js`, and the full rationale is in
[`docs/AI_TOOLS_METHODOLOGY_BLUEPRINT.md`](docs/AI_TOOLS_METHODOLOGY_BLUEPRINT.md#visual-language-obsidian-dark-palette).

---

## 🚀 Quick Start

### 1. Run the Web Application Locally
```bash
cd web
npm install
npm run dev
```
Open `http://localhost:5173` to explore the catalog.

### 2. Run the Classification Pipeline (offline demo)
```bash
python3 pipeline/generate_seed.py
```
Enriches 16 curated seed records through the real taxonomy engine and writes them
to `pipeline/seed_demo.json` (gitignored). This is a self-contained demo — it
**never writes into `web/public/`**, so running it cannot clobber the live
catalog artifacts (`catalog-index.json`, the shards) the way an
older version of this script did.

### 3. Fetch Repositories via GitHub GraphQL API
```bash
export GITHUB_TOKEN="your_pat_token"
python3 pipeline/harvest_enumerate.py --min-stars 500 \
  --output harvest/raw_repos.jsonl --manifest harvest/windows_done.jsonl
```
(The single-query `ingest.py` this step used to run is archived in `legacy/`;
it was capped by GitHub's 1,000-result search limit — step 4 explains the
window-partitioned sweep that replaced it.)

### 4. Full backfill (sweep GitHub Search at a star threshold)

GitHub truncates *any* search query at 1,000 results, so a harvester that sweeps a
handful of star windows can never return more than ~1,000 records per window no
matter how deep it paginates. Closing a 70k-record gap requires partitioning the
star range instead of sampling it:

```bash
export GITHUB_TOKEN="your_pat_token"

# 1. Partition the star continuum into windows of <=1000 repos and harvest each
#    one concurrently, checkpointing so an interrupted run resumes where it left off.
python3 pipeline/harvest_enumerate.py --min-stars 500 \
  --output harvest/raw_repos.jsonl --manifest harvest/windows_done.jsonl \
  --plan-file harvest/plan.json --backend rest

# 2. Check missing names directly, then pack refreshed metadata and taxonomy.
python3 pipeline/reconcile_stale_rows.py --harvest harvest/raw_repos.jsonl --out harvest/reconcile.json
python3 pipeline/rebuild_catalog.py --harvest harvest/raw_repos.jsonl \
  --reconcile harvest/reconcile.json --min-topics-pct 50 \
  --reclassify-report harvest/reclassify_report.json

# 3. Gate the artefacts on internal consistency before committing.
python3 pipeline/verify_catalog.py
node web/smoke-test.mjs web/public # after npm ci in web/
python3 pipeline/catalog_summary.py --harvest-stats harvest/stats.json
```

`reconcile_stale_rows.py` runs automatically in the monthly backfill CI
(`backfill_123k.yml`, step "Reconcile stale rows") immediately **before**
`rebuild_catalog.py` (R1.6): it resolves catalog rows the sweep did not match,
drops deleted / taken-down / sub-threshold repos, and collapses renames so one
project is never listed twice under its old and new `owner/name`. It fails closed if the API cannot resolve an unmatched row. Always use a new checkpoint
directory for a new refresh; reuse the manifest only to resume an interrupted sweep.
Search results can change while pages are being fetched, so coverage is not a point-in-time census. The harvester starts at six concurrent windows and 1.5 requests/second (GraphQL), then automatically slows after GitHub secondary-limit responses; it checkpoints completed windows and can cache today's plan with `--plan-file` so an interrupted sweep can resume without re-planning. Use `--backend rest` to switch to GitHub REST Search when GraphQL is rate-limited (default 0.45 requests/second; the workflow defaults to REST). Both APIs share the same plan, checkpoint and record shape, so a sweep can be resumed across backends.

### 5. Run the test suite
```bash
python3 -m pytest tests/ -q                # what both CI workflows run
# or, with zero dependencies:
python3 -m unittest discover -s tests -v
```
Deterministic and network-free: window-planner split arithmetic, harvest
completeness guarantees (partial-window detection, probe-failure abort,
`forks:>=N` clauses). `deploy.yml` runs this before verifying, and
`backfill_123k.yml` runs it before harvesting.

### 6. Test the production website in Chromium

```bash
cd web
npm ci
npx playwright install chromium  # add --with-deps on Linux if system libraries are missing
npm run build
npm run preview -- --port 4173 --strictPort
# In another terminal, from web/:
npm run test:browser
```

The browser suite exercises the refreshed catalog, split detail shards, SQL and CSV export,
Rising, Ecosystems, the Galaxy canvas, seeded stacks, mobile navigation, and catalog recovery.
The deploy workflow runs it against the production build before publishing. Set
`GITSCOUR_TEST_URL` to test a different preview URL or `CHROMIUM_PATH` to use an existing Chromium.

| Script | Role |
| --- | --- |
| `harvest_enumerate.py` | Window-partitioned GraphQL sweep; the only harvester that can exceed 1,000 records per query |
| `rebuild_catalog.py` | Single consolidation point for all three artefacts (`catalog-packed.json`, `catalog-index.json`, `data/details/*.json`) |
| `verify_catalog.py` | Cross-artefact integrity gate (ids, encodings, star floor, shard coverage) |
| `reconcile_stale_rows.py` | Live re-validation of rows missing from the current universe |
| `legacy/harvest_scale.py`, `legacy/backfill_worker.py`, `legacy/scale_50k.py` | Earlier samplers, capped at ~1k records per window; archived in `legacy/` (see `legacy/README.md`) |
| `legacy/pack_index.py`, `legacy/shard_manager.py` | Superseded artefact writers, archived in `legacy/` -- they each rebuilt only *part* of the set, which is how the index and shards drifted apart |

> `scale_50k.py` re-derives ids with `abs(hash(url))`. Python salts string hashing per process, so re-running it rewrites every id in the catalog and breaks Tier-2 lookups; `rebuild_catalog.py` assigns stable ids inside JavaScript's exact-integer range instead.
