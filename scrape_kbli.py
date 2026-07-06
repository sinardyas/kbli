#!/usr/bin/env python3
"""Scrape the complete KBLI 2020 hierarchy from the OSS.go.id public gateway.

Builds the full tree  A -> 01 -> 011 -> 0111 -> 01111  (category -> golongan pokok
-> golongan -> subgolongan -> kelompok) and writes a nested JSON tree, a flat CSV,
and a raw record dump into ./output/.

Stdlib only. Run: python3 scrape_kbli.py
See README.md for API notes (notably: the ?version= query param is IGNORED by the
gateway, so version filtering is done client-side on _source.version).
"""

import csv
import json
import os
import time
import urllib.error
import urllib.request

GW_BASE = "https://gw.oss.go.id/v2/portal"
VERSION_2020 = "cb0343bd-fdd8-4acf-8de0-e8e79afcce4e"
TARGET_VERSION = "2020"
USER_AGENT = "Mozilla/5.0 (kbli-scrapper; +https://oss.go.id/id/kbli)"
OUTPUT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "output")

LEVEL_NAMES = {
    1: "kategori",        # letter, e.g. A
    2: "golongan_pokok",  # 2-digit, e.g. 01
    3: "golongan",        # 3-digit, e.g. 011
    4: "subgolongan",     # 4-digit, e.g. 0111
    5: "kelompok",        # 5-digit, e.g. 01111
}

# Expected counts, verified during planning against the live API.
EXPECTED = {"kategori": 21, 2: 87, 3: 244, 4: 566, 5: 1790}


def _get_json(url, retries=3, backoff=1.5):
    """GET a URL and parse JSON, retrying on transient errors."""
    last_err = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(
                url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"}
            )
            with urllib.request.urlopen(req, timeout=45) as resp:
                return json.load(resp)
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as err:
            last_err = err
            if attempt < retries - 1:
                time.sleep(backoff * (attempt + 1))
    raise RuntimeError(f"GET failed after {retries} attempts: {url}\n  {last_err}")


def _pick_lang(localization, field):
    """Return the Indonesian text for a field, falling back to English."""
    localization = localization or {}
    for lang in ("id", "en"):
        block = localization.get(lang) or {}
        val = block.get(field)
        if val:
            return val
    return ""


def fetch_categories():
    """Fetch KBLI 2020 categories (A-U). Returns dict: id_kategori -> node."""
    print("Fetching categories ...")
    payload = _get_json(f"{GW_BASE}/kbli/kategori")
    cats = {}
    for item in payload.get("data", []):
        kv = item.get("KbliVersion") or {}
        if kv.get("version") != TARGET_VERSION:
            continue
        loc = item.get("localization")
        cats[item["id"]] = {
            "kode": item["kode"],
            "level": 1,
            "level_name": LEVEL_NAMES[1],
            "judul": _pick_lang(loc, "judul"),
            "uraian": _pick_lang(loc, "uraian"),
            "id_kategori": item["id"],
            "children": [],
        }
    print(f"  -> {len(cats)} categories (version {TARGET_VERSION})")
    return cats


def fetch_all_codes():
    """Paginate the /kbli index and return 2020 codes deduped by kode.

    Also returns the raw 2020 _source records (for the archival dump).
    """
    print("Fetching codes (paginated) ...")
    first = _get_json(f"{GW_BASE}/kbli?page=1")
    total_pages = first["meta"]["totalPage"]
    total_records = first["meta"]["count"]
    print(f"  index reports {total_records} records across {total_pages} pages")

    by_kode = {}
    raw = {}  # kode -> raw _source
    dropped_dupes = 0

    def ingest(result):
        nonlocal dropped_dupes
        for rec in result:
            src = rec.get("_source", {})
            if src.get("version") != TARGET_VERSION:
                continue
            kode = src.get("kode")
            if not kode:
                continue
            if kode in by_kode:
                dropped_dupes += 1
                continue
            loc = src.get("localization")
            by_kode[kode] = {
                "kode": kode,
                "level": len(kode),
                "level_name": LEVEL_NAMES.get(len(kode), f"len{len(kode)}"),
                "judul": _pick_lang(loc, "judul"),
                "uraian": _pick_lang(loc, "uraian"),
                "id_kategori": src.get("id_kategori"),
                "children": [],
            }
            raw[kode] = src

    ingest(first["data"]["result"])
    for page in range(2, total_pages + 1):
        data = _get_json(f"{GW_BASE}/kbli?page={page}")
        ingest(data["data"]["result"])
        if page % 25 == 0 or page == total_pages:
            print(f"  page {page}/{total_pages} ... kept {len(by_kode)} codes")
        time.sleep(0.2)  # be polite

    print(f"  -> {len(by_kode)} unique 2020 codes (dropped {dropped_dupes} duplicate kodes)")
    return by_kode, raw


