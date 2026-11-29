import csv
import hashlib
import json

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.model_store import ModelIntegrityError
from app.search import compact, normalize
from app.search_aliases import apply_aliases
from app.validation import PredictRequest, check_inputs


def _search(client, **params):
    r = client.get("/search", params=params)
    assert r.status_code == 200, r.text
    return r.json()["results"]


@pytest.mark.parametrize("raw,norm,comp", [
    ("Ford F-150", "ford f150", "fordf150"), ("CR-V", "crv", "crv"),
    ("  Rav 4 ", "rav 4", "rav4"), ("Citroën", "citroen", "citroen")])
def test_normalize(raw, norm, comp):
    assert normalize(raw) == norm and compact(raw) == comp


@pytest.mark.parametrize("q,out", [("chevy silverado", "chevrolet silverado"), ("vw golf", "volkswagen golf")])
def test_aliases(q, out):
    assert apply_aliases(q) == out


def test_aliases_replace_whole_tokens_only():
    assert apply_aliases("vwx golf") == "vwx golf"


@pytest.mark.parametrize("q,make,model", [
    ("toyta rav4", "Toyota", "RAV4 AWD"), ("hundai", "Hyundai", "Tucson"), ("f150", "Ford", "F-150"),
    ("crv", "Honda", "CR-V"), ("chevy silverado", "Chevrolet", "Silverado"), ("vw golf", "Volkswagen", "Golf")])
def test_typo_search(client, q, make, model):
    res = _search(client, q=q)
    assert (make, model) in [(h["make"], h["model"]) for h in res[:3]]
    assert all(h["score"] >= 70 for h in res) and res == sorted(res, key=lambda h: -h["score"])


def test_search_response_shape(client):
    body = client.get("/search", params={"q": "  toyta rav4 "}).json()
    assert body["query"] == "toyta rav4"
    hit = next(h for h in body["results"] if h["model"] == "RAV4 AWD")
    assert set(hit) == {"make", "model", "score", "years"}
    assert hit["years"] == list(range(1995, 2027))
    assert hit["score"] == round(hit["score"], 1)


@pytest.mark.parametrize("q", ["qxzvbn", "--", "Citroën"])
def test_no_match_is_empty_200(client, q):
    assert _search(client, q=q) == []


@pytest.mark.parametrize("q", ["\x00\x00", "🚗🚗🚗", "ﬁ ﬂ", "'; DROP TABLE x; --", "%%%%", "a" * 50])
def test_search_robust_to_any_string(client, q):
    assert client.get("/search", params={"q": q}).status_code == 200


@pytest.mark.parametrize("q", ["a", "  a  ", "x" * 51])
def test_query_length(client, q):
    r = client.get("/search", params={"q": q})
    assert r.status_code == 422
    (d,) = r.json()["detail"]
    assert d["type"] == "query_length" and d["loc"] == ["query", "q"]


def test_query_length_error_code(settings):
    app = create_app(settings)
    seen = []

    @app.middleware("http")
    async def spy(request, call_next):
        response = await call_next(request)
        seen.append(getattr(request.state, "error_codes", None))
        return response

    with TestClient(app) as c:
        c.get("/search", params={"q": "a"})
    assert seen[-1] == ["query.q:query_length"]


def test_limit_bounds(client):
    assert client.get("/search", params={"q": "rav4", "limit": 11}).status_code == 422
    assert client.get("/search", params={"q": "rav4", "limit": 0}).status_code == 422
    assert len(_search(client, q="rav4", limit=1)) <= 1


def test_year_filter(client):
    models = [h["model"] for h in _search(client, q="rav4", year=2005)]
    assert "RAV4 AWD" in models and "RAV4 Hybrid AWD" not in models
    hybrid = next(h for h in _search(client, q="rav4", year=2020) if h["model"] == "RAV4 Hybrid AWD")
    assert hybrid["years"] == list(range(2016, 2027))


def test_make_filter_is_exact(client):
    assert {h["make"] for h in _search(client, q="rav4", make="Toyota")} == {"Toyota"}
    assert _search(client, q="rav4", make="toyota") == []


def test_ties_broken_by_latest_year(client):
    res = _search(client, q="rav4")
    assert [h["model"] for h in res[:2]] in (["RAV4 AWD", "RAV4 Hybrid AWD"], ["RAV4 Hybrid AWD", "RAV4 AWD"])
    for a, b in zip(res, res[1:]):
        if a["score"] == b["score"]:
            assert a["years"][-1] >= b["years"][-1]


def test_miss_recorded(client, capture_recorder):
    _search(client, q="qxzvbn")
    misses = client.app.state.recorder.misses
    assert len(misses) == 1
    query, best = misses[0]
    assert query == "qxzvbn" and (best is None or isinstance(best, float))


def test_miss_uses_normalized_query(client, capture_recorder):
    _search(client, q="  Q-X/Z_V.B'N  ")
    assert [m[0] for m in client.app.state.recorder.misses] == ["qxzvbn"]


