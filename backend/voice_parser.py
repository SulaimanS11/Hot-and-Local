"""Gemini 2.5 Flash multimodal voice parser + deterministic text fallback (Section 7.4)."""
import difflib
import logging
import os
import re
from typing import Any

from dotenv import load_dotenv
from fastapi import HTTPException

from backend.merge_engine import (
    CANONICAL_STREETS,
    NEIGHBOURHOOD_COORDS,
    extract_canonical_street_name,
    format_item_display_name,
    normalize_item_key,
    normalize_street_and_neighbourhood,
    slugify,
)

# Load .env without clobbering explicit test overrides (monkeypatch-friendly).
load_dotenv(override=False)

from backend.schemas import (
    ExtractedAttributes,
    ExtractedItem,
    ExtractedLocation,
    GeminiVoiceSchema,
    Storefront,
    VoiceRecommendationOutput,
)

logger = logging.getLogger("fergie.voice_parser")

MAX_AUDIO_BYTES = 8_000_000

# Blueprint primary model followed by successor revisions (API may retire
# gemini-2.5-flash for new accounts; each candidate reuses the same schema).
GEMINI_MODEL_CANDIDATES: list[str] = [
    "gemini-2.5-flash",
    "gemini-3.8-flash",
]

NEGATIVE_SENTIMENT_RE = re.compile(
    r"\b(terrible|horrible|awful|bad|worst|avoid|disgusting|stale|cold|not good|don't get|do not get)\b",
    re.IGNORECASE,
)

SYSTEM_INSTRUCTION = """You are the voice recommendation parser for the town of Fergie.
Given an audio recording or text transcript of a resident talking about a local business, plus a JSON catalog of existing Fergie businesses:
1. Transcribe the speech verbatim into `transcript` (if text was provided, copy it verbatim).
2. Set `is_valid_recommendation = true` ONLY if the speaker is genuinely recommending or reviewing a local business/shop/service. Set `false` for noise, gibberish, or unrelated talk.
3. Match `matched_business_id` to an existing business `id` from the catalog if the spoken store name (and optional street/location) refers to that business; otherwise set `matched_business_id = null` for a brand-new store discovery.
4. Extract `endorsed_items`: ONLY include products, dishes, drinks, or services that the speaker POSITIVELY praised or recommended. NEVER include items mentioned negatively or complained about (for example, in "the coffee was terrible, get the cookie instead", extract ONLY "cookie", never "coffee").
5. For EVERY item in `endorsed_items`, `verbatim_quote` MUST be an exact character-for-character substring copied directly from `transcript`.
6. Extract `location` (`street`, `neighbourhood`, `landmark`) and `attributes` (`price_level`, `vibe_tags`, `dietary_options`) ONLY when explicitly stated in `transcript`. Never guess or invent missing values—leave them null or []."""

# Deterministic fallback item vocabulary: (regex fragment, canonical display name)
FALLBACK_ITEM_PATTERNS: list[tuple[str, str]] = [
    (r"chocolate chip cookies?", "Cookie"),
    (r"butter tarts?", "Butter Tart"),
    (r"fiddle (?:night|music)", "Fiddle Night"),
    (r"sourdough", "Sourdough"),
    (r"espresso", "Espresso"),
    (r"lattes?", "Latte"),
    (r"coffees?", "Coffee"),
    (r"cookies?", "Cookie"),
    (r"cookie", "Cookie"),
    (r"pies?", "Pie"),
    (r"whisky", "Whisky"),
    (r"tasting flights?", "Tasting Flight"),
    (r"ciders?", "Cider"),
    (r"craft beers?", "Craft Beer"),
    (r"fish and chips", "Fish and Chips"),
    (r"cheese curds?", "Cheese Curds"),
    (r"curds?", "Curds"),
    (r"maple syrup", "Maple Syrup"),
    (r"books?", "Book"),
    (r"haircuts?", "Haircut"),
    (r"flowers?", "Flowers"),
    (r"ice creams?", "Ice Cream"),
    (r"pizzas?", "Pizza"),
    (r"perogies", "Perogies"),
    (r"sausages?", "Sausage"),
    (r"teas?", "Tea"),
    (r"quilts?", "Quilt"),
    (r"bicycles?", "Bicycle"),
    (r"lamps?", "Lamp"),
    (r"naan", "Naan"),
    (r"gifts?", "Gift"),
    (r"pottery", "Pottery"),
    (r"bowls?", "Bowl"),
    (r"sandwiches?", "Sandwich"),
    (r"blt", "BLT"),
    (r"burgers?", "Burger"),
    (r"smoothies?", "Smoothie"),
    (r"brownies?", "Brownie"),
    (r"berries?", "Berry"),
    (r"hummus", "Hummus"),
    (r"veggie burgers?", "Veggie Burger"),
]

