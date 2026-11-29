"""End-to-end test suite for the Fergie Voice-First Community Storefront Portal.

Runs entirely against an isolated LocalJsonRepo(tmp_path) — never touching live
Supabase or burning Gemini quota (GEMINI_API_KEY is monkeypatch-deleted).
"""
import io
import os

import pytest
from fastapi.testclient import TestClient

from backend.database import LocalJsonRepo
from backend.main import create_app
from backend.merge_engine import (
    format_item_display_name,
    normalize_item_key,
    normalize_street_and_neighbourhood,
    resolve_store_coordinates,
    apply_approved_recommendation,
)
from backend.schemas import (
    ExtractedAttributes,
    ExtractedItem,
    ExtractedLocation,
    Storefront,
    VoiceRecommendationOutput,
)
from backend.seed_loader import seed_if_empty
from backend.voice_parser import (
    analyze_submission,
    fallback_parse_text,
    validate_and_normalize_extraction,
)

RESIDENT = {"X-Demo-User-Id": "u_demo_resident"}
OWNER = {"X-Demo-User-Id": "u_demo_owner"}
ADMIN = {"X-Demo-User-Id": "u_demo_admin"}

CH1 = ("I just visited Sunrise Cafe on 24 Queen Street in downtown Fergie. "
       "Their coffee is seriously the best in town.")
CH2 = ("Went back to Sunrise Cafe on Queen Street today! Had another amazing coffee "
       "and a warm chocolate chip cookie out on their cozy patio. Very affordable $$ "
       "prices and vegan options too.")
CH3 = ("Stopped by Bannock Bakehouse on Market Square this morning. The butter tarts "
       "and fresh sourdough bread are incredible, and the staff are always so friendly.")
CH4 = ("Had a great evening at The Thistle & Thorn on Queen Street. Amazing whisky "
       "selection, great fish and chips, and live fiddle music on the riverside patio.")
NEG = "The coffee was terrible, get the cookie instead."


@pytest.fixture()
def client(tmp_path, monkeypatch):
    # Deterministic offline parser: delete the key AFTER imports (pytest timing).
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("SUPABASE_URL", raising=False)
    monkeypatch.delenv("SUPABASE_SECRET_KEY", raising=False)
    monkeypatch.delenv("SUPABASE_SERVICE_ROLE_KEY", raising=False)
    repo = LocalJsonRepo(str(tmp_path / "test_state.json"))
    app = create_app(repo=repo)
    with TestClient(app) as c:
        yield c


def _stores(client):
    return client.get("/api/bootstrap").json()["storefronts"]


def _analyze(client, text, headers=None, hint=None):
    data = {"text": text}
    if hint:
        data["hint_store_id"] = hint
    r = client.post("/api/voice/analyze", data=data, headers=headers or RESIDENT)
    assert r.status_code == 200, r.text[:300]
    return r.json()


def _submit(client, extraction, headers=None, hint=None):
    body = {"extraction": extraction}
    if hint:
        body["hint_store_id"] = hint
    return client.post("/api/recommendations", json=body, headers=headers or RESIDENT)


# ============================================================
# Item key & display-name normalization
# ============================================================

@pytest.mark.parametrize("raw,expected", [
    ("cookies", "cookie"),
    ("brownies", "brownie"),
    ("sandwiches", "sandwich"),
    ("berries", "berry"),
    ("hummus", "hummus"),
    ("fish and chips", "fish-and-chips"),
    ("perogies", "perogies"),
    ("butter tarts", "butter-tart"),
    ("cheese curds", "cheese-curds"),
])
def test_normalize_item_key(raw, expected):
    assert normalize_item_key(raw) == expected


def test_format_item_display_name_preserves_acronyms():
    assert format_item_display_name("BLT", "blt") == "BLT"
    assert format_item_display_name("Fish and Chips", "fish-and-chips") == "Fish and Chips"
    assert format_item_display_name("butter tarts", "butter-tart") == "Butter Tart"
    assert format_item_display_name("cookies", "cookie") == "Cookie"


# ============================================================
# Street & neighbourhood normalization
# ============================================================

def test_normalize_street_and_neighbourhood():
    street, nbhd = normalize_street_and_neighbourhood("24 Queen St., Downtown, Fergie, ON", None)
    assert street == "24 Queen Street"
    assert nbhd == "downtown"