def test_hit_and_empty_query_not_recorded_as_miss(client, capture_recorder):
    _search(client, q="crv")
    _search(client, q="--")
    assert client.app.state.recorder.misses == []


def test_vehicles_exact(client, bundle):
    r = client.get("/vehicles", params={"make": "Toyota", "model": "RAV4 AWD", "year": 2026})
    assert r.status_code == 200
    rows = r.json()["results"]
    assert rows and rows == sorted(rows, key=lambda v: v["vehicle_id"])
    for v in rows:
        assert set(v) == {"vehicle_id", "model_year", "make", "model", "vehicle_class", "engine_size_l",
                          "cylinders", "transmission", "fuel_type", "official"}
        assert set(v["official"]) == {"fuel_l_100km", "co2_g_km"}
        assert (v["make"], v["model"], v["model_year"]) == ("Toyota", "RAV4 AWD", 2026)
        inputs = {k: v[k] for k in PredictRequest.model_fields if k != "vehicle_id"}
        assert check_inputs(PredictRequest(**inputs), bundle.allowed) == []


@pytest.mark.parametrize("make,model", [("Toyota", "Tucson"), ("toyota", "RAV4 AWD"), ("Tesla", "Model 3")])
def test_vehicles_unknown_name_404(client, make, model):
    r = client.get("/vehicles", params={"make": make, "model": model, "year": 2020})
    assert r.status_code == 404 and r.json()["detail"][0]["type"] == "not_found"


def test_vehicles_known_name_no_rows_for_year(client):
    r = client.get("/vehicles", params={"make": "Toyota", "model": "RAV4 Hybrid AWD", "year": 2000})
    assert r.status_code == 200 and r.json() == {"results": []}


def _first_vehicle(client):
    return client.get("/vehicles", params={"make": "Honda", "model": "CR-V", "year": 2020}).json()["results"][0]


def _predict_body(v):
    return {k: v[k] for k in PredictRequest.model_fields}


def test_vehicle_id_kept_when_inputs_match(client, capture_recorder):
    v = _first_vehicle(client)
    assert client.post("/predict", json=_predict_body(v)).status_code == 200
    assert capture_recorder[0].vehicle_id == v["vehicle_id"]


@pytest.mark.parametrize("case", ["edited_engine", "unknown_id", "other_rows_id"])
def test_vehicle_id_dropped(client, capture_recorder, case):
    v = _first_vehicle(client)
    body = _predict_body(v)
    if case == "edited_engine":
        body["engine_size_l"] = 1.4 if v["engine_size_l"] != 1.4 else 1.5
    elif case == "unknown_id":
        body["vehicle_id"] = 999_999
    else:
        body["vehicle_id"] = v["vehicle_id"] + 1
    assert client.post("/predict", json=body).status_code == 200
    assert capture_recorder[0].vehicle_id is None


def _rewrite_vehicles(models_dir, mutate):
    card_path = models_dir / "v1" / "carvet_fuel_v1.json"
    card = json.loads(card_path.read_text())
    csv_path = models_dir / "v1" / card["vehicles_file"]
    with csv_path.open(newline="") as f:
        rows = list(csv.reader(f))
    mutate(rows)
    with csv_path.open("w", newline="") as f:
        csv.writer(f).writerows(rows)
    card["vehicles_sha256"] = hashlib.sha256(csv_path.read_bytes()).hexdigest()
    card_path.write_text(json.dumps(card))


def test_startup_refuses_invalid_vehicle_row(fake_models_dir, settings):
    def add_tesla(rows):
        row = list(rows[1])
        row[0], row[2], row[3] = "99999", "Tesla", "Model 3"
        rows.append(row)

    _rewrite_vehicles(fake_models_dir, add_tesla)
    with pytest.raises(ModelIntegrityError, match="vehicle row 99999"):
        with TestClient(create_app(settings)):
            pass


def test_startup_refuses_malformed_vehicles_csv(fake_models_dir, settings):
    def break_row(rows):
        rows[1][1] = "not-a-year"

    _rewrite_vehicles(fake_models_dir, break_row)
    with pytest.raises(ModelIntegrityError, match="vehicle"):
        with TestClient(create_app(settings)):
            pass


def test_startup_refuses_nan_official_value(fake_models_dir, settings):
    def nan_fuel(rows):
        rows[1][9] = "nan"

    _rewrite_vehicles(fake_models_dir, nan_fuel)
    with pytest.raises(ModelIntegrityError, match="vehicle row"):
        with TestClient(create_app(settings)):
            pass


def test_vehicles_key_order(client):
    v = _first_vehicle(client)
    assert list(v)[:4] == ["vehicle_id", "model_year", "make", "model"]