_GENERIC_STORE_mentions = {"this place", "this shop", "this store", "here", "they", "it"}


def _split_clauses(transcript: str) -> list[str]:
    """Split transcript into clauses on commas, sentence terminators, and contrastive
    conjunctions, so a negative complaint ("the coffee was terrible") never poisons a
    positive item mentioned after the comma ("get the cookie instead")."""
    parts = re.split(
        r"(?<=[.!?;,])\s+|\b(?:but|instead|however|though)\b",
        transcript,
        flags=re.IGNORECASE,
    )
    return [p.strip() for p in parts if p and p.strip()]


def _slice_containing_clause(transcript: str, needle: str) -> str | None:
    """Return the clause containing `needle` (case-insensitive) from `transcript`."""
    if not needle:
        return None
    for clause in _split_clauses(transcript):
        if needle.casefold() in clause.casefold():
            return clause
    return None


def analyze_submission(
    audio_bytes: bytes | None,
    text: str | None,
    existing_stores: list[Storefront],
    hint_store_id: str | None = None,
    mime_type: str | None = None,
) -> VoiceRecommendationOutput:
    """
    Gemini 2.5 Flash multimodal voice/text parser with strict Pydantic v2
    structured-output enforcement, plus a deterministic text fallback when the
    Gemini key is absent, rate-limited, or the call fails.
    """
    audio = audio_bytes or b""
    text_clean = (text or "").strip()

    if len(audio) > MAX_AUDIO_BYTES:
        raise HTTPException(status_code=413, detail="Audio recording exceeds the 8MB limit.")
    if not audio and not text_clean:
        raise HTTPException(
            status_code=400,
            detail="Provide an audio recording or a text transcript to analyze.",
        )

    gemini_key = (os.environ.get("GEMINI_API_KEY") or "").strip()
    if not gemini_key:
        if text_clean:
            # Web Speech transcript / typed text / demo chip — always works offline.
            return fallback_parse_text(text_clean, existing_stores, hint_store_id)
        raise HTTPException(
            status_code=422,
            detail=(
                "Voice AI key not configured for raw audio. Use Chrome/Edge Web Speech, "
                "type in the transcript box, or click a 1-Tap Demo Chip."
            ),
        )

    clean_mime = (mime_type or "audio/webm").split(";")[0].strip().lower() or "audio/webm"

    try:
        from google import genai
        from google.genai import types

        client = genai.Client(api_key=gemini_key)
        catalog = [
            {"id": s.id, "name": s.name, "street": s.street, "neighbourhood": s.neighbourhood}
            for s in existing_stores
        ]
        contents: list[Any] = []
        if audio:
            contents.append(types.Part.from_bytes(data=audio, mime_type=clean_mime))
        if text_clean:
            contents.append(
                "Text transcript (Web Speech / typed / demo chip): " + text_clean + "\n\nExisting store catalog:\n" + _catalog_text(catalog)
            )
        else:
            contents.append("Existing store catalog:\n" + _catalog_text(catalog))

        # Blueprint model first; fall back to its successor revisions so audio
        # parsing keeps working if the API retires gemini-2.5-flash for an account.
        last_error: Exception | None = None
        for model_id in GEMINI_MODEL_CANDIDATES:
            try:
                response = client.models.generate_content(
                    model=model_id,
                    contents=contents,
                    config=types.GenerateContentConfig(
                        system_instruction=SYSTEM_INSTRUCTION,
                        response_mime_type="application/json",
                        response_schema=GeminiVoiceSchema,
                        temperature=0.0,
                    ),
                )
                raw_output = VoiceRecommendationOutput.model_validate_json(response.text)
                return validate_and_normalize_extraction(raw_output, existing_stores, hint_store_id=hint_store_id)
            except Exception as exc:
                last_error = exc
                logger.warning("Gemini model %s failed (%s); trying next candidate.", model_id, exc)
        raise last_error or RuntimeError("no Gemini model candidates configured")
    except HTTPException:
        raise
    except Exception as exc:
        logger.warning("Gemini parse failed (%s); trying deterministic fallback.", exc)
        if text_clean:
            return fallback_parse_text(text_clean, existing_stores, hint_store_id)
        raise HTTPException(
            status_code=503,
            detail="Voice AI is unavailable right now. Type the recommendation or use a demo chip instead.",
        )