def test_st_andrews_preserved_and_kirk_street():
    # "St. Andrew's" must NOT become "Street Andrew's" (lookbehind guard).
    street, _ = normalize_street_and_neighbourhood("St. Andrew's Hall", None)
    assert "Street Andrew" not in (street or "")
    # Bare neighborhood word "street" does not false-match "kirk street".
    street2, nbhd2 = normalize_street_and_neighbourhood("kirk street", None)
    assert street2 == "Kirk Street" and nbhd2 == "downtown"
    street3, nbhd3 = normalize_street_and_neighbourhood("42 High St", None)
    assert street3 == "42 Highland Street" or street3 == "42 High Street"
    assert nbhd3 in (None, "downtown")


# ============================================================
# 2-tier centroid coordinate resolution
# ============================================================

def _mk_store(slug, lat, lon, street=None, nbhd=None):
    return Storefront(
        id=slug, name=slug, lat=lat, lon=lon, street=street, neighbourhood=nbhd
    )


def test_tier1_street_centroid():
    peers = [_mk_store("a", 43.7051, -80.3760, "24 Queen Street", "downtown"),
             _mk_store("b", 43.7060, -80.3750, "42 Queen Street", "downtown"),
             _mk_store("far", 43.7000, -80.3900, "Mill Street", "mill-flats")]
    lat, lon = resolve_store_coordinates("new", "9 Queen Street", None, peers)
    from backend.merge_engine import deterministic_coord_offset
    d_lat, d_lon = deterministic_coord_offset("new")
    assert lat == pytest.approx((43.7051 + 43.7060) / 2 + d_lat, abs=1e-4)
    assert lon == pytest.approx((-80.3760 + -80.3750) / 2 + d_lon, abs=1e-4)


def test_tier2_neighbourhood_centroid():
    peers = [_mk_store("far", 43.7000, -80.3900, "Mill Street", "mill-flats")]
    lat, lon = resolve_store_coordinates("new2", None, "rural", peers)
    from backend.merge_engine import NEIGHBOURHOOD_COORDS
    base = NEIGHBOURHOOD_COORDS["rural"]
    d_lat, d_lon = deterministic_offset("new2")
    assert lat == pytest.approx(base[0] + d_lat, abs=1e-4)
    assert lon == pytest.approx(base[1] + d_lon, abs=1e-4)


def deterministic_offset(slug):
    from backend.merge_engine import deterministic_coord_offset
    return deterministic_coord_offset(slug)


# ============================================================
# Progressive storefront merge lifecycle
# ============================================================

def _extraction(transcript, items, price=None, vibes=None, street=None, nbhd=None,
                store_name="Sunrise Cafe", highlight=None):
    return VoiceRecommendationOutput(
        transcript=transcript,
        is_valid_recommendation=True,
        matched_business_id=None,
        store_name=store_name,
        category="food-drink",
        location=ExtractedLocation(street=street, neighbourhood=nbhd),
        cluster_match_reasons=[],
        endorsed_items=[ExtractedItem(item_key=k, display_name=d, verbatim_quote=q)
                        for k, d, q in items],
        attributes=ExtractedAttributes(price_level=price, vibe_tags=vibes or []),
        highlight_quote=highlight or transcript,
    )


def test_progressive_merge_lifecycle():
    r1 = _extraction(
        "I love Sunrise Cafe on 24 Queen Street, their coffee is amazing.",
        [("Coffee", "Coffee", "coffee")],
        street="24 Queen Street", nbhd="downtown",
    )
    store = apply_approved_recommendation(None, r1, "u_x", "X", "rev1", all_stores=[])
    assert store.id == "sunrise-cafe"
    assert store.endorsement_count == 1
    assert store.street == "24 Queen Street" and store.neighbourhood == "downtown"
    items = {i.item_key: i for i in store.items}
    assert items["coffee"].endorsement_count == 1
    assert store.price_level is None
    assert store.vibe_tags == {}
    assert store.owner_facts.full_address is None

    r2 = _extraction(
        "Went back to Sunrise Cafe on Queen Street today! Great coffee and a warm "
        "chocolate chip cookie on their cozy patio.",
        [("Coffee", "Coffee", "coffee"), ("Cookies", "Cookie", "cookie")],
        price="$$", vibes=["patio", "cozy"], street="Queen Street",
    )
    store2 = apply_approved_recommendation(store, r2, "u_y", "Y", "rev2", all_stores=[store])
    assert store2.endorsement_count == 2
    items2 = {i.item_key: i.endorsement_count for i in store2.items}
    assert items2 == {"coffee": 2, "cookie": 1}
    assert store2.price_level == "$$"
    assert store2.vibe_tags == {"cozy": 1, "patio": 1}
    assert store2.reviews[0].id == "rev2" and store2.reviews[1].id == "rev1"


