# Engineering: scale, failure handling, security

How MetalScout behaves as data grows, what happens when each part fails, and what protects it. Read this before changing the engine, the dashboard API or the deploy.

## 1. Architecture and where state lives

```
 GitHub Actions (engine, daily + on demand)      Neon Postgres (single source of truth)        Vercel (dashboard, stateless)
 discover ─ profile ─ signals ─ agents ─ export   companies, observations (append-only),        api/index.py → server.make_handler
      │ every stage queries the DB for work       buyer_signals, runs, agent_runs, kv,          reads lead_cache (paged, filtered)
      └─ end of run: rebuild lead_cache ────────► lead_cache (materialised dashboard view)  ◄── writes only stage/notes + run dispatch
```

- **Stateless compute, one database.** Engine runners and Vercel functions keep nothing between runs. Losing either loses no data; re-running is always safe.
- **Stages chain through queries, not hand-offs.** A crashed or timed-out run leaves rows in a "needs work" state (`status='new'`, `agent_checked=0`), and the next run picks them up. Nothing gets stuck "half done".
- **Append-only facts.** Observations are inserted per profile run and old runs are pruned (`pipeline.keep_profile_runs`). Scores are derived from them, never edited by hand.

## 2. Capacity and scaling

| Dimension | Today | Comfortable limit (current design) | What breaks first | Next step |
|---|---|---|---|---|
| Companies | ~160 | ~50,000 | Rebuilding `lead_cache` (Python, end of run) takes ~1 s per 1–2k companies | Rebuild only companies changed in this run (incremental cache) |
| Dashboard requests | handful/day | thousands/day | Neon free compute hours | Neon paid tier or read replica |
| Leads per dashboard page | 100 (max 500) | any total | — (DB does filter, sort, page via `ix_lead_cache_rank`) | — |
| New companies/day | ~50 (40 searches) | ~300 on one runner | Search provider limits; the 60-min crawl budget | Serper key; **shard the crawl** (see below) |
| Model calls/day | ~50 (Gemini free daily quota) | provider quota | Daily quota (429) | Add Groq/Cerebras keys; router fails over automatically |
| CI minutes | ~20–35 min/run after the circuit breaker (was 110) | 2,000 min/month free (private repo) | Long waits on quota | Budgets in §3 keep each run bounded |
| DB size | few MB | Neon free 0.5–1 GB ≈ 200k companies with digests | `companies.digest` (12 KB each) | Move digests to object storage or shorten them |

**Why a lead cache and not live scoring.** `fit.score()` stays the single place scores are computed. The engine writes the result of `leads.build()` into `lead_cache` once per run, together with a fingerprint of every setting that affects scoring (weights, metals sold, AI confidence threshold, do-not-contact list). The dashboard uses the cache only when the fingerprint matches the current config. If you change weights, it falls back to live scoring until the next run rebuilds it. That keeps "scores follow config immediately" true while `/api/leads` and `/api/status` become single indexed queries instead of scoring every company per request.

**Horizontal scale for the crawl (when needed).** Each company is independent. To go past one runner, use a GitHub Actions `matrix` of N jobs, each profiling `WHERE id % N = k`. The DB `running_run` guard would become per shard. Not built yet: today's volume fits one runner.

## 3. Failure handling

| Failure | Detection | Behaviour | Recovery |
|---|---|---|---|
| Search engine throttles | exceptions in `sources.search` | 3 retries with backoff; stop discovery after 5 failed queries | Next run continues from the query cursor |
| Site down, slow, or bot wall | crawl exception / timeout / challenge page | Site marked `failed`/`challenged`, kept in the warnings list (capped) | Re-tried after `reprofile_after_days` |
| Crawl stage too long | `crawl.stage_max_minutes` (60) | Remaining sites deferred, still `new` | Next run |
| Model provider 5xx | HTTP 5xx | 30 s cooldown, then retry; other providers tried first | Automatic |
| Model per-minute limit | 429 | 60 s cooldown; after `agents.trip_after_429s` (3) in a row the provider's **circuit opens** for the run | Next run |
| Model **daily quota** gone | 429 body says per-day | Circuit opens on the first 429; when all providers are open the agents stage **stops at once** | Next run (quota resets daily) |
| Retired or unsupported model | 400/404/422 | Model blacklisted for the run, next model tried | Automatic |
| Agents stage too long | `agents.max_minutes` (20) | Stage stops cleanly | Remaining companies keep their place |
| A company keeps failing | `agent_attempts` ≥ `agents.max_attempts` | Skipped so it doesn't starve others | `redo-agents` stage resets |
| Engine crash / CI timeout / cancel | job `failure()` / `cancelled()` | `mark-failed` closes the run row; stale `running` rows expire via heartbeat | Next run starts normally |
| Two runs at once | lock file + DB `running_run` + Actions `concurrency` | Second run refuses to start (409 from dashboard) | — |
| Database unreachable | connect error (10 s timeout) | Engine stage fails → run `partial`/`failed`; dashboard returns 500 with no internals | Fix the DB; nothing to repair |
| Lead cache rebuild fails | exception at end of run | Warning on the run; dashboard falls back to live scoring if the fingerprint is stale | Next run |
| Dashboard request fails | non-2xx in the browser | Red banner with the reason; "Session expired" on 401 | Reload / retry |

