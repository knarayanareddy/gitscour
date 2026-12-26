"""Consistency gate for the generated GitScour catalog artefacts.

The pipeline writes three interdependent files, and nothing in CI previously
checked that they agreed with each other -- which is how `catalog-index.json`
ended up holding 1,276 records while `catalog-packed.json` held 51,192.

Checks performed
----------------
  1. every Tier-1 row decodes against its dictionary maps, ids are unique,
     and no row falls below the star threshold;
  2. the readable fallback index (`catalog-index.json`) covers exactly the
     same ids as the packed index (the `repos.json` twin was removed in  # twin-name-ok
     W5 O.4);
  3. every Tier-2 shard parses, is keyed by repo id, and its ids are a subset
     of the catalog; the union of all shards covers the whole catalog;
  4. per-domain shard membership: every deep record must live in the shard
     file named by its row's domain slug (`misplaced` actually fails now);
  5. every hook fits the 90-character UI bound;
  6. row arity is 12 (pre-W2), 13 (W2+), or 15 (W3+: margin, topics,
     compatibility), and a 13th field `domain_margin`
     is an integer inside 0..9.

Usage: python3 pipeline/verify_catalog.py [--base-dir web/public] [--min-stars 500] [--skip-shards]
"""

from __future__ import annotations

import argparse
import json
import os
import sys