def test_price_level_majority_voting():
    r1 = _extraction("Cheap and cheerful.", [], price="$$")
    s1 = apply_approved_recommendation(None, r1, "u_x", "X", "r1", all_stores=[])
    assert s1.price_level == "$$" and s1.price_level_votes == {"$$": 1}
    r2 = _extraction("Cheaper than I thought.", [], price="$")
    s2 = apply_approved_recommendation(s1, r2, "u_x", "X", "r2", all_stores=[s1])
    assert s2.price_level_votes == {"$$": 1, "$": 1} and s2.price_level == "$$"
    r3 = _extraction("Still very affordable.", [], price="$")
    s3 = apply_approved_recommendation(s2, r3, "u_x", "X", "r3", all_stores=[s2])
    assert s3.price_level_votes == {"$$": 1, "$": 2} and s3.price_level == "$"


def test_slug_collision_two_pending_reviews(client):
    ex1 = _analyze(client, CH1)
    assert ex1["store_name"] == "Sunrise Cafe" and ex1["matched_business_id"] is None
    q1 = _submit(client, ex1).json()["queue_item"]["id"]
    ex2 = _analyze(client, CH2)
    q2 = _submit(client, ex2).json()["queue_item"]["id"]

    r1 = client.post(f"/api/admin/queue/{q1}/decide", json={"decision": "approved"}, headers=ADMIN)
    assert r1.status_code == 200
    s1 = r1.json()["storefront"]
    assert s1["id"] == "sunrise-cafe" and s1["endorsement_count"] == 1

    r2 = client.post(f"/api/admin/queue/{q2}/decide", json={"decision": "approved"}, headers=ADMIN)
    assert r2.status_code == 200
    s2 = r2.json()["storefront"]
    # Both merged into ONE store — no duplicate slugs, no overwrite:
    assert s2["id"] == "sunrise-cafe"
    assert s2["endorsement_count"] == 2
    items = {i["item_key"]: i["endorsement_count"] for i in s2["items"]}
    assert items == {"coffee": 2, "cookie": 1}
    assert s2["price_level"] == "$$"


# ============================================================
# Voice parser guardrails
# ============================================================

def test_negative_sentiment_exclusion():
    ex = fallback_parse_text(NEG, [])
    keys = [i.item_key for i in ex.endorsed_items]
    assert "coffee" not in keys
    assert keys == ["cookie"]


def test_invalid_recommendation_pipeline_guard(client):
    # Fallback parser marks stream-of-noise invalid, validates cleanly, and the
    # submission endpoint rejects it with 422.
    ex = _analyze(client, "ummm ahhh errr")
    assert ex["is_valid_recommendation"] is False
    r = _submit(client, ex)
    assert r.status_code == 422

    # Blank-name invalid payload (extra="forbid" model still validates).
    invalid = dict(ex)
    invalid["store_name"] = ""
    r2 = _submit(client, invalid)
    assert r2.status_code == 422


def test_hint_store_id_normalizes_generic_name(client):
    ex = _analyze(client, "This place on Queen Street has great coffee.",
                  hint="thistle-and-thorn")
    assert ex["matched_business_id"] == "thistle-and-thorn"
    assert ex["store_name"] == "The Thistle & Thorn"


def test_all_four_demo_chips_parse(client):
    ex1 = _analyze(client, CH1)
    assert ex1["store_name"] == "Sunrise Cafe"
    assert [i["item_key"] for i in ex1["endorsed_items"]] == ["coffee"]
    assert ex1["location"]["street"] == "24 Queen Street"
    assert ex1["location"]["neighbourhood"] == "downtown"

    ex2 = _analyze(client, CH2)
    keys2 = {i["item_key"] for i in ex2["endorsed_items"]}
    assert keys2 == {"coffee", "cookie"}
    assert ex2["attributes"]["price_level"] == "$$"
    assert "vegan" in ex2["attributes"]["dietary_options"]
    assert set(ex2["attributes"]["vibe_tags"]) >= {"cozy", "patio"}

    ex3 = _analyze(client, CH3)
    assert ex3["matched_business_id"] == "bannock-bakehouse"
    assert {i["item_key"] for i in ex3["endorsed_items"]} >= {"butter-tart", "sourdough"}
    assert ex3["location"]["street"] == "Market Square"

    ex4 = _analyze(client, CH4)
    assert ex4["matched_business_id"] == "thistle-and-thorn"
    keys4 = {i["item_key"] for i in ex4["endorsed_items"]}
    assert {"whisky", "fish-and-chips"} <= keys4


