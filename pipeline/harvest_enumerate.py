"""Full-universe enumeration of GitHub repositories at or above a star threshold.

Why this script exists
----------------------
``legacy/backfill_worker.py`` and ``legacy/harvest_scale.py`` both drive the GraphQL *search*
endpoint, which GitHub truncates at 1,000 results per query regardless of how
deep you paginate.  Those scripts sweep a fixed list of ~12 coarse star windows,
so a single run can capture at most ``12 x 1000 = 12,000`` records (and
``legacy/harvest_scale.py`` only paginates 2 pages of 40, i.e. ~960 records).  They are
therefore structurally unable to close a ~72k-record gap, no matter how many
times they are re-run.

This driver removes that ceiling by *partitioning* the star continuum instead of
sampling it:

1. Planning phase - recursively bisect the star range, probing
   ``search.repositoryCount`` until every window holds at most 1,000 repos
   (the searchable cap).  A window whose star range is atomic but still holds
   more than 1,000 repos is split further on its fork-count range.
2. Harvest phase - paginate each window (100 results per page, <= 10 pages),
   running windows concurrently with a shared throttle. GraphQL uses cursors;
   REST Search has a separate quota and supports resuming the same checkpoints.
   GitHub also enforces token- and workload-dependent secondary rate limits.
3. Everything is appended to a resumable JSONL checkpoint, so an interrupted
   run continues where it left off instead of re-fetching: the manifest keys
   completed windows by **search clause only** (volatile probe counts are not
   part of the identity) and the record-dedupe set is reloaded from the output
   file at startup, so a resume never re-harvests or re-appends (W5 O.1).

Output: one raw record per line (JSON) in ``--output``, shaped exactly like the
``raw`` dict inside ``legacy/backfill_worker.py`` so ``taxonomy_engine`` can consume it
unchanged.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

API = "https://api.github.com/graphql"
REST_SEARCH = "https://api.github.com/search/repositories"
MAX_RESULTS_PER_QUERY = 1000   # hard GitHub search cap (10 pages x 100 nodes)
PAGE_SIZE = 100

SEARCH_QUERY = """
query($q: String!, $cursor: String) {
  rateLimit { remaining resetAt }
  search(query: $q, type: REPOSITORY, first: %d, after: $cursor) {
    repositoryCount
    pageInfo { hasNextPage endCursor }
    nodes {
      ... on Repository {
        databaseId
        name
        owner { login }
        description
        stargazerCount
        forkCount
        primaryLanguage { name }
        licenseInfo { spdxId name }
        repositoryTopics(first: 8) { nodes { topic { name } } }
        pushedAt
        createdAt
        isArchived
      }
    }
  }
}
""" % PAGE_SIZE

COUNT_QUERY = """
query($q: String!) {
  search(query: $q, type: REPOSITORY, first: 1) { repositoryCount }
}
"""


class Backoff(Exception):
    pass


class Limiter:
    """Coarse global throttle so concurrent workers do not trip abuse detection."""

    def __init__(self, rps: float):
        self.interval = 1.0 / rps if rps > 0 else 0.0
        self.lock = threading.Lock()
        self.next_at = 0.0

    def pause(self, seconds: float):
        with self.lock:
            self.next_at = max(self.next_at, time.monotonic() + seconds)
            # Secondary limits are rolling: waiting once is not enough when the
            # configured pace is too high. Gradually reduce sustained throughput,
            # capped at 0.5 requests/sec so a long sweep still completes.
            if self.interval:
                self.interval = min(2.0, self.interval * 1.25)

    def wait(self):
        while True:
            with self.lock:
                now = time.monotonic()
                delay = self.next_at - now
                if delay <= 0:
                    self.next_at = now + self.interval
                    return
            time.sleep(delay)


class GitHub:
    def __init__(self, token: str, limiter: Limiter, attempts: int = 6):
        self.token = token
        self.limiter = limiter
        self.attempts = attempts

    def run(self, query: str, variables: dict) -> dict:
        body = json.dumps({"query": query, "variables": variables}).encode("utf-8")
        last_error = None
        for attempt in range(self.attempts):
            self.limiter.wait()
            req = urllib.request.Request(
                API,
                data=body,
                headers={
                    "Authorization": f"Bearer {self.token}",
                    "Content-Type": "application/json",
                    "User-Agent": "GitScour-Backfill/2.0",
                },
            )
            try:
                with urllib.request.urlopen(req, timeout=60) as resp:
                    payload = json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                retry_after = exc.headers.get("Retry-After") if exc.headers else None
                detail = ""
                try:
                    detail = exc.read().decode("utf-8")[:200]
                except Exception:
                    pass
                if exc.code == 429 or retry_after or "rate limit" in detail.lower():
                    reset = exc.headers.get("X-RateLimit-Reset") if exc.headers else None
                    if exc.headers and exc.headers.get("X-RateLimit-Remaining") == "0" and reset:
                        delay = max(60, float(reset) - time.time() + 1)
                    else:
                        delay = float(retry_after) if retry_after else 60
                    self.limiter.pause(delay)
                    raise Backoff(f"HTTP {exc.code} rate limited; paused for {delay:.0f}s")
                last_error = f"HTTP {exc.code} {detail}"
                # 422 (malformed query) will never succeed; bail out early.
                if exc.code in (401, 403, 422):
                    raise RuntimeError(last_error)
                time.sleep(min(30.0, 1.5 ** attempt))
                continue
            except Exception as exc:  # network hiccup / timeout
                last_error = f"{type(exc).__name__}: {exc}"
                time.sleep(min(30.0, 1.5 ** attempt))
                continue

            if payload.get("errors"):
                msgs = "; ".join(e.get("message", "?") for e in payload["errors"])
                if "rate limit" in msgs.lower() or "secondary" in msgs.lower():
                    self.limiter.pause(60)
                    raise Backoff(f"graphql rate limit: {msgs[:120]}")
                last_error = f"graphql errors: {msgs[:200]}"
                time.sleep(min(30.0, 1.5 ** attempt))
                continue

            data = payload.get("data") or {}
            return data

        raise RuntimeError(last_error or "unknown graphql failure")


class GitHubREST:
    """REST Search alternative; it has a separate quota from GraphQL search."""

    def __init__(self, token: str, limiter: Limiter, attempts: int = 8):
        self.token = token
        self.limiter = limiter
        self.attempts = attempts

    def run(self, query: str, variables: dict) -> dict:
        if query != COUNT_QUERY:
            raise ValueError("REST pages are harvested with GitHubREST.request")
        data = self.request(variables["q"], page=1, per_page=1)
        return {"search": {"repositoryCount": int(data.get("total_count") or 0)}}

    def request(self, clause: str, page: int = 1, per_page: int = PAGE_SIZE) -> dict:
        query = clause.removesuffix(" sort:stars-desc")
        params = urllib.parse.urlencode({"q": query, "sort": "stars", "order": "desc",
                                          "per_page": per_page, "page": page})
        url = f"{REST_SEARCH}?{params}"
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {self.token}",
            "User-Agent": "GitScour-Backfill/2.0", "Accept": "application/vnd.github+json"})
        for attempt in range(self.attempts):
            self.limiter.wait()
            try:
                with urllib.request.urlopen(req, timeout=60) as response:
                    return json.loads(response.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                body = exc.read().decode("utf-8", errors="replace")
                retry_after = exc.headers.get("Retry-After") if exc.headers else None
                remaining = exc.headers.get("X-RateLimit-Remaining") if exc.headers else None
                reset = exc.headers.get("X-RateLimit-Reset") if exc.headers else None
                if (exc.code == 429 or (exc.code == 403 and
                        (retry_after or remaining == "0" or
                         any(word in body.lower() for word in ("rate limit", "secondary", "abuse"))))):
                    try:
                        delay = float(retry_after) if retry_after else max(60, float(reset) - time.time() + 2) if reset else 60
                    except (TypeError, ValueError):
                        delay = 60
                    self.limiter.pause(delay)
                    if attempt == 0:
                        print(f"  ! REST rate limit for {query}: waiting {delay:.0f}s", file=sys.stderr, flush=True)
                    continue
                if exc.code >= 500:
                    time.sleep(min(30, 2 ** attempt))
                    continue
                raise RuntimeError(f"REST HTTP {exc.code} for {query}: {body[:200]}") from exc
            except (urllib.error.URLError, TimeoutError):
                time.sleep(min(30, 2 ** attempt))
        raise RuntimeError(f"REST search failed after {self.attempts} attempts: {query}, page {page}")


def window_clause(star_lo: int, star_hi: int, fork_lo: int | None, fork_hi: int | None) -> str:
    stars = f"stars:{star_lo}" if star_lo == star_hi else f"stars:{star_lo}..{star_hi}"
    if fork_lo is None:
        forks = ""
    elif fork_hi is None:
        # Open-ended upper bound. This used to emit an EXACT `forks:{N}`, which
        # silently skipped every repo with more than N forks at that star value
        # (review finding #2d). `forks:>=N` is a documented GitHub qualifier.
        forks = f" forks:>={fork_lo}"
    elif fork_lo == fork_hi:
        forks = f" forks:{fork_lo}"
    else:
        forks = f" forks:{fork_lo}..{fork_hi}"
    return f"is:public {stars}{forks} sort:stars-desc"


CLAUSE_KEYS = ("star_lo", "star_hi", "fork_lo", "fork_hi")


def clause_key(window: dict) -> str:
    """Stable identity of a harvest window: its search-clause coordinates.

    The planner's probe ``count`` and its ``truncated`` verdict are volatile
    across runs, so keying the manifest on the whole window dict silently
    defeated cross-run resume whenever a count drifted (W5 O.1).  Legacy
    full-dict manifest lines re-key through this same function on load.
    """
    return json.dumps({k: window.get(k) for k in CLAUSE_KEYS}, sort_keys=True)


def probe_count(gh: GitHub | GitHubREST, clause: str, retries: int = 8) -> int | None:
    """repositoryCount for a clause, or None if the probe failed.

    A failure must NOT read as 0: count 0 makes the planner skip that star
    range entirely, turning a transient API error into a silent hole in the
    harvested universe (review finding #2b). None means "retry / abort".
    """
    for attempt in range(retries):
        try:
            data = gh.run(COUNT_QUERY, {"q": clause})
            return int((data.get("search") or {}).get("repositoryCount") or 0)
        except Backoff:
            time.sleep(min(90.0, 5.0 * (attempt + 1)) + random.uniform(0, 2))
        except RuntimeError:
            return None
    return None


def load_plan(path: str, star_lo: int, star_hi: int) -> list[dict] | None:
    """Reuse a same-day window plan; counts are advisory, clauses are the checkpoint identity."""
    if not path or not os.path.exists(path):
        return None
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        if (data.get("date") == time.strftime("%Y-%m-%d", time.gmtime())
                and data.get("min_stars") == star_lo and data.get("max_stars") == star_hi
                and isinstance(data.get("windows"), list) and data["windows"]):
            return data["windows"]
    except (OSError, ValueError, AttributeError):
        pass
    return None


def save_plan(path: str, star_lo: int, star_hi: int, windows: list[dict]) -> None:
    if not path:
        return
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({"date": time.strftime("%Y-%m-%d", time.gmtime()), "min_stars": star_lo,
                   "max_stars": star_hi, "windows": windows}, fh)


def plan_windows(gh: GitHub | GitHubREST, star_lo: int, star_hi: int, concurrency: int, log) -> list[dict]:
    """Bisect the star range until every window fits inside the search cap."""
    frontier = [{"star_lo": star_lo, "star_hi": star_hi, "fork_lo": None, "fork_hi": None}]
    leaves: list[dict] = []
    probed = 0
    probe_failures: dict[str, int] = {}  # clause -> consecutive failed attempts
    while frontier:
        with ThreadPoolExecutor(max_workers=concurrency) as pool:
            results = list(pool.map(lambda w: probe_count(gh, window_clause(**{k: w[k] for k in ("star_lo", "star_hi", "fork_lo", "fork_hi")})), frontier))
        probed += len(results)
        nxt: list[dict] = []
        for w, count in zip(frontier, results):
            clause = window_clause(w["star_lo"], w["star_hi"], w["fork_lo"], w["fork_hi"])
            if count is None:
                # Probe failed: re-queue for another attempt, abort hard after 3
                # so a star range can never be dropped from the plan (finding #2b).
                attempts = probe_failures.get(clause, 0) + 1
                probe_failures[clause] = attempts
                if attempts >= 3:
                    raise RuntimeError(
                        f"planning probe failed {attempts}x for '{clause}' — "
                        "aborting rather than silently skipping that star range"
                    )
                log(f"  ! probe failed for '{clause}' (attempt {attempts}/3); will retry")
                nxt.append(w)
                continue
            probe_failures.pop(clause, None)
            if count == 0:
                continue
            if count <= MAX_RESULTS_PER_QUERY:
                w["count"] = count
                leaves.append(w)
                continue
            lo, hi = w["star_lo"], w["star_hi"]
            if lo < hi:  # split on the star axis
                mid = (lo + hi) // 2
                if mid < lo or mid >= hi:
                    mid = hi - 1
                nxt.append({**w, "star_hi": mid})
                nxt.append({**w, "star_lo": mid + 1})
            elif w["fork_lo"] is None:  # atomic star value: split on fork range
                fhi = max(1000, (count // 900) * 2)
                nxt.append({**w, "fork_lo": 0, "fork_hi": fhi})
                nxt.append({**w, "fork_lo": fhi + 1, "fork_hi": None})
            else:  # both axes exhausted for this window
                w["count"] = count
                w["truncated"] = True
                leaves.append(w)
                log(f"  ! window {w} holds {count} repos but cannot split further")
        log(f"  planning: {len(leaves)} windows locked, {len(nxt)} splitting, {probed} probes")
        frontier = nxt
    leaves.sort(key=lambda w: -w["star_hi"])
    return leaves


class Checkpoint:
    """Append-only JSONL sink + set of completed windows, safe across threads.

    ``done`` holds *clause keys* only (legacy full-dict manifest lines are
    re-keyed on load), and ``seen`` is populated by streaming the output file
    once at startup — so an interrupted run resumes without re-harvesting
    finished windows and without re-appending records already on disk (W5 O.1).
    """

    def __init__(self, path: str, manifest_path: str):
        self.path = path
        self.manifest_path = manifest_path
        self.lock = threading.Lock()
        self.done = set()
        if os.path.exists(manifest_path):
            with open(manifest_path, "r", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        window = json.loads(line)
                    except ValueError:
                        # A line without a parseable clause can only cause a
                        # harmless re-harvest, never a lost window.
                        continue
                    self.done.add(clause_key(window))
        self.seen = set()
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        self.seen.add(self.key(json.loads(line)))
                    except (ValueError, KeyError, TypeError):
                        # Malformed output lines are skipped by the dedupe
                        # scan; downstream merge still validates records.
                        continue
        self.fh = open(path, "a", encoding="utf-8")
        self.mh = open(manifest_path, "a", encoding="utf-8")

    def key(self, rec: dict) -> str:
        return f"{rec['owner']}/{rec['name']}".lower()

    def harvest_count(self) -> int:
        return len(self.done)

    def write_records(self, records: list[dict]):
        with self.lock:
            for rec in records:
                k = self.key(rec)
                if k in self.seen:
                    continue
                self.seen.add(k)
                self.fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
            self.fh.flush()
            os.fsync(self.fh.fileno())

    def complete(self, window: dict):
        ck = clause_key(window)
        with self.lock:
            self.mh.write(ck + "\n")
            self.mh.flush()
            self.done.add(ck)


def harvest_window(gh: GitHub, window: dict) -> tuple[dict, list[dict], int]:
    clause = window_clause(window["star_lo"], window["star_hi"], window.get("fork_lo"), window.get("fork_hi"))
    records: list[dict] = []
    cursor = None
    pages = 0
    retries = 0
    while True:
        try:
            data = gh.run(SEARCH_QUERY, {"q": clause, "cursor": cursor})
        except Backoff as exc:
            retries += 1
            if retries > 12:
                raise
            if retries == 1:
                print(f"  ! retrying {clause}: {exc}", file=sys.stderr, flush=True)
            time.sleep(min(90.0, 5.0 * retries) + random.uniform(0, 2))
            continue
        except RuntimeError:
            # Mid-pagination failure. This window must NOT be returned as if it
            # were complete: the caller used to checkpoint partial windows as
            # done, permanently losing the remaining pages (finding #2a).
            raise
        pages += 1
        search = data.get("search") or {}
        for node in search.get("nodes") or []:
            if not node or not node.get("databaseId"):
                continue
            lic = node.get("licenseInfo") or {}
            records.append({
                "id": node["databaseId"],
                "name": node["name"],
                "owner": (node.get("owner") or {}).get("login", ""),
                "description": node.get("description") or "",
                "stars": node.get("stargazerCount", 0),
                "forks": node.get("forkCount", 0),
                "language": (node.get("primaryLanguage") or {}).get("name") or "Other",
                "license": lic.get("spdxId") or lic.get("name") or "Unknown",
                "topics": [t["topic"]["name"] for t in node.get("repositoryTopics", {}).get("nodes", []) if t.get("topic")],
                "pushed_at": node.get("pushedAt"),
                "created_at": node.get("createdAt"),
                "is_archived": node.get("isArchived"),
            })
        info = search.get("pageInfo") or {}
        if not info.get("hasNextPage"):
            break
        if pages >= (MAX_RESULTS_PER_QUERY // PAGE_SIZE):
            # The window grew past the search cap between planning and harvest
            # (repos gained stars). Falling through would silently drop the
            # remaining pages, so fail loudly instead (finding #2c).
            raise RuntimeError(
                f"window '{clause}' still reports more pages after {pages} pages — "
                "window outgrew the search cap; rerun to re-plan"
            )
        cursor = info.get("endCursor")
    return window, records, retries


def rest_record(item: dict) -> dict:
    """Mirror the GraphQL record shape so checkpoints can be resumed across APIs."""
    license_ = item.get("license") or {}
    if not isinstance(license_, dict):
        license_ = {}
    return {
        "id": item["id"], "name": item.get("name") or "", "owner": (item.get("owner") or {}).get("login", ""),
        "description": item.get("description") or "", "stars": int(item.get("stargazers_count") or 0),
        "forks": int(item.get("forks_count") or 0), "language": item.get("language") or "Other",
        "license": license_.get("spdx_id") or license_.get("name") or "Unknown",
        "topics": (item.get("topics") or [])[:8], "pushed_at": item.get("pushed_at"),
        "created_at": item.get("created_at"), "is_archived": bool(item.get("archived")),
    }


def split_grown_window(window: dict, count: int) -> list[dict]:
    """Subdivide at harvest time as GitHub's live count can exceed the plan."""
    lo, hi = window["star_lo"], window["star_hi"]
    if lo < hi:
        mid = (lo + hi) // 2
        return [{**window, "star_hi": mid}, {**window, "star_lo": mid + 1}]
    fork_lo, fork_hi = window.get("fork_lo"), window.get("fork_hi")
    if fork_lo is None:
        upper = max(1000, (count // 900) * 2)
        return [{**window, "fork_lo": 0, "fork_hi": upper},
                {**window, "fork_lo": upper + 1, "fork_hi": None}]
    if fork_hi is None:
        upper = max(fork_lo + 1000, fork_lo + (count // 900) * 2)
        return [{**window, "fork_hi": upper}, {**window, "fork_lo": upper + 1}]
    if fork_lo < fork_hi:
        mid = (fork_lo + fork_hi) // 2
        return [{**window, "fork_hi": mid}, {**window, "fork_lo": mid + 1}]
    raise RuntimeError(f"atomic REST window grew past {MAX_RESULTS_PER_QUERY}: {window}: {count}")


def harvest_rest_window(gh: GitHubREST, window: dict, log=None) -> tuple[dict, list[dict], int]:
    clause = window_clause(window["star_lo"], window["star_hi"], window.get("fork_lo"), window.get("fork_hi"))
    records = []
    seen = set()
    expected = None
    for page in range(1, MAX_RESULTS_PER_QUERY // PAGE_SIZE + 1):
        data = gh.request(clause, page=page)
        current = int(data.get("total_count") or 0)
        if current > MAX_RESULTS_PER_QUERY:
            children = split_grown_window(window, current)
            if log:
                log(f"  ~ splitting grown REST window {clause} ({current})")
            combined = {}
            for child in children:
                _, child_records, _ = harvest_rest_window(gh, child, log)
                combined.update((rec["id"], rec) for rec in child_records)
            return window, list(combined.values()), 0
        expected = current if expected is None else max(expected, current)
        items = data.get("items") or []
        if not items and len(records) < expected:
            raise RuntimeError(f"partial REST window {clause}: got {len(records)} of {expected}")
        for item in items:
            if not item.get("id") or item["id"] in seen:
                continue
            seen.add(item["id"])
            records.append(rest_record(item))
        if len(records) >= expected or len(items) < PAGE_SIZE:
            break
    if expected is None:
        raise RuntimeError(f"empty REST response for {clause}")
    if len(records) != expected:
        # GitHub's index can move by a handful while pages are fetched; never
        # accept a full missing page, and keep a relative tolerance for 900+ rows.
        if abs(len(records) - expected) > max(5, expected // 100):
            raise RuntimeError(f"partial REST window {clause}: got {len(records)} of {expected}")
        if log:
            log(f"  ~ REST search count drift for {clause}: {len(records)} vs {expected}")
    return window, records, 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Enumerate every GitHub repo above a star threshold")
    parser.add_argument("--min-stars", type=int, default=500)
    parser.add_argument("--max-stars", type=int, default=2_000_000, help="upper bound of the star sweep")
    parser.add_argument("--output", default="/home/user/harvest/raw_repos.jsonl")
    parser.add_argument("--manifest", default="/home/user/harvest/windows_done.jsonl")
    parser.add_argument("--plan-file", help="optional same-day window plan cache for resumable sweeps")
    parser.add_argument("--backend", choices=("graphql", "rest"), default="graphql",
                        help="GraphQL (default) or REST Search, which has a separate rate limit")
    parser.add_argument("--concurrency", type=int, default=6)
    parser.add_argument("--rps", type=float, default=None,
                        help="global request cap per second (default: 1.5 GraphQL, 0.45 REST)")
    parser.add_argument("--dry-plan", action="store_true", help="only print the window plan")
    parser.add_argument("--allow-truncated", action="store_true",
                        help="exit 0 even if some windows were truncated by the 1,000-result cap "
                             "(default: exit non-zero so CI cannot ignore coverage holes)")
    args = parser.parse_args()

    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if not token:
        print("Error: GITHUB_TOKEN or GH_TOKEN is required.", file=sys.stderr)
        return 1

    os.makedirs(os.path.dirname(os.path.abspath(args.output)), exist_ok=True)
    os.makedirs(os.path.dirname(os.path.abspath(args.manifest)), exist_ok=True)
    t0 = time.time()
    start_wall = time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime())
    log = lambda msg: print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)

    if args.rps is None:
        args.rps = 0.45 if args.backend == "rest" else 1.5
    limiter = Limiter(args.rps)
    gh = GitHubREST(token, limiter) if args.backend == "rest" else GitHub(token, limiter)
    ckpt = Checkpoint(args.output, args.manifest)
    stats_path = os.path.join(os.path.dirname(os.path.abspath(args.output)), "stats.json")
    backend = args.backend
    if ckpt.done and os.path.exists(stats_path):
        try:
            with open(stats_path, encoding="utf-8") as fh:
                prior = json.load(fh)
            if (prior.get("min_stars") == args.min_stars and prior.get("backend") and
                    prior["backend"] != backend and prior["backend"].lower() in ("graphql", "rest", "graphql + rest search")):
                backend = "GraphQL + REST Search"
        except (OSError, ValueError):
            pass

    log(f"start={start_wall} backend={args.backend} threshold>={args.min_stars} concurrency={args.concurrency} rps={args.rps}")
    windows = load_plan(args.plan_file, args.min_stars, args.max_stars)
    if windows is not None:
        log(f"reused same-day plan: {len(windows)} windows from {args.plan_file}")
    else:
        log("planning star windows (each <= %d repos)..." % MAX_RESULTS_PER_QUERY)
        try:
            windows = plan_windows(gh, args.min_stars, args.max_stars, args.concurrency, log)
        except RuntimeError as exc:
            # A probe that keeps failing must abort the run (finding #2b) — never
            # fall through with a plan that silently omits a star range.
            log(f"ERROR: planning aborted: {exc}")
            return 1
        save_plan(args.plan_file, args.min_stars, args.max_stars, windows)
    planned_total = sum(w.get("count", 0) for w in windows)
    log(f"plan complete: {len(windows)} windows, universe estimate {planned_total} repos ({time.time()-t0:.0f}s)")

    if args.dry_plan:
        for w in windows:
            print(json.dumps(w))
        return 0

    pending = [w for w in windows if clause_key(w) not in ckpt.done]
    log(f"{len(windows) - len(pending)} windows already checkpointed, {len(pending)} to harvest")

    done_lock = threading.Lock()
    finished = 0
    truncated = sum(bool(w.get("truncated")) for w in windows)
    failed = 0

    def work(window):
        nonlocal finished, failed
        try:
            if args.backend == "rest":
                w, records, retries = harvest_rest_window(gh, window, log)
            else:
                w, records, retries = harvest_window(gh, window)
        except Exception as exc:
            # Never checkpointed: the window stays pending so a rerun retries it,
            # and the run exits non-zero so CI cannot ship a partial universe.
            with done_lock:
                failed += 1
                log(f"  x window {window['star_lo']}..{window['star_hi']} failed (not checkpointed): {exc}")
            return
        ckpt.write_records(records)
        ckpt.complete(window)
        with done_lock:
            finished += 1
            per_min = ckpt.harvest_count() / max(1e-6, (time.time() - t0) / 60.0)
            log(f"  [{finished}/{len(pending)}] stars:{window['star_lo']}..{window['star_hi']} "
                f"+{len(records)} recs | {ckpt.harvest_count()} windows done | {per_min:.0f} windows/min"
                + (f" | {retries} retries" if retries else ""))

    with ThreadPoolExecutor(max_workers=args.concurrency) as pool:
        for future in as_completed([pool.submit(work, w) for w in pending]):
            future.result()

    with open(stats_path, "w", encoding="utf-8") as fh:
        json.dump({
            "started": start_wall,
            "min_stars": args.min_stars,
            "elapsed_s": round(time.time() - t0, 1),
            "windows_planned": len(windows),
            "windows_done": sum(clause_key(w) in ckpt.done for w in windows),
            "windows_failed": failed,
            "windows_truncated": truncated,
            "unique_repositories": len(ckpt.seen),
            "universe_estimate": planned_total,
            "backend": backend,
        }, fh, indent=2)

    log(f"DONE: {len(ckpt.done)} windows in {time.time()-t0:.0f}s -> {args.output}")

    # Completeness is a guarantee, not a hope: a failed or truncated window is a
    # silent hole in the universe, so the run must fail loudly (finding #2a/c).
    if failed:
        log(f"ERROR: {failed} window(s) failed mid-harvest — data is INCOMPLETE; "
            "rerun to retry the pending windows before rebuilding the catalog")
        return 2
    if truncated:
        if args.allow_truncated:
            log(f"WARNING: {truncated} window(s) truncated by the 1,000-result cap (allowed by --allow-truncated)")
        else:
            log(f"ERROR: {truncated} window(s) truncated by the 1,000-result cap — coverage is INCOMPLETE; "
                "re-run to re-plan them, or pass --allow-truncated to accept the holes explicitly")
            return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
