# Search Fuzzy Matching Tightening Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Eliminate false-positive `/api/search` matches for gibberish queries (issue #6) by making `SearchIndex` fuzzy scoring asymmetric when the query is longer than a candidate choice.

**Architecture:** Precompute choice lengths and a boolean mask for spaced `make + model` forms on `SearchIndex`. In `SearchIndex._search_prepared`, partition each query's candidate choices into disjoint `process.cdist` slices: `fuzz.WRatio` when `len(choice) >= len(query)`, `fuzz.token_set_ratio * 0.95` when `len(choice) < len(query)` on the spaced `make + model` form (spaced query only), and `fuzz.ratio` for all other `len(choice) < len(query)` pairs.

**Tech Stack:** Python 3.12+, `rapidfuzz`, `numpy`, `pytest`, `uv`

**Spec:** [2026-11-29-search-fuzzy-tightening-design.md](../specs/2026-11-29-search-fuzzy-tightening-design.md)

## Global Constraints

- Confined to `SearchIndex` in `app/search.py` plus tests — no new dependencies and no API contract changes.
- Keep `MIN_SCORE = 70.0`, query normalization/aliasing, and tie-breaking (`(-score, -latest_year, make, model)`) unchanged.
- Preserve exact score equivalence between filtered (`year` / `make`) and unfiltered searches.
- Do not tighten 2-character mid-word substring matches on compact forms (explicitly out of scope for #6).
- Uncached query latency stays at or below the existing single `WRatio` pass (~35 ms on 4,530 entries).

## Review Focus

- **Filtered candidate slicing mismatch:** When `year` or `make` narrows `candidates`, choice-length and form-type arrays must slice in lockstep with `choices` so filtered scores match unfiltered scores identically.
- **Empty `cdist` partition:** Very short queries (2 chars, where `len(choice) < len(query)` is empty) or long 50-char queries (where `len(choice) >= len(query)` is empty), especially combined with a 1-entry filter, must skip empty slices cleanly and still return a valid `best` score.
- **Single-word vs multi-word gibberish against short models:** `asdfasdgf`, `xyz123`, `zzzzzz`, `123456`, and `notacarname` must all return `[]` with `best < 70.0`.
- **Miss recording on former false positives:** Unfiltered gibberish queries (`asdfasdgf`, `xyz123`) must record a `search_miss` with a float `best < 70.0` (not `None`).
- **Extra-word and short valid queries:** `toyota camry 2024` and `ford f150 lariat` must rank `Toyota Camry` and `Ford F-150` #1; `nissan z`, `ats`, `gs f`, `gt`, `323`, `toyta`, and `hundai` must still return their expected top matches.

---

### Task 1: Asymmetric fuzzy scoring in `SearchIndex`

**Files:**
- Modify: `app/search.py:172-250`
- Test: `tests/test_search.py`

**Interfaces:**
- Consumes: `app.search.SearchIndex`, `app.search.VehicleRow`, `app.search.MIN_SCORE`, `rapidfuzz.fuzz.{WRatio, ratio, token_set_ratio}`, `rapidfuzz.process.cdist`
- Produces: unchanged public signature `SearchIndex.search(...)` and `SearchIndex.search_prepared(...)` with asymmetric scoring inside `SearchIndex._search_prepared`

- [ ] **Step 1: Write failing unit tests in `tests/test_search.py`**

Add a helper `_row(vehicle_id, make, model, year=2024)` constructing a `VehicleRow` and tests covering gibberish rejection, extra-word ranking, short valid queries, empty-partition edge cases (2-char and 50-char queries with filters), and filtered/unfiltered score equivalence:

```python
def _row(vehicle_id: int, make: str, model: str, year: int = 2024):
    from app.search import VehicleRow

    return VehicleRow(
        vehicle_id=vehicle_id,
        model=model,
        model_year=year,
        make=make,
        vehicle_class="Compact",
        engine_size_l=2.0,
        cylinders=4,
        transmission="A6",
        fuel_type="X",
        official_fuel=8.0,
        official_co2=185.0,
    )


def _short_model_index():
    from app.search import SearchIndex

    return SearchIndex([
        _row(1, "Nissan", "Z"),
        _row(2, "Lexus", "GS F"),
        _row(3, "Cadillac", "ATS"),
        _row(4, "Mazda", "323", year=1995),
        _row(5, "Ferrari", "456", year=2003),
        _row(6, "Ford", "GT"),
        _row(7, "Bentley", "Arnage", year=2009),
        _row(8, "Porsche", "Macan"),
        _row(9, "Toyota", "Camry"),
        _row(10, "Toyota", "4Runner 4WD (Part-Time 4WD)"),
        _row(11, "Ford", "F-150"),
        _row(12, "Ford", "Bronco Badlands 4WD"),
    ])


@pytest.mark.parametrize("q", ["asdfasdgf", "xyz123", "zzzzzz", "123456", "notacarname"])
def test_gibberish_does_not_match_short_models(q):
    hits, best = _short_model_index().search(q)
    assert hits == []
    assert best is not None and best < 70.0


@pytest.mark.parametrize("q,expected", [
    ("nissan z", ("Nissan", "Z")),
    ("ats", ("Cadillac", "ATS")),
    ("gs f", ("Lexus", "GS F")),
    ("gt", ("Ford", "GT")),
    ("323", ("Mazda", "323")),
    ("toyota camry 2024", ("Toyota", "Camry")),
    ("ford f150 lariat", ("Ford", "F-150")),
])
def test_short_and_extra_word_queries_keep_top_hit(q, expected):
    hits, _ = _short_model_index().search(q)
    assert hits and (hits[0].make, hits[0].model) == expected


@pytest.mark.parametrize("q,kw", [
    ("gt", {"make": "Ford"}),          # all choices >= query len (shorter slices empty)
    ("x" * 50, {"make": "Nissan"}),    # all choices < query len (ge slice empty)
    ("toyota camry 2024", {"make": "Toyota", "year": 2024}),
    ("xyz123", {"make": "Nissan"}),
])
def test_asymmetric_filtered_matches_unfiltered(q, kw):
    index = _short_model_index()
    filtered, f_best = index.search(q, **kw)
    unfiltered, _ = _short_model_index().search(q)
    keep = [
        h for h in unfiltered
        if ("make" not in kw or h.make == kw["make"]) and ("year" not in kw or kw["year"] in h.years)
    ]
    assert filtered == keep
    assert f_best is not None
```

- [ ] **Step 2: Run the new tests to verify they fail**

Run: `uv run pytest tests/test_search.py -k "gibberish_does_not_match_short_models or short_and_extra_word_queries or asymmetric_filtered" -v`
Expected: FAIL on `test_gibberish_does_not_match_short_models` (e.g. `asdfasdgf`, `xyz123`, `zzzzzz`, `123456`, `notacarname` return non-empty hits).

- [ ] **Step 3: Implement asymmetric scoring in `app/search.py`**

In `SearchIndex.__init__`:
- Precompute `self._choice_lens = np.array([len(c) for c in self._choices], dtype=np.int32)`.
- Precompute `self._is_full_spaced = np.tile([True, False, False, False], len(self._entries))`.
- Add constant `_TOKEN_SET_WEIGHT = 0.95` on `SearchIndex`.

In `SearchIndex._search_prepared`:
- When `candidates` is filtered, build `choice_lens` and `is_full_spaced` slices matching `choices` (using the same `i * n : (i + 1) * n` indices, or precomputed index array).
- Score `queries = [query, query.replace(" ", "")]` into a `(2, len(choices))` `np.float32` array using three disjoint `process.cdist(..., workers=1)` slices per query `q` (skipping any empty slice):
  1. `choice_lens >= len(q)` -> `fuzz.WRatio`
  2. `qi == 0` and `(choice_lens < len(q)) & is_full_spaced` -> `fuzz.token_set_ratio` multiplied by `0.95`
  3. All remaining `choice_lens < len(q)` indices -> `fuzz.ratio`
- Reduce `per_entry = matrix.max(axis=0).reshape(len(candidates), self._FORMS).max(axis=1)` and keep the existing `best`, `MIN_SCORE` filter, sort, and rounding logic intact.

- [ ] **Step 4: Run unit tests to verify they pass**

Run: `uv run pytest tests/test_search.py -v`
Expected: PASS (all existing and new tests pass).

- [ ] **Step 5: Commit**

```bash
git add app/search.py tests/test_search.py
git commit -m "fix(search): use asymmetric fuzzy scoring to reject gibberish on short models"
```

---

### Task 2: Real-dataset regression tests for issue #6

**Files:**
- Modify: `tests/test_real_model.py`

**Interfaces:**
- Consumes: `real_client` fixture in `tests/test_real_model.py`, `GET /search`, `SearchIndex` from Task 1
- Produces: real-dataset regression test coverage for issue #6 and UAT INP-01

- [ ] **Step 1: Add real-dataset tests in `tests/test_real_model.py`**

Add tests against the full 4,530-entry `carvet_vehicles_v1.csv` via `real_client`:

```python
@pytest.mark.parametrize("q", ["asdfasdgf", "xyz123", "zzzzzz", "123456", "notacarname"])
def test_real_gibberish_returns_empty_and_records_miss(real_client, q):
    recorded = []
    orig = real_client.app.state.recorder.record_search_miss
    real_client.app.state.recorder.record_search_miss = lambda query, best: recorded.append((query, best))
    try:
        r = real_client.get("/search", params={"q": q})
    finally:
        real_client.app.state.recorder.record_search_miss = orig
    assert r.status_code == 200
    assert r.json()["results"] == []
    assert len(recorded) == 1
    assert recorded[0][0] == q
    assert recorded[0][1] is not None and recorded[0][1] < 70.0


@pytest.mark.parametrize(
    "q,make,model",
    [
        ("toyta", "Toyota", ""),
        ("camry", "Toyota", "Camry"),
        ("rav4", "Toyota", "RAV4"),
        ("civic", "Honda", "Civic"),
        ("nissan z", "Nissan", "Z"),
        ("ats", "Cadillac", "ATS"),
        ("gs f", "Lexus", "GS F"),
        ("gt", "Ford", "GT"),
        ("323", "Mazda", "323"),
        ("toyota camry 2024", "Toyota", "Camry"),
        ("ford f150 lariat", "Ford", "F-150"),
    ],
)
def test_real_valid_and_short_queries(real_client, q, make, model):
    res = real_client.get("/search", params={"q": q}).json()["results"]
    assert res
    assert res[0]["make"] == make
    if model:
        assert res[0]["model"] == model
```

- [ ] **Step 2: Run the full test suite**

Run: `uv run pytest -v`
Expected: PASS across all test files (`test_search.py`, `test_real_model.py`, and all other tests).

- [ ] **Step 3: Commit**

```bash
git add tests/test_real_model.py
git commit -m "test(search): add real-dataset regression tests for gibberish and short models"
```
