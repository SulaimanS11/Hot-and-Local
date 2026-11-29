"""Deterministic seed loader: data/seed/*.json -> initial portal state (architectures.md Section 7.3B)."""
import importlib.util
import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from backend.merge_engine import (
    CANONICAL_STREETS,
    NEIGHBOURHOOD_COORDS,
    format_item_display_name,
    normalize_item_key,
    normalize_street_and_neighbourhood,
    slugify,
)
from backend.schemas import (
    ExtractedAttributes,
    ExtractedItem,
    ExtractedLocation,
    OwnerClaimedFacts,
    QueueItem,
    Storefront,
    StorefrontItem,
    StorefrontReview,
    UserProfile,
    VoiceRecommendationOutput,
)

logger = logging.getLogger("fergie.seed_loader")

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SEED_DIR = PROJECT_ROOT / "data" / "seed"

SEED_ITEM_KEYWORDS: list[str] = [
    "butter tarts", "butter tart", "sourdough", "coffee", "espresso", "latte",
    "cookies", "cookie", "pie", "pies", "fiddle night", "fiddle", "whisky",
    "tasting flight", "cider", "craft beer", "fish and chips", "faucet washer",
    "burst pipe", "prescription", "tech help", "river advice", "pottery",
    "bowl", "cheese curds", "curds", "maple syrup", "books", "book", "haircut",
    "flowers", "ice cream", "pizza", "perogies", "sausage", "tea", "quilt",
    "bicycle", "lamp", "naan", "gifts", "honour box", "class", "taxes",
]

# Default neighbourhood name -> slug mapping used when a seed business address
# carries a long-form neighbourhood ("North Ward" -> "north-ward").
_DEFAULT_NBHD_FALLBACK = "downtown"


def _load_seed_file(filename: str) -> Any:
    with open(SEED_DIR / filename, encoding="utf-8") as fh:
        return json.load(fh)


def normalize_seed_timestamp(ts: str | None) -> str:
    if not ts:
        return "2026-11-15T12:00:00Z"
    ts = ts.strip()
    if len(ts) == 10:  # "YYYY-MM-DD"
        return f"{ts}T12:00:00Z"
    if len(ts) == 16 and "T" in ts:  # "YYYY-MM-DDTHH:MM"
        return f"{ts}:00Z"
    return ts if ts.endswith("Z") else f"{ts}Z"


def format_hours_summary(hours: dict | None, hours_note: str | None = None) -> str | None:
    if not hours:
        return hours_note
    day_labels = [("mon", "Mon"), ("tue", "Tue"), ("wed", "Wed"), ("thu", "Thu"), ("fri", "Fri"), ("sat", "Sat"), ("sun", "Sun")]
    parts = []
    for key, label in day_labels:
        spans = hours.get(key)
        if spans:
            parts.append(f"{label} {', '.join(f'{s[0]}-{s[1]}' for s in spans)}")
    summary = " · ".join(parts) if parts else "Closed"
    return f"{summary} ({hours_note})" if hours_note else summary


def _seed_neighbourhood_slug(raw_nbhd: str | None) -> str | None:
    """Maps a seed neighbourhood string ('downtown', 'North Ward', ...) to its
    canonical slug, or None when unrecognized (never guesses a new slug)."""
    if not raw_nbhd or not str(raw_nbhd).strip():
        return None
    slug = str(raw_nbhd).strip().lower().replace(" ", "-")
    return slug if slug in NEIGHBOURHOOD_COORDS else None