def test_mocked_gemini_unit(monkeypatch):
    """A fake genai client proves the Gemini path validates strictly through
    VoiceRecommendationOutput (no live API call)."""
    import backend.voice_parser as vp
    import google.genai as real_genai
    import types as pytypes

    class FakeTypes:
        class GenerateContentConfig:
            def __init__(self, **kw):
                self.__dict__.update(kw)

        class Part:
            @classmethod
            def from_bytes(cls, data=None, mime_type=None):
                return {"data": data, "mime": mime_type}

    class FakeResponse:
        text = (
            '{"transcript":"Stopped by Bannock Bakehouse on Market Square. '
            'The butter tarts are incredible.","is_valid_recommendation":true,'
            '"matched_business_id":null,"store_name":"Bannock Bakehouse",'
            '"category":"food-drink","location":{"street":"Market Square","neighbourhood":"downtown","landmark":null},'
            '"cluster_match_reasons":[],'
            '"endorsed_items":[{"item_key":"butter tarts","display_name":"Butter Tarts","verbatim_quote":"The butter tarts are incredible"}],'
            '"attributes":{"price_level":null,"vibe_tags":["friendly"],"dietary_options":[]},'
            '"highlight_quote":"The butter tarts are incredible."}'
        )

    class FakeModels:
        def generate_content(self, model=None, contents=None, config=None):
            assert model == "gemini-2.5-flash"
            assert config.response_mime_type == "application/json"
            assert config.temperature == 0.0
            return FakeResponse()

    class FakeClient:
        def __init__(self, api_key=None):
            self.models = FakeModels()

    # Patch the real (already-imported) google.genai attributes directly —
    # backend.voice_parser imports `from google import genai` at call time,
    # so attribute patching (not sys.modules injection) is the reliable seam.
    monkeypatch.setattr(real_genai, "Client", FakeClient, raising=True)
    monkeypatch.setattr(real_genai, "types", FakeTypes, raising=True)
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-not-real")

    stores = [Storefront(id="bannock-bakehouse", name="Bannock Bakehouse",
                          lat=43.7, lon=-80.3, street="59 Market Square")]
    ex = vp.analyze_submission(b"\x10\x11", "", stores, hint_store_id=None,
                               mime_type="audio/webm;codecs=opus")
    assert ex.matched_business_id == "bannock-bakehouse"
    assert ex.endorsed_items[0].item_key == "butter-tart"
    assert ex.endorsed_items[0].verbatim_quote in ex.transcript


# ============================================================
# Seed loader verification
# ============================================================

def test_seed_loader_counts(client):
    boot = client.get("/api/bootstrap").json()
    assert len(boot["storefronts"]) == 93
    assert boot["pending_queue_count"] == 15
    kinds = {"recommendation": 0, "claim": 0}
    for item in client.get("/api/admin/queue?status=pending", headers=ADMIN).json()["items"]:
        kinds[item["kind"]] += 1
    assert kinds == {"recommendation": 11, "claim": 4}


def test_seed_tea_never_matches_team(client):
    for s in _stores(client):
        for item in s["items"]:
            assert item["item_key"] != "team"


def test_seed_dietary_keys_hyphenated(client):
    for s in _stores(client):
        for d in s["dietary_options"]:
            assert "_" not in d
    gluten = [s["id"] for s in _stores(client) if "gluten-free" in s["dietary_options"]]
    assert gluten  # at least one store carries a normalized gluten-free badge


def test_approving_one_seeded_pending_shoutout(client):
    q = client.get("/api/admin/queue?status=pending", headers=ADMIN).json()["items"]
    rec = next(i for i in q if i["kind"] == "recommendation")
    before = next(s for s in _stores(client) if s["id"] == rec["target_store_id"])
    r = client.post(f"/api/admin/queue/{rec['id']}/decide",
                    json={"decision": "approved"}, headers=ADMIN)
    assert r.status_code == 200
    after = r.json()["storefront"]
    assert after["endorsement_count"] == before["endorsement_count"] + 1


# ============================================================
# Full RBAC & API lifecycle (C1-C5)
# ============================================================