def build_tree(categories, codes):
    """Attach every code to its parent, returning the sorted category roots."""
    print("Building tree ...")
    orphans = []
    # 2-digit codes hang off their category via id_kategori.
    # 3/4/5-digit codes hang off the code equal to their prefix (kode[:-1]),
    # walking to shorter prefixes if a direct parent is missing.
    for kode in sorted(codes, key=lambda k: (len(k), k)):
        node = codes[kode]
        if len(kode) == 2:
            cat = categories.get(node["id_kategori"])
            if cat is None:
                orphans.append((kode, "no category for id_kategori"))
                continue
            cat["children"].append(node)
            continue
        parent = codes.get(kode[:-1])
        if parent is None:
            # Orphan fallback: walk shorter prefixes until one exists.
            attached = False
            for cut in range(len(kode) - 2, 1, -1):
                anc = codes.get(kode[:cut])
                if anc is not None:
                    anc["children"].append(node)
                    orphans.append((kode, f"missing parent {kode[:-1]}, attached to {kode[:cut]}"))
                    attached = True
                    break
            if not attached:
                orphans.append((kode, f"missing parent {kode[:-1]}, no ancestor found"))
            continue
        parent["children"].append(node)

    def sort_children(node):
        node["children"].sort(key=lambda c: c["kode"])
        for child in node["children"]:
            sort_children(child)

    roots = [categories[cid] for cid in categories]
    roots.sort(key=lambda c: c["kode"])
    for root in roots:
        sort_children(root)

    if orphans:
        print(f"  ! {len(orphans)} orphan warning(s):")
        for kode, msg in orphans:
            print(f"      {kode}: {msg}")
    return roots, orphans


def flatten(roots):
    """Yield flat rows (dict) for every node, depth-first, parent before child."""
    def walk(node, parent_kode, kategori):
        yield {
            "kode": node["kode"],
            "level": node["level"],
            "level_name": node["level_name"],
            "parent_kode": parent_kode,
            "kategori": kategori,
            "judul": node["judul"],
            "uraian": node["uraian"],
        }
        cat = node["kode"] if node["level"] == 1 else kategori
        for child in node["children"]:
            yield from walk(child, node["kode"], cat)

    for root in roots:
        yield from walk(root, "", "")


def _sql_str(value):
    """Render a Python value as a Postgres SQL literal.

    Empty/None -> NULL; otherwise a single-quoted string with quotes doubled.
    Literal newlines are left as-is (valid in standard-conforming strings).
    """
    if value is None or value == "":
        return "NULL"
    return "'" + str(value).replace("'", "''") + "'"