def _extract_keyword_items(
    text: str,
    store_id: str,
    existing_item_keys: set[str] | None = None,
) -> list[StorefrontItem]:
    """
    Case-insensitive word-boundary regex scan of a shoutout text against
    SEED_ITEM_KEYWORDS (so 'tea' never false-matches 'team'), merging singular/
    plural keyword variants (e.g. 'butter tarts' and 'butter tart') into a single
    item via normalize_item_key(). Longer multi-word keywords take precedence so
    'butter tarts' is captured as one item ('butter-tart'), never alongside a
    spurious 'tart'; similar subset pairs (curds⊂cheese curds, fiddle⊂fiddle
    night, book⊂books) are suppressed when their superset matched.
    """
    matched_phrases: list[str] = []
    matched_spans: list[tuple[int, int]] = []
    for phrase in sorted(SEED_ITEM_KEYWORDS, key=len, reverse=True):
        hit = re.search(r"\b" + re.escape(phrase) + r"\b", text, flags=re.IGNORECASE)
        if hit is None:
            continue
        # Shorter subset keywords ('curds' inside 'cheese curds', 'fiddle' inside
        # 'fiddle night') are skipped whenever the longer phrase already claimed
        # an overlapping span of the text.
        if any(
            hit.start() < span[1] and span[0] < hit.end()
            for span in matched_spans
        ):
            continue
        matched_phrases.append(phrase)
        matched_spans.append((hit.start(), hit.end()))

    seen: set[str] = set(existing_item_keys or set())
    items: list[StorefrontItem] = []
    seen_norm: set[str] = set()
    for phrase in matched_phrases:
        key = normalize_item_key(phrase)
        if not key or key in seen or key in seen_norm:
            continue
        seen_norm.add(key)
        seen.add(key)
        items.append(
            StorefrontItem(
                item_key=key,
                display_name=format_item_display_name(phrase, key),
                endorsement_count=1,
                sample_quotes=[text],
            )
        )
    return items


def _pending_shoutout_extraction(
    shoutout: dict[str, Any],
    store: Storefront,
    business_name: str,
    author_name: str,
) -> VoiceRecommendationOutput:
    """Builds a grounded VoiceRecommendationOutput for a pending seed shoutout."""
    matched_items = _extract_keyword_items(shoutout.get("text") or "", store.id)
    items_by_key = {i.item_key: i for i in store.items}
    grounds: list[ExtractedItem] = []
    for item in matched_items:
        existing = items_by_key.get(item.item_key)
        display = existing.display_name if existing else item.display_name
        grounds.append(
            ExtractedItem(
                item_key=item.item_key,
                display_name=display,
                verbatim_quote=shoutout.get("text") or "",
            )
        )

    norm_street, inferred_nbhd = normalize_street_and_neighbourhood(
        store.street, store.neighbourhood
    )
    reasons = [f"✓ Matched name: {business_name}"]
    if store.street:
        reasons.append(f"✓ Street corroborated: {norm_street or store.street}")
    if store.neighbourhood:
        reasons.append(f"✓ Neighbourhood corroborated: {store.neighbourhood}")

    return VoiceRecommendationOutput(
        transcript=shoutout.get("text") or "",
        is_valid_recommendation=True,
        matched_business_id=store.id,
        store_name=business_name,
        category=store.category,
        location=ExtractedLocation(street=store.street, neighbourhood=store.neighbourhood, landmark=store.landmark),
        cluster_match_reasons=reasons,
        endorsed_items=grounds,
        attributes=ExtractedAttributes(),
        highlight_quote=shoutout.get("text") or "",
    )


def seed_if_empty(repo: Any) -> int:
    """
    Seeds the repository from data/seed/ following Section 7.3B rules.
    Returns the number of storefronts seeded (0 when the store is not empty).
    """
    existing_stores = repo.list_storefronts()
    if len(existing_stores) > 0:
        # Rule 1: idempotent guard — never modify a non-empty database.
        return 0

    users_raw = _load_seed_file("users.json")
    businesses_raw = _load_seed_file("businesses.json")
    shoutouts_raw = _load_seed_file("shoutouts.json")
    review_queue_raw = _load_seed_file("review_queue.json")

    # Bulk mode: accumulate everything in memory and persist once at the end
    # instead of writing on every upsert (93 stores + 180 users + 115 shoutouts
    # would otherwise trigger hundreds of disk/HTTP flushes).
    begin_bulk = getattr(repo, "begin_bulk", None)
    end_bulk = getattr(repo, "end_bulk", None)
    if callable(begin_bulk):
        begin_bulk()
    try:
        return _seed_all(repo, users_raw, businesses_raw, shoutouts_raw, review_queue_raw)
    finally:
        if callable(end_bulk):
            end_bulk()