def test_visitor_capabilities_and_guards(client):
    # C2: visitors can browse.
    boot = client.get("/api/bootstrap")
    assert boot.status_code == 200
    assert len(boot.json()["storefronts"]) == 93
    share = client.get("/stores/bannock-bakehouse")
    assert share.status_code == 200
    assert "og:title" in share.text
    assert "EndorseAction" in share.text
    assert client.get("/stores/nonexistent-store").status_code == 404

    # Guards: 401 for visitors, even with malformed bodies.
    assert client.post("/api/voice/analyze").status_code == 401
    assert client.post("/api/recommendations", json={}).status_code == 401
    assert client.post("/api/stores/bannock-bakehouse/claim", json={}).status_code == 401
    assert client.patch("/api/stores/bannock-bakehouse/owner-facts", json={}).status_code == 401
    assert client.get("/api/admin/queue").status_code == 401


def test_resident_capabilities_and_guards(client):
    assert client.get("/api/admin/queue", headers=RESIDENT).status_code == 403
    assert client.patch("/api/stores/bannock-bakehouse/owner-facts",
                        json={"hours_summary": "x"}, headers=RESIDENT).status_code == 403

    # Voice/text recommendation round trip.
    ex = _analyze(client, CH3)
    r = _submit(client, ex, headers=RESIDENT)
    assert r.status_code == 201
    qid = r.json()["queue_item"]["id"]

    # Claim an unclaimed store, then duplicate claim -> 409.
    unclaimed = next(s for s in _stores(client)
                     if s["owner_facts"]["claim_status"] == "unclaimed")
    r1 = client.post(f"/api/stores/{unclaimed['id']}/claim",
                     json={"note": "I run this shop."}, headers=RESIDENT)
    assert r1.status_code == 201
    r2 = client.post(f"/api/stores/{unclaimed['id']}/claim",
                     json={"note": "again"}, headers=RESIDENT)
    assert r2.status_code == 409

    # Admin can approve the recommendation the resident just submitted.
    r3 = client.post(f"/api/admin/queue/{qid}/decide",
                     json={"decision": "approved"}, headers=ADMIN)
    assert r3.status_code == 200


def test_owner_capabilities_and_guards(client):
    owned = next(s for s in _stores(client)
                 if s["owner_facts"]["owner_user_id"] == "u_demo_owner"
                 and s["owner_facts"]["claim_status"] == "verified")
    assert owned["id"] == "bannock-bakehouse"
    lat0, lon0 = owned["lat"], owned["lon"]

    # Verified owner edits own facts; seeded GPS pin preserves on hours edit.
    r = client.patch(f"/api/stores/{owned['id']}/owner-facts",
                     json={"hours_summary": "Mon-Fri 7-5"}, headers=OWNER)
    assert r.status_code == 200
    assert r.json()["storefront"]["lat"] == lat0
    assert r.json()["storefront"]["lon"] == lon0

    # Same-street address edit also preserves the pin.
    r2 = client.patch(f"/api/stores/{owned['id']}/owner-facts",
                      json={"full_address": f"{owned['street']}, Fergie, ON"},
                      headers=OWNER)
    assert r2.status_code == 200
    assert r2.json()["storefront"]["lat"] == lat0
    assert r2.json()["storefront"]["lon"] == lon0

    # extra="forbid" blocks items / reviews / endorsement_count tampering.
    for bad in ({"items": []}, {"reviews": []}, {"endorsement_count": 99}):
        r3 = client.patch(f"/api/stores/{owned['id']}/owner-facts",
                          json=bad, headers=OWNER)
        assert r3.status_code == 422

    # Owner cannot edit a store they don't own, nor see the admin queue.
    target = next(s for s in _stores(client)
                  if s["owner_facts"]["claim_status"] == "unclaimed"
                  and s["id"] != owned["id"])
    r4 = client.patch(f"/api/stores/{target['id']}/owner-facts",
                      json={"hours_summary": "x"}, headers=OWNER)
    assert r4.status_code == 403
    assert client.get("/api/admin/queue", headers=OWNER).status_code == 403