Run status is honest: `ok` means no stage failed, `partial` means some stages failed, `failed` means all failed. Per-site problems are warnings, not failures.

## 4. Security model

**Assets:** lead data (business contacts), DB credentials, model API keys, GitHub dispatch token, dashboard password.
**Untrusted inputs:** every crawled page, search result, tender page and model output; dashboard requests.

| Threat | Control |
|---|---|
| Stored XSS from scraped text | All page/model text escaped in the UI (`esc`, `safeUrl`); **CSP** `script-src 'self'`, no inline scripts; `X-Content-Type-Options: nosniff` |
| Clickjacking | `frame-ancestors 'none'`, `X-Frame-Options: DENY` |
| CSRF / DNS rebinding on the local dashboard | JSON-only POSTs, Origin check, Host allow-list (`web.allowed_hosts`) |
| Public exposure | Vercel deployment refuses to serve without `DASHBOARD_PASSWORD`; HTTP Basic over HTTPS; HSTS on Vercel; 10 failed logins / 10 min per IP → 429 |
| SSRF via crawled links or redirects | Public-host check on every request (Playwright route handler), robots.txt hops checked, private landings discarded |
| Prompt injection from pages | Prompts mark page text as untrusted; model output never becomes a URL to crawl or a contact; every fact must quote the page (`ground.supports`) |
| Workflow injection | Dispatch inputs reach bash only via `env:` and must match `^[a-z,-]+$`; stage names validated in the dashboard and CLI |
| Supply chain | Actions pinned to SHAs; hashed lock files installed with `--require-hashes`; Dependabot weekly |
| Error/secret leaks | 500s return `internal error`; secrets only in GitHub/Vercel secret stores; `DATABASE_URL` tolerated with stray quotes/newlines but never logged |
| Least privilege | Dispatch token: fine-grained, one repo, Actions only, 90 days. Vercel's GitHub app: selected repos only |
| Legal / ToS | robots.txt as `MetalScoutBot`, restricted hosts never opened, no CAPTCHA/login bypass (docs/COMPLIANCE.md) |

**Known gaps (accepted for now):** the login rate limit is per Vercel function instance (in memory), not global. Basic auth has no logout or per-user accounts. Lead data in Neon is not encrypted at the column level (Neon encrypts at rest).

## 5. Operating budgets (defaults in config)

| Setting | Default | Protects |
|---|---|---|
| `search.queries_per_run` | 40 | search provider limits |
| `pipeline.profile_per_run` | 60 | run length |
| `crawl.stage_max_minutes` | 60 | CI minutes |
| `crawl.site_timeout_s` | 150 | one slow site holding a worker |
| `agents.max_calls_per_run` | 150 | model quota |
| `agents.max_minutes` | 20 | CI minutes |
| `agents.trip_after_429s` | 3 | waiting on a throttled provider |
| `agents.max_attempts` | 3 | one bad company starving others |
| workflow `timeout-minutes` | 150 | runaway jobs |

## 6. Checklist for changes
- New SQL: `?` placeholders only, valid on SQLite **and** Postgres; avoid literal `%`; read Postgres rows by index or key, never by iterating the row (it yields column names).
- New stage or loop: give it a budget and leave unfinished work in a state the next run picks up.
- New external call: timeout, bounded retries, and a circuit breaker or skip path.
- New UI output: escape it; no inline scripts (CSP will block them).
- New setting that affects scoring: add it to `leads.fingerprint()`.
- Run `ruff check .`, `mypy`, `pytest -q` (Postgres tests need `pgserver` or `TEST_DATABASE_URL`).