def test_load_vehicles_hashes_parsed_bytes(fake_models_dir):
    from app.search import load_vehicles

    path = fake_models_dir / "v1" / "carvet_vehicles_v1.csv"
    good = hashlib.sha256(path.read_bytes()).hexdigest()
    rows = load_vehicles(path, good)
    assert len(rows) == len(path.read_text().splitlines()) - 1
    with pytest.raises(ModelIntegrityError, match="sha256"):
        load_vehicles(path, "0" * 64)


# Fix round 1: bounded normalized query length and search cost.

@pytest.mark.parametrize("q", ["ﷺ" * 50, "㍿" * 50], ids=["fdfa_x50", "337f_x50"])
def test_expanding_query_is_bounded(client, capture_recorder, q):
    from app.search import MAX_QUERY, prepare_query

    assert len(normalize(q)) > MAX_QUERY  # NFKD really expands these
    assert len(prepare_query(q)) <= MAX_QUERY
    assert client.get("/search", params={"q": q}).status_code == 200
    assert all(len(m[0]) <= MAX_QUERY for m in client.app.state.recorder.misses)


def test_prepare_query_normalizes_and_aliases_once():
    from app.search import prepare_query

    assert prepare_query("  Chevy  Silver-ado ") == "chevrolet silverado"
    assert prepare_query("x" * 49 + " y") == "x" * 49  # truncated, trailing space dropped


@pytest.mark.parametrize("q,kw", [
    ("rav4", {"make": "Toyota"}), ("rav4", {"year": 2005}), ("toyta", {"make": "Toyota", "year": 2020}),
    ("crv", {"year": 2026}), ("silverado", {"make": "Chevrolet", "year": 2012})])
def test_filtered_search_matches_unfiltered(bundle, client, q, kw):
    from app.search import SearchIndex

    index = SearchIndex(client.app.state.search.rows)
    filtered, f_best = index.search(q, **kw)
    unfiltered, _ = SearchIndex(index.rows).search(q)
    keep = [h for h in unfiltered
            if ("make" not in kw or h.make == kw["make"]) and ("year" not in kw or kw["year"] in h.years)]
    assert filtered == keep
    assert f_best is None or f_best >= max((h.score for h in filtered), default=0)


def test_repeated_query_is_cached_and_equal(client):
    index = client.app.state.search
    first = index.search("toyta rav4", year=2020)
    hits = index.cache_info().hits
    second = index.search("toyta rav4", year=2020)
    assert second == first and index.cache_info().hits == hits + 1
    second[0][0].years.append(1900)  # callers cannot corrupt the cache
    assert index.search("toyta rav4", year=2020) == first


def test_unknown_filters_do_not_grow_cache(client):
    index = client.app.state.search
    before = index.cache_info().currsize
    assert index.search("rav4", make="x" * 5000) == ([], None)
    assert index.search("rav4", year=1800) == ([], None)
    assert index.cache_info().currsize == before


@pytest.mark.parametrize("params", [{"q": "civic", "year": 2027}, {"q": "civic", "make": "NoSuchMake"},
                                    {"q": "rav4", "make": "Honda"}])
def test_filtered_search_without_hits_is_not_a_miss(client, capture_recorder, params):
    # The name may be fine; the filter removed the hits, so it is no alias candidate.
    assert client.get("/search", params=params).json()["results"] == []
    assert client.app.state.recorder.misses == []


@pytest.mark.parametrize("q,expected", [
    ("mercedes benz c300", "mercedesbenz c300"),
    ("alfa romeo giulia", "alfa romeo giulia"),
    ("alfa giulia", "alfa romeo giulia"),
    ("benz c300", "mercedesbenz c300"),
    ("land rover defender", "land rover defender"),
])
def test_spelled_out_makes_are_not_doubled(q, expected):
    from app.search import prepare_query
    assert prepare_query(q) == expected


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
        _row(13, "Toyota", "Camry Hybrid"),
        _row(14, "Ford", "F-150 4X4"),
    ])


@pytest.mark.parametrize(
    "q",
    ["asdfasdgf", "xyz123", "zzzzzz", "123456", "notacarname", "asdf zxcv", "foo bar baz", "xyz 123", "asdf z asdf"],
)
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
    ("toyota camry hybrid 2024", ("Toyota", "Camry Hybrid")),
    ("ford f150 lariat", ("Ford", "F-150")),
    ("ford f150 4x4 2024", ("Ford", "F-150 4X4")),
])
def test_short_and_extra_word_queries_keep_top_hit(q, expected):
    hits, _ = _short_model_index().search(q)
    assert hits and (hits[0].make, hits[0].model) == expected


@pytest.mark.parametrize("q,kw", [
    ("ats", {"make": "Cadillac"}),     # 1-entry filter, shorter slices empty
    ("gt", {"make": "Ford"}),          # multi-entry filter, shorter slices empty
    ("x" * 50, {"make": "Nissan"}),    # 1-entry filter, ge slice empty (miss)
    ("nissan z 2024", {"make": "Nissan"}),  # 1-entry filter, ge slice empty (hit)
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
    if not filtered:
        assert f_best < 70.0