def _seed_all(
    repo: Any,
    users_raw: list[dict[str, Any]],
    businesses_raw: list[dict[str, Any]],
    shoutouts_raw: list[dict[str, Any]],
    review_queue_raw: list[dict[str, Any]],
) -> int:
    """Seeds everything (assumes the repo is empty and bulk-persist is active)."""
    # --- Rule 2: 180 users first (satisfies foreign keys), then 93 businesses ---
    users_by_id = {u["id"]: u for u in users_raw}
    for raw in users_raw:
        profile = (raw.get("profile") or {})
        repo.upsert_user(
            UserProfile(
                id=raw["id"],
                display_name=raw.get("display_name") or raw["id"],
                roles=list(raw.get("roles") or ["resident"]),
                email=raw.get("email"),
                is_demo=bool(raw.get("is_demo")),
                neighbourhood=profile.get("neighbourhood"),
            )
        )

    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    stores_by_id: dict[str, Storefront] = {}

    for b in businesses_raw:
        address = b.get("address") or {}
        geo = b.get("geo") or {}
        claim = b.get("claim") or {}
        claim_status = claim.get("status") or "unclaimed"
        owner_user_id = claim.get("owner_user_id")
        raw_attrs = b.get("attributes") or {}
        diet = (raw_attrs.get("diet") or {})

        street = address.get("street")
        neighbourhood = _seed_neighbourhood_slug(address.get("neighbourhood"))
        norm_street, mapped_nbhd = normalize_street_and_neighbourhood(street, neighbourhood)
        if norm_street is None:
            norm_street = street
        if mapped_nbhd is None:
            mapped_nbhd = neighbourhood
        if mapped_nbhd is None and norm_street:
            # Canonical streets table already covers Fergie streets; keep None
            # only when nothing recognizable remains (never guessed).
            pass

        dietary_options = [
            k.replace("_", "-").lower() for k, v in diet.items() if v in ("yes", "limited")
        ]
        price_level = b.get("price_level")
        vibe_tags = {t.lower(): 1 for t in (b.get("tags") or []) if t.strip()}

        full_address = None
        owner_note = None
        is_verified = claim_status == "verified"
        if is_verified:
            nbhd_human = (mapped_nbhd or "downtown").replace("-", " ").title()
            full_address = f"{street}, {nbhd_human}, Fergie, ON"
            owner_note = (b.get("owner_content") or {}).get("text")

        owner_facts = OwnerClaimedFacts(
            claim_status=claim_status,
            owner_user_id=owner_user_id if is_verified or claim_status == "pending" else None,
            full_address=full_address,
            hours_summary=format_hours_summary(b.get("hours"), b.get("hours_note")),
            phone=b.get("phone"),
            website=b.get("website"),
            owner_note=owner_note,
            owner_last_updated=now_iso if is_verified else None,
        )

        store = Storefront(
            id=b["id"],
            name=b["name"],
            category=b.get("category"),
            subcategory=b.get("subcategory"),
            description=b.get("description"),
            street=norm_street,
            neighbourhood=mapped_nbhd,
            landmark=None,
            lat=float(geo.get("lat") or 0.0),
            lon=float(geo.get("lon") or 0.0),
            endorsement_count=0,
            items=[],
            price_level=price_level,
            price_level_votes={price_level: 1} if price_level else {},
            vibe_tags=vibe_tags,
            dietary_options=dietary_options,
            reviews=[],
            owner_facts=owner_facts,
        )
        store = repo.upsert_storefront(store)
        stores_by_id[store.id] = store

    # --- Rule 3: 115 approved shoutouts -> endorsement_count, items, prepended reviews ---
    for s in shoutouts_raw:
        if s.get("status") != "approved":
            continue
        store = stores_by_id.get(s.get("business_id"))
        if store is None:
            logger.warning("Approved shoutout %s references unknown business %s", s.get("id"), s.get("business_id"))
            continue
        author = users_by_id.get(s.get("author_user_id"))
        author_name = (author or {}).get("display_name") or "Fergie Resident"

        store.endorsement_count += 1

        existing_keys = {i.item_key: i for i in store.items}
        # NOTE: existing keys are NOT passed to the extractor — repeat mentions of
        # the same keyword must reach this loop so the existing item increments
        # (+1) and the new quote is prepended, rather than being filtered as "seen".
        for item in _extract_keyword_items(s.get("text") or "", store.id):
            existing = existing_keys.get(item.item_key)
            if existing:
                existing.endorsement_count += 1
                if s.get("text") and s["text"] not in existing.sample_quotes:
                    existing.sample_quotes = [s["text"]] + existing.sample_quotes[:4]
            else:
                existing_keys[item.item_key] = item
        store.items = sorted(
            existing_keys.values(),
            key=lambda i: (-i.endorsement_count, i.display_name.lower()),
        )

        mentioned_display_names: list[str] = []
        mentioned_seen: set[str] = set()
        for item in store.items:
            if (s.get("text") or "") in item.sample_quotes:
                if item.display_name not in mentioned_seen:
                    mentioned_seen.add(item.display_name)
                    mentioned_display_names.append(item.display_name)

        store.reviews.insert(
            0,
            StorefrontReview(
                id=s["id"],
                author_user_id=s["author_user_id"],
                author_name=author_name,
                highlight_quote=s["text"],
                transcript=s["text"],
                items_mentioned=mentioned_display_names,
                match_reasons=[f"✓ Community shoutout for {store.name}"],
                created_at=normalize_seed_timestamp(s.get("created")),
            ),
        )
        # Keep review order deterministic: newest-created first (this matches the
        # merge engine's prepend semantics for newly approved reviews).
        store.reviews = sorted(
            store.reviews,
            key=lambda r: r.created_at,
            reverse=True,
        )
        store = repo.upsert_storefront(store)
        stores_by_id[store.id] = store

    # --- Rule 4: 11 pending shoutouts + 4 pending claims = 15 pending queue items ---
    pending_shoutouts = [s for s in shoutouts_raw if s.get("status") == "pending"]
    for s in pending_shoutouts:
        store = stores_by_id.get(s.get("business_id"))
        if store is None:
            logger.warning("Pending shoutout %s references unknown business %s", s.get("id"), s.get("business_id"))
            continue
        author = users_by_id.get(s.get("author_user_id"))
        extraction = _pending_shoutout_extraction(s, store, store.name, (author or {}).get("display_name") or "Fergie Resident")
        repo.add_queue_item(
            QueueItem(
                id=f"soq_{s['id']}",
                kind="recommendation",
                status="pending",
                submitted_by=s["author_user_id"],
                submitter_name=(author or {}).get("display_name") or "Fergie Resident",
                target_store_id=store.id,
                target_store_name=store.name,
                payload=extraction.model_dump(),
                decision_reason=None,
                created_at=normalize_seed_timestamp(s.get("created")),
                reviewed_by=None,
                reviewed_at=None,
            )
        )

    # Claim queue targets must exist and start pending.
    pending_claim_ids = [
        r["id"] for r in review_queue_raw
        if r.get("kind") == "claim" and r.get("status") == "pending"
    ]
    for r in review_queue_raw:
        if r.get("kind") != "claim" or r.get("status") != "pending":
            continue
        store = stores_by_id.get(r.get("business_id"))
        if store is None:
            logger.warning("Pending claim %s references unknown business %s", r.get("id"), r.get("business_id"))
            continue
        author = users_by_id.get(r.get("submitted_by"))
        submitter_name = (author or {}).get("display_name") or r.get("submitted_by") or "Fergie Resident"
        repo.add_queue_item(
            QueueItem(
                id=r["id"],
                kind="claim",
                status="pending",
                submitted_by=r["submitted_by"],
                submitter_name=submitter_name,
                target_store_id=store.id,
                target_store_name=store.name,
                payload={"kind": "claim", "claim_note": r.get("details") or ""},
                decision_reason=None,
                created_at=normalize_seed_timestamp(r.get("submitted")),
                reviewed_by=None,
                reviewed_at=None,
            )
        )
        if store.owner_facts.claim_status == "unclaimed":
            store.owner_facts.claim_status = "pending"
            store = repo.upsert_storefront(store)
            stores_by_id[store.id] = store

    logger.info(
        "Seeded %s storefronts, %s users, %s pending queue items.",
        len(stores_by_id),
        len(users_raw),
        len(pending_shoutouts) + len(pending_claim_ids),
    )
    return len(stores_by_id)