def _catalog_text(catalog: list[dict[str, Any]]) -> str:
    lines = []
    for entry in catalog:
        lines.append(
            f"- id={entry['id']} name={entry['name']} street={entry.get('street') or ''} "
            f"neighbourhood={entry.get('neighbourhood') or ''}"
        )
    return "\n".join(lines)


def validate_and_normalize_extraction(
    raw: VoiceRecommendationOutput,
    existing_stores: list[Storefront],
    hint_store_id: str | None = None,
) -> VoiceRecommendationOutput:
    """
    Python grounding validator + deterministic store resolver.
    1. Store matching: exact id -> exact slug -> fuzzy 0.82 -> prefix/substring (len>=5) -> hint.
    2. Verbatim quote verification per item (literal substring or sliced clause).
    3. Negative-sentiment clause guard (drop items praised in a negative clause).
    4. Authoritative cluster_match_reasons.
    """
    stores_by_id = {s.id: s for s in existing_stores}
    target_store: Storefront | None = None

    if raw.matched_business_id and raw.matched_business_id in stores_by_id:
        target_store = stores_by_id[raw.matched_business_id]

    if target_store is None and raw.store_name.strip():
        cand_slug = slugify(raw.store_name)
        for store in existing_stores:
            if slugify(store.name) == cand_slug:
                target_store = store
                break
        if target_store is None:
            best_ratio = 0.0
            best_store: Storefront | None = None
            for store in existing_stores:
                ratio = difflib.SequenceMatcher(
                    None, store.name.lower(), raw.store_name.strip().lower()
                ).ratio()
                if ratio > best_ratio:
                    best_ratio, best_store = ratio, store
            if best_store is not None and best_ratio >= 0.82:
                target_store = best_store
        if target_store is None and len(cand_slug) >= 5:
            for store in existing_stores:
                if cand_slug in slugify(store.name):
                    target_store = store
                    break

    if target_store is None and hint_store_id and hint_store_id in stores_by_id:
        spoken = raw.store_name.strip().lower()
        hint_store = stores_by_id[hint_store_id]
        if (
            not spoken
            or spoken in _GENERIC_STORE_mentions
            or any(len(w) >= 3 and w in hint_store.name.lower() for w in spoken.split())
        ):
            target_store = hint_store

    if target_store is not None:
        raw.matched_business_id = target_store.id
        raw.store_name = target_store.name
    else:
        raw.matched_business_id = None

    # --- Verbatim quote verification + negative-sentiment guard ---
    norm_street, inferred_nbhd = normalize_street_and_neighbourhood(
        raw.location.street, raw.location.neighbourhood
    )
    kept_items: list[ExtractedItem] = []
    keys_in_store = {i.item_key: i.display_name for i in target_store.items} if target_store else {}
    for item in raw.endorsed_items:
        norm_key = normalize_item_key(item.item_key or item.display_name)
        if not norm_key:
            continue
        quote = item.verbatim_quote.strip()
        if quote and quote.casefold() in raw.transcript.casefold():
            verified_quote = quote
        else:
            display_needle = item.display_name.casefold()
            key_needle = norm_key.replace("-", " ").casefold()
            clause = _slice_containing_clause(raw.transcript, display_needle) or _slice_containing_clause(
                raw.transcript, key_needle
            )
            if clause is None:
                continue
            verified_quote = clause
        if NEGATIVE_SENTIMENT_RE.search(verified_quote):
            continue
        display_name = (
            item.display_name
            if item.display_name
            else keys_in_store.get(norm_key) or norm_key.replace("-", " ").title()
        )
        kept_items.append(
            ExtractedItem(
                item_key=norm_key,
                display_name=display_name,
                verbatim_quote=verified_quote,
            )
        )
    raw.endorsed_items = kept_items
    raw.attributes.vibe_tags = sorted(
        {t.strip().lower() for t in raw.attributes.vibe_tags if t.strip()}
    )
    raw.attributes.dietary_options = [
        d.strip().lower().replace("_", "-") for d in raw.attributes.dietary_options if d and d.strip()
    ]

    # --- Authoritative cluster_match_reasons (Python always constructs these) ---
    if target_store is not None:
        reasons = [f"✓ Store matched: {target_store.name}"]
        t_street_canon = extract_canonical_street_name(target_store.street)
        r_street_canon = extract_canonical_street_name(norm_street)
        if r_street_canon and t_street_canon and r_street_canon == t_street_canon:
            reasons.append(f"✓ Street corroborated: {target_store.street}")
        elif inferred_nbhd and target_store.neighbourhood and inferred_nbhd == target_store.neighbourhood:
            reasons.append(f"✓ Neighbourhood corroborated: {target_store.neighbourhood}")
        matching = [
            keys_in_store[i.item_key]
            for i in raw.endorsed_items
            if i.item_key in keys_in_store
        ]
        if matching:
            unique_matching = list(dict.fromkeys(matching))
            reasons.append(f"✓ Corroborated items: {', '.join(unique_matching)}")
        raw.cluster_match_reasons = reasons
    elif raw.is_valid_recommendation:
        raw.cluster_match_reasons = [f"✦ New store discovery: {raw.store_name}"]
    else:
        # Invalid submissions (gibberish / spam) carry no match reasons.
        raw.cluster_match_reasons = []

    if raw.is_valid_recommendation and not raw.highlight_quote:
        raw.highlight_quote = raw.transcript

    return raw


