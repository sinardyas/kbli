# KBLI 2020 Scraper

Scrapes the complete **KBLI 2020** (Klasifikasi Baku Lapangan Usaha Indonesia — the
Indonesian Standard Industrial Classification) hierarchy from the OSS.go.id public
portal, from category down to 5-digit code:

```
A  →  01  →  011  →  0111  →  01111
kategori  golongan_pokok  golongan  subgolongan  kelompok
(letter)   (2-digit)      (3-digit)  (4-digit)    (5-digit)
```

Source page: <https://oss.go.id/id/kbli?version=cb0343bd-fdd8-4acf-8de0-e8e79afcce4e>

## Run

```bash
python3 scrape_kbli.py
```

No dependencies — Python 3 standard library only. Takes ~1 minute (205 paginated
requests, throttled). Outputs land in `./output/`.

## Output

| File | Description |
|------|-------------|
| `output/kbli_2020_tree.json` | **Primary deliverable.** Nested tree: `{version, version_id, kategori: [...]}` where each node is `{kode, level, level_name, judul, uraian, id_kategori, children: [...]}`. |
| `output/kbli_2020_flat.csv` | One row per node. Columns: `kode, level, level_name, parent_kode, kategori, judul, uraian`. 2708 rows (21 categories + 2687 codes). |
| `output/kbli_2020_raw.json` | Raw `_source` records straight from the API (2020 only), for archival/debugging. |
| `output/kbli_2020.sql` | PostgreSQL import file (schema + data). See [Postgres import](#postgres-import). |

`judul` = title, `uraian` = description. `kategori` in the CSV is the top-level letter
each code rolls up to.

## Postgres import

```bash
psql -d mydb -f output/kbli_2020.sql
```

Loads into a single **version-aware** table so multiple KBLI editions can coexist:

```sql
CREATE TABLE kbli (
    version      TEXT      NOT NULL,   -- '2020' (future: '2025', …)
    kode         TEXT      NOT NULL,   -- 'A', '01', '011', '0111', '01111'
    version_id   UUID      NOT NULL,   -- OSS KbliVersion id
    level        SMALLINT  NOT NULL,   -- 1..5
    level_name   TEXT      NOT NULL,   -- kategori/golongan_pokok/golongan/subgolongan/kelompok
    parent_kode  TEXT,                 -- NULL for categories; self-FK within the same version
    kategori     TEXT      NOT NULL,   -- top-level letter (A..U) the node rolls up to
    judul        TEXT      NOT NULL,   -- title
    uraian       TEXT,                 -- description
    PRIMARY KEY (version, kode)
);
```

- **Composite key `(version, kode)`** + self-FK on `(version, parent_kode)` → each edition is a
  self-contained tree. Only **2020** data is loaded currently; a future version drops into the same
  table with no schema change.
- The file is **idempotent per version**: it `DELETE`s that version's rows before re-inserting and
  guards the table/FK/index creation, so it is safe to re-run and won't disturb other editions.

Walk the tree with a recursive CTE, e.g. the `A → 01 → 011 → 0111 → 01111` chain:

```sql
WITH RECURSIVE p AS (
  SELECT kode, parent_kode, judul, 1 AS depth
  FROM kbli WHERE version='2020' AND kode='01111'
  UNION ALL
  SELECT k.kode, k.parent_kode, k.judul, p.depth+1
  FROM kbli k JOIN p ON k.kode = p.parent_kode AND k.version='2020'
) SELECT kode, judul FROM p ORDER BY depth DESC;
```

## Expected result (verified)

- **21** categories (A–U)
- **87** golongan pokok (2-digit) · **244** golongan (3-digit) · **566** subgolongan
  (4-digit) · **1790** kelompok (5-digit) = **2687** codes total
- **2** orphan warnings — `74100` and `77301` — whose immediate 4-digit parent
  (`7410`, `7730`) is absent from the OSS dataset. They are attached to the nearest
  existing ancestor (`741`, `773`) and logged. This is a gap in OSS's data, not a bug.

The script asserts these level counts and prints `counts match expected: YES/NO`.

## API notes

The OSS site is a Next.js app backed by a JSON gateway at `https://gw.oss.go.id/v2/portal`.
No authentication required. Two endpoints are used:

- `GET /kbli/kategori` — all categories for **both** KBLI 2020 and 2025; filtered
  client-side by `KbliVersion.version == "2020"`.
- `GET /kbli?page=N` — Elasticsearch-backed code index, fixed **25 results/page**,
  205 pages, 5109 total records.

### ⚠️ Gotcha: the `?version=` query param is ignored

The gateway returns the **same 5109 records** regardless of the `version` value in the
URL (2020, 2025, or even garbage). The index mixes both KBLI editions (~50/50). Version
filtering therefore happens **client-side** on each record's `_source.version` field
(`"2020"` / `"2025"`). The `kategori`, `kode`, and `size` query params are likewise
ignored; only `page` (and a separate `search=` text query) have any effect.

The KBLI 2020 version id is `cb0343bd-fdd8-4acf-8de0-e8e79afcce4e`; 2025 is
`fff4053d-cbb0-51e9-9dc5-1e85b5740704`.

### Hierarchy reconstruction

The API does not expose parent pointers, so the tree is rebuilt by code prefix:
2-digit codes attach to their category (via `id_kategori`); a 3/4/5-digit code attaches
to the code equal to its prefix (`kode[:-1]`), walking to shorter prefixes if the direct
parent is missing.
