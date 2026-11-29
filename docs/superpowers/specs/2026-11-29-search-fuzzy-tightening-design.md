# Search Fuzzy Matching Tightening (Issue #6)

## Intent & Why
Fix [mss-io/carvet-backend#6](https://github.com/mss-io/carvet-backend/issues/6) (UAT finding **INP-01** from `mss-io/carvet-frontend#10`): `GET /api/search` currently returns false-positive matches for gibberish queries (e.g., `asdfasdgf` -> `Lexus GS F` / `Cadillac ATS` at `72.0`; `xyz123` -> `Nissan Z` at `90.0` / `Mazda 323` at `72.0`) because `rapidfuzz.fuzz.WRatio` is symmetric and slides short candidate names inside longer unrelated queries via `partial_ratio * 0.9`. Gibberish queries should return `[]` so the frontend shows *"No car found."*

## Goals, Non-Goals & Anti-Goals
- **Goals:**
  - Return `[]` for gibberish queries (`asdfasdgf`, `xyz123`, `zzzzzz`, `123456`, `notacarname`, etc.) and record them as `search_miss` when unfiltered.
  - Keep real typos (`toyta`, `toyta rav4`, `hundai`), normal make/model queries (`camry`, `rav4`, `civic`, `f150`, `crv`, `chevy silverado`, `vw golf`), short valid queries (`gt`, `x5`, `a4`, `ats`, `gs f`, `323`, `nissan z`), and extra-word queries (`toyota camry 2024`, `ford f150 lariat`) returning relevant top matches.
- **Non-Goals:**
  - Tightening 2-character mid-word substring matches on compact forms (e.g., `es` matching `xDrive Sedan`). Kept out of scope for #6 to minimize blast radius.
  - Changing `MIN_SCORE = 70.0`, query normalization, alias expansion, or API response shapes.
- **Anti-Goals:**
  - Raising `MIN_SCORE` globally (breaks make-only typos like `toyta` at `76.9` and `hundai` at `77.7`).
  - Regressing search latency or breaking cache / filter invariants (`test_filtered_search_matches_unfiltered`).

## Constraints
- Confined to `SearchIndex` in `app/search.py` (no new dependencies, no API contract changes).
- Must preserve exact score equivalence between filtered (`year` / `make`) and unfiltered searches.
- Uncached query latency should stay at or below the current single `WRatio` pass (~35 ms on 4,530 entries).

## Approaches Considered
- **Dropped — Hard length gate on short models (`len(model) < 4`):** Skipping standalone short model forms when `len(query) > len(choice)` is leaky: 5–6 char models still match inside longer gibberish (e.g., `notacarname` still matches `Bentley Arnage` at `75.0` and `Porsche Macan` at `72.0`).
- **Approach 1 — Asymmetric `WRatio` + `fuzz.ratio`:** Keep `WRatio` when `len(choice) >= len(query)` and use `fuzz.ratio` when `len(choice) < len(query)`. Simplest rule and eliminates all gibberish false positives, but extra-word queries like `toyota camry 2024` or `ford f150 lariat` score the shorter base model (`Toyota Camry`) lower under `ratio` so it can rank behind longer-named trims of the same make.
- **Approach 2 — Asymmetric `WRatio` + `token_set_ratio` (full name) / `ratio` (model & compact) *(Chosen)*:**
  - When `len(choice) >= len(query)`: score with `fuzz.WRatio` (unchanged behavior for partial queries, typos, and short valid queries).
  - When `len(choice) < len(query)`:
    - On the spaced `make + model` form (with the spaced query): score with `fuzz.token_set_ratio * 0.95` so extra-word queries (`toyota camry 2024`, `ford f150 lariat`) still rank the exact base model #1 (`95.0`).
    - On standalone `model` and compact forms: score with `fuzz.ratio` to block all character-level reverse substrings and prevent single-letter models like `Z` from matching a stray token.
  - **Why chosen:** Eliminates reverse-substring gibberish matches completely without regressing multi-word queries that include a year or trim, at slightly better latency (~32 ms uncached) via disjoint `cdist` slices.

## Decided Behavior
- Focused fix using **Approach 2** above.
- Keep `MIN_SCORE = 70.0` and existing tie-breaking (`(-score, -latest_year, make, model)`).

## Left to the Builder
- Precomputing choice lengths / form flags on `SearchIndex` and implementing the disjoint `process.cdist` scoring slices in `SearchIndex._search_prepared` (handling both unfiltered and `year`/`make`-filtered candidate subsets).
- Adding regression tests in `tests/test_search.py` and `tests/test_real_model.py` covering gibberish queries (`asdfasdgf`, `xyz123`, `zzzzzz`, `123456`, `notacarname`), short valid models (`nissan z`, `ats`, `gs f`, `gt`, `323`), make-only typos (`toyta`, `hundai`), and extra-word queries (`toyota camry 2024`, `ford f150 lariat`).