from catalog_shards import MAX_SHARD_BYTES, shard_name, slugify
JS_SAFE_INT_MAX = 2 ** 53  # Number.MAX_SAFE_INTEGER + 1


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-dir", default="web/public")
    ap.add_argument("--min-stars", type=int, default=500)
    ap.add_argument("--skip-shards", action="store_true", help="do not parse Tier-2 shards")
    ap.add_argument("--require-min-repos", type=int, default=1, help="fail if the catalog holds fewer rows than this")
    args = ap.parse_args()

    errors: list[str] = []
    base = args.base_dir
    packed_path = os.path.join(base, "catalog-packed.json")
    if not os.path.exists(packed_path):
        print(f"FATAL: missing {packed_path}")
        return 2

    with open(packed_path, "r", encoding="utf-8") as fh:
        packed = json.load(fh)

    rows = packed.get("rows") or []
    parts = packed.get("shard_parts", {})
    domain_slugs = {slugify(domain) for domain in packed.get("domains", {}).values()}
    if not isinstance(parts, dict) or any(
        slug not in domain_slugs or type(n) is not int or n < 2 or n & (n - 1)
        for slug, n in parts.items()
    ):
        print("FATAL: malformed shard_parts manifest")
        return 2
    maps = {name: {int(k) for k in (packed.get(name) or {}).keys()} for name in
            ("domains", "subsystems", "languages", "artifacts")}
    print(f"Tier-1 packed index: {len(rows):,} rows, "
          f"{len(maps['domains'])} domains / {len(maps['subsystems'])} subsystems / "
          f"{len(maps['languages'])} languages / {len(maps['artifacts'])} artifacts")

    if len(rows) < args.require_min_repos:
        errors.append(f"catalog only has {len(rows)} rows (required >= {args.require_min_repos})")
    if "created" in packed:
        created = packed["created"]
        if not isinstance(created, list) or len(created) != len(rows):
            errors.append("creation dates must be aligned with the packed rows")
        elif any(value is not None and (type(value) is not int or value <= 0) for value in created):
            errors.append("creation dates must be positive Unix seconds or null")

    ids = set()
    dupes = 0
    below = 0
    oob = 0
    bad_arity = 0
    bad_margin = 0
    bad_tail = 0
    long_hooks = 0
    id_shard: dict = {}  # rid -> expected shard slug from its domain
    domain_sizes: dict[str, int] = {}
    for i, row in enumerate(rows):
        # W2 §1.7: 12-field rows (pre-W2), 13-field rows (W2+ margin@12), and
        # 15-field rows (W3+ margin@12, topics@13, compatibility@14) are all
        # valid; anything else means a writer is out of sync with the schema.
        if not isinstance(row, list) or len(row) not in (12, 13, 14, 15):
            bad_arity += 1
            errors.append(f"row {i} has {len(row) if isinstance(row, list) else '?'} fields, "
                          f"expected 12..15")
            break
        rid, name, owner, stars, forks, lang, dom, sub, art, license_, primitives, hook = row[:12]
        if len(row) > 12:
            margin = row[12]
            if isinstance(margin, bool) or not isinstance(margin, int) or not 0 <= margin <= 9:
                bad_margin += 1
        # W3 tail: topics (index 13) and compatibility (index 14) must be string
        # lists when present — these power ranked search and the edges builder.
        for tail_idx in (13, 14):
            if len(row) > tail_idx:
                tail = row[tail_idx]
                if (isinstance(tail, bool) or not isinstance(tail, list)
                        or any(not isinstance(t, str) for t in tail)):
                    bad_tail += 1
        if rid in ids:
            dupes += 1
        ids.add(rid)
        if not name or not owner:
            errors.append(f"row {i} ({rid}) is missing owner/name")
            break
        if int(stars) < args.min_stars:
            below += 1
        if isinstance(hook, str) and len(hook) > 90:
            long_hooks += 1
        for label, val, table in (("lang", lang, "languages"), ("dom", dom, "domains"),
                                  ("sub", sub, "subsystems"), ("art", art, "artifacts")):
            if int(val) not in maps[table]:
                oob += 1
        slug = shard_name(slugify(packed["domains"].get(str(dom))), rid, parts)
        id_shard[rid] = slug
        domain_sizes[slug] = domain_sizes.get(slug, 0) + 1
    if dupes:
        errors.append(f"{dupes} duplicate ids in packed index")
    # JS contract: the modal resolves Tier-2 with `shard[repo.id]`, and `repo.id`
    # comes from JSON.parse. An id above Number.MAX_SAFE_INTEGER is rounded during
    # parsing, so its string form no longer matches the shard key and deep intel
    # silently disappears. Keep every id inside the exactly-representable range.
    unsafe = sum(1 for r in rows if not (isinstance(r[0], int) and 0 < r[0] < JS_SAFE_INT_MAX))
    if unsafe:
        errors.append(f"{unsafe} ids are not exactly representable as JS Numbers (< 2^53); "
                      f"Tier-2 shard lookups will miss for those rows")
    if below:
        errors.append(f"{below} rows below the {args.min_stars} star threshold")
    if oob:
        errors.append(f"{oob} dictionary-encoded references outside their map")
    if bad_margin:
        errors.append(f"{bad_margin} rows carry a domain_margin outside 0..9")
    if bad_tail:
        errors.append(f"{bad_tail} rows have malformed topics/compatibility tail fields")
    if long_hooks:
        errors.append(f"{long_hooks} rows have hooks longer than 90 characters")

    for fname in ("catalog-index.json",):
        path = os.path.join(base, fname)
        if not os.path.exists(path):
            errors.append(f"missing {path}")
            continue
        with open(path, "r", encoding="utf-8") as fh:
            index = json.load(fh)
        idx_ids = {r["id"] for r in index}
        status = "identical" if idx_ids == ids else "MISMATCH"
        print(f"Tier-1 fallback {fname:22s}: {len(index):,} records, ids {status} vs packed")
        wrong_routes = sum("shard" in r and r["shard"] != id_shard.get(r["id"]) for r in index)
        if wrong_routes:
            errors.append(f"{fname}: {wrong_routes} rows with incorrect shard paths")
        if idx_ids != ids:
            errors.append(f"{fname}: {len(idx_ids)} records, {len(ids - idx_ids)} packed ids absent, "
                          f"{len(idx_ids - ids)} unknown ids present")

    if not args.skip_shards:
        details_dir = os.path.join(base, "data", "details")
        covered: set = set()
        stray = 0
        misplaced = 0
        total_deep = 0
        present_slugs = set()
        for fname in sorted(os.listdir(details_dir)) if os.path.isdir(details_dir) else []:
            if not fname.endswith(".json"):
                continue
            slug = fname[:-5]
            present_slugs.add(slug)
            path = os.path.join(details_dir, fname)
            if os.path.getsize(path) > MAX_SHARD_BYTES:
                errors.append(f"{fname} exceeds the Tier-2 shard size budget")
            with open(path, "r", encoding="utf-8") as fh:
                shard = json.load(fh)
            total_deep += len(shard)
            for key, rec in shard.items():
                try:
                    rid = int(key)
                except (TypeError, ValueError):
                    errors.append(f"{fname}: key {key!r} is not a repo id")
                    break
                if str(rid) != key:
                    # keys must be the canonical decimal form: that is what
                    # `shard[repo.id]` resolves to once JS parses the numeric id
                    errors.append(f"{fname}: key {key!r} is not the canonical id string {rid!r}")
                    break
                covered.add(rid)
                if rid not in ids:
                    stray += 1
                elif id_shard.get(rid) is not None and id_shard[rid] != slug:
                    # W2 §1.7 check #4: the deep record must sit in the shard
                    # file named by the row's domain, or the UI's domain->
                    # shard lookup opens the wrong file and misses the card.
                    misplaced += 1
        missing = ids - covered
        print(f"Tier-2 shards: {len(present_slugs)} files, {total_deep:,} deep records, "
              f"{len(covered):,} unique ids ({len(missing):,} catalog ids without deep record, "
              f"{stray} stray, {misplaced} misplaced)")
        if stray:
            errors.append(f"{stray} shard records have ids not present in the Tier-1 index")
        if misplaced:
            errors.append(f"{misplaced} deep records live in a shard that does not match "
                          f"their row's domain slug")
        if missing:
            errors.append(f"{len(missing)} catalog repositories have no Tier-2 deep record")
        for slug in domain_sizes:
            if slug not in present_slugs:
                errors.append(f"domain shard missing for '{slug}' ({domain_sizes[slug]} repos)")
        for slug in present_slugs - set(domain_sizes):
            errors.append(f"orphan shard '{slug}' has no matching domain in the packed index")

    print()
    if errors:
        print(f"FAILED with {len(errors)} problem(s):")
        for e in errors[:25]:
            print(f"  - {e}")
        return 1
    print(f"OK: catalog artefacts are internally consistent ({len(rows):,} repositories).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