def write_sql(rows, path, version, version_id):
    """Write a version-aware Postgres import file for the given flat rows.

    Schema is a single `kbli` table keyed on (version, kode) so multiple KBLI
    editions can coexist. The file is idempotent per version: it deletes existing
    rows for `version` before re-inserting, and adds the FK/indexes only if absent.
    """
    columns = ["version", "kode", "version_id", "level", "level_name",
               "parent_kode", "kategori", "judul", "uraian"]
    batch_size = 500

    def value_tuple(row):
        kategori = row["kategori"] or (row["kode"] if row["level"] == 1 else "")
        cells = [
            _sql_str(version),
            _sql_str(row["kode"]),
            _sql_str(version_id),
            str(row["level"]),
            _sql_str(row["level_name"]),
            _sql_str(row["parent_kode"]),
            _sql_str(kategori),
            _sql_str(row["judul"]),
            _sql_str(row["uraian"]),
        ]
        return "(" + ", ".join(cells) + ")"

    with open(path, "w", encoding="utf-8") as fh:
        fh.write(
            "-- KBLI import for PostgreSQL\n"
            f"-- Source: https://oss.go.id/id/kbli?version={version_id}\n"
            f"-- Version: {version} (version_id {version_id})\n"
            f"-- Rows: {len(rows)} (generated by scrape_kbli.py)\n"
            "-- Version-aware schema: (version, kode) is the primary key, so multiple\n"
            "-- KBLI editions can live in the same table. This file loads one version and\n"
            "-- is idempotent per version (safe to re-run; only its own version's rows change).\n\n"
            "BEGIN;\n\n"
            "CREATE TABLE IF NOT EXISTS kbli (\n"
            "    version      TEXT      NOT NULL,\n"
            "    kode         TEXT      NOT NULL,\n"
            "    version_id   UUID      NOT NULL,\n"
            "    level        SMALLINT  NOT NULL,\n"
            "    level_name   TEXT      NOT NULL,\n"
            "    parent_kode  TEXT,\n"
            "    kategori     TEXT      NOT NULL,\n"
            "    judul        TEXT      NOT NULL,\n"
            "    uraian       TEXT,\n"
            "    PRIMARY KEY (version, kode)\n"
            ");\n\n"
            f"DELETE FROM kbli WHERE version = {_sql_str(version)};\n\n"
        )

        # Insert ordered by level so parents precede children (readability; the FK is
        # added afterwards so ordering is not strictly required).
        ordered = sorted(rows, key=lambda r: (r["level"], r["kode"]))
        collist = ", ".join(columns)
        for start in range(0, len(ordered), batch_size):
            chunk = ordered[start:start + batch_size]
            fh.write(f"INSERT INTO kbli ({collist}) VALUES\n")
            fh.write(",\n".join(value_tuple(r) for r in chunk))
            fh.write(";\n\n")

        # Self-FK within a version and helpful indexes, each added only if absent so a
        # second edition's import file does not error on re-adding them.
        fh.write(
            "DO $$\n"
            "BEGIN\n"
            "    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'kbli_parent_fk') THEN\n"
            "        ALTER TABLE kbli ADD CONSTRAINT kbli_parent_fk\n"
            "            FOREIGN KEY (version, parent_kode) REFERENCES kbli (version, kode);\n"
            "    END IF;\n"
            "END $$;\n\n"
            "CREATE INDEX IF NOT EXISTS kbli_parent_kode_idx ON kbli (parent_kode);\n"
            "CREATE INDEX IF NOT EXISTS kbli_level_idx       ON kbli (level);\n"
            "CREATE INDEX IF NOT EXISTS kbli_kategori_idx    ON kbli (kategori);\n"
            "CREATE INDEX IF NOT EXISTS kbli_version_idx     ON kbli (version);\n\n"
            "COMMIT;\n"
        )


def summarize(roots):
    counts = {}

    def walk(node):
        counts[node["level"]] = counts.get(node["level"], 0) + 1
        for child in node["children"]:
            walk(child)

    for root in roots:
        walk(root)
    return counts


def main():
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    categories = fetch_categories()
    codes, raw = fetch_all_codes()
    roots, orphans = build_tree(categories, codes)

    tree_path = os.path.join(OUTPUT_DIR, "kbli_2020_tree.json")
    with open(tree_path, "w", encoding="utf-8") as fh:
        json.dump(
            {"version": TARGET_VERSION, "version_id": VERSION_2020, "kategori": roots},
            fh, ensure_ascii=False, indent=2,
        )

    flat_path = os.path.join(OUTPUT_DIR, "kbli_2020_flat.csv")
    rows = list(flatten(roots))
    with open(flat_path, "w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(
            fh, fieldnames=["kode", "level", "level_name", "parent_kode",
                            "kategori", "judul", "uraian"],
        )
        writer.writeheader()
        writer.writerows(rows)

    raw_path = os.path.join(OUTPUT_DIR, "kbli_2020_raw.json")
    with open(raw_path, "w", encoding="utf-8") as fh:
        json.dump(list(raw.values()), fh, ensure_ascii=False, indent=2)

    sql_path = os.path.join(OUTPUT_DIR, "kbli_2020.sql")
    write_sql(rows, sql_path, TARGET_VERSION, VERSION_2020)

    # Summary + sanity checks
    counts = summarize(roots)
    print("\n=== Summary ===")
    print(f"  categories (level 1): {counts.get(1, 0)}  (expected {EXPECTED['kategori']})")
    for lvl in (2, 3, 4, 5):
        print(f"  {LEVEL_NAMES[lvl]} (level {lvl}, {lvl}-digit): "
              f"{counts.get(lvl, 0)}  (expected {EXPECTED[lvl]})")
    total_codes = sum(counts.get(l, 0) for l in (2, 3, 4, 5))
    print(f"  total codes (levels 2-5): {total_codes}")
    print(f"  total rows in flat CSV: {len(rows)}")
    print(f"  orphan warnings: {len(orphans)}")

    ok = (counts.get(1) == EXPECTED["kategori"]
          and all(counts.get(l) == EXPECTED[l] for l in (2, 3, 4, 5)))
    print("  counts match expected: " + ("YES" if ok else "NO (investigate)"))

    print("\nWrote:")
    for p in (tree_path, flat_path, raw_path, sql_path):
        print(f"  {p}")


if __name__ == "__main__":
    main()