def fallback_parse_text(
    text: str,
    existing_stores: list[Storefront],
    hint_store_id: str | None = None,
) -> VoiceRecommendationOutput:
    """
    Deterministic offline parser (typed text / Web Speech transcript / demo chips).
    Same store-matching order as validate_and_normalize_extraction, then extracts
    street/neighbourhood via CANONICAL_STREETS, price level via $-symbol count,
    vibe tags and dietary options via keyword scan, and positive item mentions
    (skipping negative-sentiment clauses). Every extraction is grounded to `text`.
    """
    text = (text or "").strip()
    stores_by_id = {s.id: s for s in existing_stores}

    # --- store name extraction ---
    store_name = ""
    target_store: Storefront | None = None
    if hint_store_id and hint_store_id in stores_by_id:
        target_store = stores_by_id[hint_store_id]

    name_pattern = (
        r"(?:at|visited|love|loved|called|stopped by|went to|back to|tried)\s+"
        r"(?:the\s+)?([A-Z][A-Za-z0-9&'’\-\. ]{2,60}?)"
        r"(?=\s+(?:on|in|at|today|this|yesterday|for)\b|[,.;!?]|\s*$)"
    )
    m_name = re.search(name_pattern, text)
    if m_name:
        candidate = m_name.group(1).strip().strip(".,!?;:'\"")
        if re.sub(r"[^A-Za-z0-9]", "", candidate):
            store_name = candidate

    if not store_name:
        # Fall back to matching any existing store name mentioned verbatim,
        # tolerating a dropped leading article ("Thistle & Thorn" vs
        # "The Thistle & Thorn") via both raw and de-articled variants.
        for store in existing_stores:
            variants = [store.name]
            stripped = re.sub(r"^(?:the|a|an)\s+", "", store.name, flags=re.IGNORECASE)
            if stripped != store.name:
                variants.append(stripped)
            for variant in variants:
                if re.search(r"\b" + re.escape(variant) + r"\b", text, flags=re.IGNORECASE):
                    store_name = store.name
                    break
            if store_name:
                break

    extraction_store_name = store_name or (target_store.name if target_store else "")
    raw = VoiceRecommendationOutput(
        transcript=text,
        is_valid_recommendation=False,
        matched_business_id=target_store.id if target_store else None,
        store_name=extraction_store_name,
        location=ExtractedLocation(street=None, neighbourhood=None, landmark=None),
        cluster_match_reasons=[],
        endorsed_items=[],
        attributes=ExtractedAttributes(price_level=None, vibe_tags=[], dietary_options=[]),
        highlight_quote=text,
    )

    if not text:
        return raw

    # --- street / neighbourhood / landmark extraction ---
    street = None
    m_num = re.search(
        r"\b(\d{1,5}[A-Za-z]?)\s+([A-Za-z'’\-\. ]+?)(?=,|\.|;|\s+in\s+|\s+near\b|\s+today\b|\s+this\b|$)",
        text,
    )
    for key, (canonical_name, _nbhd) in CANONICAL_STREETS.items():
        if re.search(r"\b" + re.escape(key) + r"\b", text, flags=re.IGNORECASE):
            if m_num and re.search(re.escape(key), m_num.group(0), flags=re.IGNORECASE):
                street = f"{m_num.group(1)} {canonical_name}"
            else:
                street = canonical_name
            break
    nbhd = None
    for slug in NEIGHBOURHOOD_COORDS:
        human = slug.replace("-", " ")
        if re.search(r"\b" + re.escape(human) + r"\b", text, flags=re.IGNORECASE):
            nbhd = slug
            break
    landmark = None
    m_landmark = re.search(
        r"(?:near|by|beside|across from|next to)\s+(?:the\s+)?([A-Z][A-Za-z'’\-\. ]{2,50})", text
    )
    if m_landmark:
        landmark = m_landmark.group(1).strip()

    # --- category (word hints; never guessed when absent) ---
    category = None
    cat_words = {
        "cafe": "food-drink",
        "café": "food-drink",
        "coffee": "food-drink",
        "bakery": "food-drink",
        "pub": "food-drink",
        "restaurant": "food-drink",
        "bakehouse": "food-drink",
        "salon": "personal-care",
        "barber": "personal-care",
        "plumbing": "home-trades",
        "hardware": "shopping",
        "market": "farms-markets",
    }
    for word, cat in cat_words.items():
        if re.search(r"\b" + re.escape(word) + r"\b", text, flags=re.IGNORECASE):
            category = cat
            break

    # --- price level (explicit $ symbols win over sentiment words) ---
    price_level = None
    pm = re.search(r"\${1,4}(?![\w$])", text)
    if pm:
        price_level = pm.group(0)
    elif re.search(r"\b(?:cheap|affordable)\b", text, flags=re.IGNORECASE):
        price_level = "$"
    elif re.search(r"\b(?:expensive|pricey)\b", text, flags=re.IGNORECASE):
        price_level = "$$$"

    # --- vibe tags & dietary ---
    vibe_tags: set[str] = set()
    for tag in [
        "patio", "cozy", "friendly staff", "live music", "riverside",
        "fast service", "quiet", "sunny",
    ]:
        if re.search(r"\b" + re.escape(tag) + r"\b", text, flags=re.IGNORECASE):
            vibe_tags.add(tag)
    dietary: list[str] = []
    for diet in ["vegan", "vegetarian", "gluten-free", "halal", "kosher", "dairy-free"]:
        if re.search(r"\b" + re.escape(diet) + r"\b", text, flags=re.IGNORECASE):
            dietary.append(diet)

    # --- items (longest phrases first; skip negative clauses; no double-counting) ---
    items: list[ExtractedItem] = []
    seen_keys: set[str] = set()
    claimed_spans: list[tuple[int, int]] = []
    for pattern, display in FALLBACK_ITEM_PATTERNS:
        m_item = re.search(r"\b" + pattern + r"\b", text, flags=re.IGNORECASE)
        if m_item is None:
            continue
        if any(
            m_item.start() < span[1] and span[0] < m_item.end()
            for span in claimed_spans
        ):
            continue
        clause = _slice_containing_clause(text, m_item.group(0)) or text
        if NEGATIVE_SENTIMENT_RE.search(clause):
            continue
        # Key from the canonical DISPLAY name, not the raw match, so descriptive
        # phrases like "chocolate chip cookie" merge under "cookie".
        key = normalize_item_key(display)
        if not key or key in seen_keys:
            continue
        display_name = display
        if target_store is not None:
            for existing in target_store.items:
                if existing.item_key == key:
                    display_name = existing.display_name
                    break
        seen_keys.add(key)
        claimed_spans.append((m_item.start(), m_item.end()))
        items.append(
            ExtractedItem(
                item_key=key,
                display_name=display_name,
                verbatim_quote=clause,
            )
        )

    raw.location = ExtractedLocation(street=street, neighbourhood=nbhd, landmark=landmark)  # type: ignore[arg-type]
    raw.category = category  # type: ignore[assignment]
    raw.attributes = ExtractedAttributes(
        price_level=price_level,  # type: ignore[arg-type]
        vibe_tags=sorted(vibe_tags),
        dietary_options=dietary,
    )
    raw.endorsed_items = items

    # Validity: a genuine recommendation names a store (item or not).
    if extraction_store_name:
        raw.is_valid_recommendation = True

    return validate_and_normalize_extraction(raw, existing_stores, hint_store_id=hint_store_id)