def test_admin_queue_lifecycle(client):
    # Approve a claim (from seed: rq_001 gorge-view-bnb by u_demo_owner).
    q = client.get("/api/admin/queue?status=pending", headers=ADMIN).json()["items"]
    seed_claim = next(i for i in q if i["kind"] == "claim" and i["id"] == "rq_001")
    r = client.post(f"/api/admin/queue/{seed_claim['id']}/decide",
                    json={"decision": "approved"}, headers=ADMIN)
    assert r.status_code == 200
    facts = r.json()["storefront"]["owner_facts"]
    assert facts["claim_status"] == "verified"
    assert facts["owner_user_id"] == "u_demo_owner"

    # Claimant's roles now include business_owner.
    r2 = client.post("/api/auth/login", json={"user_id": "u_demo_owner"})
    assert set(r2.json()["roles"]) >= {"business_owner"}

    # Reject another seeded claim (rq_002 hartley-plumbing) -> unclaimed reset.
    seed_claim2 = next(i for i in q if i["kind"] == "claim" and i["id"] == "rq_002")
    r3 = client.post(f"/api/admin/queue/{seed_claim2['id']}/decide",
                     json={"decision": "rejected"}, headers=ADMIN)
    assert r3.status_code == 200
    facts3 = r3.json()["storefront"]["owner_facts"]
    assert facts3["claim_status"] == "unclaimed"
    assert facts3["owner_user_id"] is None

    # Re-deciding any decided queue item (e.g. rq_001 again) -> 409.
    r4 = client.post(f"/api/admin/queue/{seed_claim['id']}/decide",
                     json={"decision": "approved"}, headers=ADMIN)
    assert r4.status_code == 409

    # Missing queue item -> 404.
    r5 = client.post("/api/admin/queue/q_missing_id/decide",
                     json={"decision": "approved"}, headers=ADMIN)
    assert r5.status_code == 404


def test_login_cookie_lifecycle(client):
    r = client.post("/api/auth/login", json={"user_id": "u_demo_admin"})
    assert r.status_code == 200
    assert "fergie_user_id=u_demo_admin" in r.headers["set-cookie"]
    # Cookie now drives identity (header absent).
    who = client.get("/api/bootstrap").json()["current_user"]
    assert who["id"] == "u_demo_admin"
    # Logout resets to visitor and deletes the cookie.
    r2 = client.post("/api/auth/login", json={"user_id": "visitor"})
    assert client.get("/api/bootstrap").json()["current_user"]["id"] == "visitor"
    # Unknown user -> 404.
    assert client.post("/api/auth/login", json={"user_id": "ghost"}).status_code == 404


def test_share_route_content(client):
    r = client.get("/stores/bannock-bakehouse")
    assert r.status_code == 200
    body = r.text
    assert 'property="og:title"' in body
    assert 'property="og:description"' in body
    assert 'property="og:url"' in body
    assert "EndorseAction" in body
    assert "LocalBusiness" in body
    assert "window.location.replace" in body
    assert "bannock-bakehouse" in body


# ============================================================
# Upload / analyze edge cases
# ============================================================

def test_voice_analyze_guards(client):
    # empty both -> 400
    r = client.post("/api/voice/analyze", data={}, headers=RESIDENT)
    assert r.status_code == 400
    # audio-only without Gemini key -> 422
    r2 = client.post(
        "/api/voice/analyze",
        files={"audio": ("rec.webm", io.BytesIO(b"not-really-audio"), "audio/webm")},
        data={"text": ""},
        headers=RESIDENT,
    )
    assert r2.status_code == 422
    # oversize audio -> 413
    big = io.BytesIO(b"\x00" * (8_000_001))
    r3 = client.post(
        "/api/voice/analyze",
        files={"audio": ("big.webm", big, "audio/webm")},
        data={"text": ""},
        headers=RESIDENT,
    )
    assert r3.status_code == 413


def test_carto_tile_proxy(client, monkeypatch):
    seen = {}

    class FakeResp:
        status_code = 200
        content = b"\x89PNG\r\n\x1a\nfake-tile"
        headers = {"content-type": "image/png"}

    async def fake_get(url, params=None):
        seen["url"] = url
        seen["params"] = params
        return FakeResp()

    monkeypatch.setenv("carto_key", "cb1_test_key")
    monkeypatch.setattr(client.app.state.tile_client, "get", fake_get)

    r = client.get("/api/tiles/15/9068/11919@2x.png")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("image/png")
    assert r.content == b"\x89PNG\r\n\x1a\nfake-tile"
    assert seen["url"].endswith("/light_nolabels/15/9068/11919@2x.png")
    assert seen["params"] == {"key": "cb1_test_key"}

    assert client.get("/api/tiles/15/9068/bad.png").status_code == 404
    assert client.get("/api/tiles/25/0/0.png").status_code == 404
