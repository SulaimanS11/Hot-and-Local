"""Deterministic progressive storefront merge & 2-tier centroid engine (architectures.md Section 7.3)."""
import hashlib
import re
from datetime import datetime, timezone
from backend.schemas import (
    OwnerClaimedFacts,
    Storefront,
    StorefrontItem,
    StorefrontReview,
    VoiceRecommendationOutput,
)

DEFAULT_TOWN_CENTER: tuple[float, float] = (43.7050, -80.3770)

# Fallback coordinates per Fergie neighbourhood when no existing stores exist in that neighbourhood
NEIGHBOURHOOD_COORDS: dict[str, tuple[float, float]] = {
    "downtown": (43.7056, -80.3762),
    "mill-flats": (43.7028, -80.3795),
    "north-ward": (43.7112, -80.3750),
    "bardsley-corners": (43.6965, -80.3880),
    "orchard-hill": (43.7005, -80.3675),
    "rural": (43.7160, -80.3920),
}

CANONICAL_STREETS: dict[str, tuple[str, str]] = {
    "kirk street": ("Kirk Street", "downtown"),
    "highland street": ("Highland Street", "downtown"),
    "market square": ("Market Square", "downtown"),
    "bridge street": ("Bridge Street", "downtown"),
    "queen street": ("Queen Street", "downtown"),
    "mill street": ("Mill Street", "mill-flats"),
    "river road": ("River Road", "mill-flats"),
    "gorge road": ("Gorge Road", "mill-flats"),
    "thistle road": ("Thistle Road", "north-ward"),
    "bannock drive": ("Bannock Drive", "north-ward"),
    "station street": ("Station Street", "north-ward"),
    "county road 18": ("County Road 18", "bardsley-corners"),
    "orchard road": ("Orchard Road", "orchard-hill"),
    "sugarbush lane": ("Sugarbush Lane", "orchard-hill"),
    "sideroad 10": ("Sideroad 10", "rural"),
    "concession 4": ("Concession 4", "rural"),
    "township road 7": ("Township Road 7", "rural"),
    "line 2 north": ("Line 2 North", "rural"),
}

INVARIANT_ITEM_WORDS: set[str] = {
    "hummus", "tapas", "citrus", "asparagus", "couscous", "molasses",
    "tiramisu", "cannoli", "panini", "sushi", "ramen", "pho", "cheese",
    "oats", "grits", "glass", "espresso", "swiss", "guinness", "haggis",
    "chips", "fries", "curds", "perogies", "nachos", "wings", "noodles",
    "taxes", "clothes", "series", "species",
}

IE_SINGULAR_EXCEPTIONS: set[str] = {
    "cookies", "brownies", "smoothies", "pies", "veggies",
    "pasties", "bries", "calories", "toasties", "shorties",
}

ITEM_KEY_ALIASES: dict[str, str] = {
    # Adjective-phrase menu descriptions collapse to the item they describe,
    # so "chocolate chip cookie" merges with "cookie" (one item, one count).
    "chocolate-chip-cookie": "cookie",
    "chocolate-chip-cookies": "cookie",
}


def slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug or f"store-{int(datetime.now(timezone.utc).timestamp())}"


def deterministic_coord_offset(store_slug: str) -> tuple[float, float]:
    """Cross-process deterministic lat/lon offset using SHA-256 (independent of PYTHONHASHSEED)."""
    digest = hashlib.sha256(store_slug.encode("utf-8")).digest()
    lat_bucket = (int.from_bytes(digest[:2], "big") % 100) - 50
    lon_bucket = (int.from_bytes(digest[2:4], "big") % 100) - 50
    return round(lat_bucket * 0.00008, 5), round(lon_bucket * 0.00008, 5)


def extract_canonical_street_name(street: str | None) -> str | None:
    """Strips house numbers so '24 Queen Street' and '42 Queen Street' both match 'queen street'."""
    if not street:
        return None
    norm_s, _ = normalize_street_and_neighbourhood(street, None)
    if not norm_s:
        return None
    return re.sub(r"^\d+[a-zA-Z]?\s+", "", norm_s).strip().lower() or None


def resolve_store_coordinates(
    store_slug: str,
    street: str | None,
    neighbourhood: str | None,
    all_stores: list[Storefront] | None = None,
    town_center: tuple[float, float] = DEFAULT_TOWN_CENTER,
) -> tuple[float, float]:
    """
    2-Tier Offline Centroid Placement (No Nominatim / External Geocoding):
    - Tier 1 (Existing Street Centroid): Average (lat, lon) of existing stores on the same canonical street.
    - Tier 2 (Neighbourhood / Town Centroid): Average (lat, lon) of existing stores in the same neighbourhood,
      falling back to NEIGHBOURHOOD_COORDS[neighbourhood] or town_center.
    Always adds a tiny deterministic SHA-256 offset so pins never stack identically.
    """
    stores = [s for s in (all_stores or []) if s.id != store_slug]
    d_lat, d_lon = deterministic_coord_offset(store_slug)

    target_street = extract_canonical_street_name(street)
    if target_street:
        street_matches = [
            s for s in stores if extract_canonical_street_name(s.street) == target_street
        ]
        if street_matches:
            avg_lat = sum(s.lat for s in street_matches) / len(street_matches)
            avg_lon = sum(s.lon for s in street_matches) / len(street_matches)
            return round(avg_lat + d_lat, 5), round(avg_lon + d_lon, 5)

    if neighbourhood:
        nbhd_matches = [s for s in stores if s.neighbourhood == neighbourhood]
        if nbhd_matches:
            avg_lat = sum(s.lat for s in nbhd_matches) / len(nbhd_matches)
            avg_lon = sum(s.lon for s in nbhd_matches) / len(nbhd_matches)
            return round(avg_lat + d_lat, 5), round(avg_lon + d_lon, 5)
        if neighbourhood in NEIGHBOURHOOD_COORDS:
            base_lat, base_lon = NEIGHBOURHOOD_COORDS[neighbourhood]
            return round(base_lat + d_lat, 5), round(base_lon + d_lon, 5)

    return round(town_center[0] + d_lat, 5), round(town_center[1] + d_lon, 5)


def normalize_street_and_neighbourhood(
    raw_street: str | None,
    raw_nbhd: str | None,
) -> tuple[str | None, str | None]:
    """
    Normalizes street variations like '24 Queen St., Downtown, Fergie, ON' -> ('24 Queen Street', 'downtown')
    or 'Queen St' -> ('Queen Street', 'downtown').
    - Strips trailing comma-separated neighbourhood/town/province segments from store.street.
    - Uses lookbehind (?<=\\w\\s) before St./Rd./Sq./Dr./Ln. so 'St. Andrew's' is never turned into 'Street Andrew's'.
    - Uses exact word-boundary matching against CANONICAL_STREETS (never substring `street_only in key`).
    - Never invents a neighbourhood if neither street nor neighbourhood is recognized.
    """
    nbhd = raw_nbhd.strip().lower() if raw_nbhd and raw_nbhd.strip() else None
    if not raw_street or not raw_street.strip():
        return None, nbhd

    parts = [p.strip() for p in raw_street.split(",") if p.strip()]
    street_part = parts[0] if parts else raw_street.strip()

    if not nbhd and len(parts) > 1:
        for extra_part in parts[1:]:
            cand_nbhd = extra_part.lower().replace(" ", "-")
            if cand_nbhd in NEIGHBOURHOOD_COORDS:
                nbhd = cand_nbhd
                break

    expanded = re.sub(r"(?<=\w\s)\bst\.?(?=$|[\s,])", "Street", street_part, flags=re.IGNORECASE)
    expanded = re.sub(r"(?<=\w\s)\brd\.?(?=$|[\s,])", "Road", expanded, flags=re.IGNORECASE)
    expanded = re.sub(r"(?<=\w\s)\bsq\.?(?=$|[\s,])", "Square", expanded, flags=re.IGNORECASE)
    expanded = re.sub(r"(?<=\w\s)\bdr\.?(?=$|[\s,])", "Drive", expanded, flags=re.IGNORECASE)
    expanded = re.sub(r"(?<=\w\s)\bln\.?(?=$|[\s,])", "Lane", expanded, flags=re.IGNORECASE)

    street_only = re.sub(r"^\d+[a-zA-Z]?\s+", "", expanded).strip().lower()
    for key, (canonical_name, inferred_nbhd) in CANONICAL_STREETS.items():
        if re.search(r"\b" + re.escape(key) + r"\b", street_only):
            number_match = re.match(r"^(\d+[a-zA-Z]?)\s+", expanded)
            final_street = f"{number_match.group(1)} {canonical_name}" if number_match else canonical_name
            return final_street, nbhd or inferred_nbhd

    return expanded, nbhd


def _singularize_word(word: str) -> str:
    if not word or word in INVARIANT_ITEM_WORDS or len(word) <= 2:
        return word
    if word in IE_SINGULAR_EXCEPTIONS:
        return word[:-1]
    if word.endswith("ies") and len(word) > 4:
        return word[:-3] + "y"
    if word.endswith(("ches", "shes", "xes", "zes", "sses", "oes")) and len(word) > 4:
        return word[:-2]
    if word.endswith("s") and not word.endswith(("ss", "us", "is")):
        return word[:-1]
    return word


def normalize_item_key(raw_key: str) -> str:
    tokens = [t for t in re.split(r"[^a-z0-9]+", raw_key.lower().strip()) if t]
    if not tokens:
        return ""
    tokens[-1] = _singularize_word(tokens[-1])
    key = "-".join(tokens)
    return ITEM_KEY_ALIASES.get(key, key)


def format_item_display_name(raw_display: str, norm_key: str) -> str:
    """
    Preserves intentional casing, acronyms, and symbols (e.g. 'BLT', 'Mac & Cheese', 'Fish and Chips')
    while singularizing simple plural words (e.g. 'cookies' -> 'Cookie', 'butter tarts' -> 'Butter Tart').
    """
    cleaned = raw_display.strip()
    if not cleaned:
        return norm_key.replace("-", " ").title()
    if any(ch in cleaned for ch in ("&", "/", "+")) or any(
        tok.isupper() and len(tok) >= 2 for tok in cleaned.split()
    ):
        return cleaned
    words = cleaned.split()
    last_lower = re.sub(r"[^a-z0-9]", "", words[-1].lower())
    singular_last = _singularize_word(last_lower)
    if singular_last != last_lower:
        words[-1] = singular_last.capitalize()
    return " ".join(w if w.lower() in {"and", "or", "of", "on", "in", "with"} and i > 0 else w.capitalize() for i, w in enumerate(words))


def apply_approved_recommendation(
    existing_store: Storefront | None,
    extraction: VoiceRecommendationOutput,
    author_user_id: str,
    author_name: str,
    review_id: str,
    all_stores: list[Storefront] | None = None,
) -> Storefront:
    """
    Deterministically merges an approved VoiceRecommendationOutput into an existing
    Storefront (or initializes a new Storefront from the default schema if None).
    - Fill-once for category, street, neighbourhood, and landmark.
    - Majority vote-counting (price_level_votes) for price_level.
    - 2-tier centroid coordinate resolution for new or newly located stores.
    """
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    norm_street, inferred_nbhd = normalize_street_and_neighbourhood(
        extraction.location.street,
        extraction.location.neighbourhood,
    )
    is_new_store = existing_store is None

    if is_new_store:
        store_slug = slugify(extraction.store_name)
        lat, lon = resolve_store_coordinates(
            store_slug=store_slug,
            street=norm_street,
            neighbourhood=inferred_nbhd,
            all_stores=all_stores,
        )

        store = Storefront(
            id=store_slug,
            name=extraction.store_name.strip(),
            category=extraction.category,
            street=norm_street,
            neighbourhood=inferred_nbhd,
            landmark=extraction.location.landmark,
            lat=lat,
            lon=lon,
            endorsement_count=0,
            items=[],
            price_level=None,
            price_level_votes={},
            vibe_tags={},
            dietary_options=[],
            reviews=[],
            owner_facts=OwnerClaimedFacts(),
        )
    else:
        store = existing_store.model_copy(deep=True)
        was_unlocated = (
            store.street is None
            and store.neighbourhood is None
            and store.owner_facts.full_address is None
        )

        if store.street is None and norm_street:
            store.street = norm_street
        if store.neighbourhood is None and inferred_nbhd:
            store.neighbourhood = inferred_nbhd
        if store.landmark is None and extraction.location.landmark:
            store.landmark = extraction.location.landmark

        # Snap coordinates once when a previously unlocated store receives its first street or neighbourhood
        if was_unlocated and (store.street is not None or store.neighbourhood is not None):
            store.lat, store.lon = resolve_store_coordinates(
                store_slug=store.id,
                street=store.street,
                neighbourhood=store.neighbourhood,
                all_stores=all_stores,
            )

    # 1. Increment general store endorsement count (+1) -> grows map cluster
    store.endorsement_count += 1

    # 2. Fill-once for category; Majority vote-counting for price_level
    if store.category is None and extraction.category is not None:
        store.category = extraction.category

    if extraction.attributes.price_level is not None:
        lvl = extraction.attributes.price_level
        store.price_level_votes[lvl] = store.price_level_votes.get(lvl, 0) + 1
        # Select majority winner (ties favor current price_level if present)
        store.price_level = max(
            store.price_level_votes.keys(),
            key=lambda k: (store.price_level_votes[k], 1 if k == store.price_level else 0),
        )

    # 3. Increment or insert endorsed items (+1 per unique item mentioned in this review)
    items_by_key: dict[str, StorefrontItem] = {item.item_key: item for item in store.items}
    mentioned_display_names: list[str] = []
    seen_keys_in_review: set[str] = set()

    for ext_item in extraction.endorsed_items:
        norm_key = normalize_item_key(ext_item.item_key or ext_item.display_name)
        if not norm_key or norm_key in seen_keys_in_review:
            continue
        seen_keys_in_review.add(norm_key)

        quote = ext_item.verbatim_quote.strip()
        if norm_key in items_by_key:
            existing_item = items_by_key[norm_key]
            existing_item.endorsement_count += 1
            if quote and quote not in existing_item.sample_quotes:
                existing_item.sample_quotes = [quote] + existing_item.sample_quotes[:4]
            mentioned_display_names.append(existing_item.display_name)
        else:
            display = format_item_display_name(ext_item.display_name, norm_key)
            new_item = StorefrontItem(
                item_key=norm_key,
                display_name=display,
                endorsement_count=1,
                sample_quotes=[quote] if quote else [],
            )
            items_by_key[norm_key] = new_item
            mentioned_display_names.append(display)

    store.items = sorted(
        items_by_key.values(),
        key=lambda x: (-x.endorsement_count, x.display_name.lower()),
    )

    # 4. Merge progressive crowd attributes (deduplicated per review)
    seen_vibes: set[str] = {
        tag.strip().lower() for tag in extraction.attributes.vibe_tags if tag.strip()
    }
    for clean_tag in sorted(seen_vibes):
        store.vibe_tags[clean_tag] = store.vibe_tags.get(clean_tag, 0) + 1

    existing_dietary = {d.lower() for d in store.dietary_options}
    for diet in extraction.attributes.dietary_options:
        clean_diet = diet.strip().lower()
        if clean_diet and clean_diet not in existing_dietary:
            store.dietary_options.append(clean_diet)
            existing_dietary.add(clean_diet)

    # 5. Build accurate match_reasons and prepend community review record
    default_reason = (
        [f"✦ New store discovered: {store.name}"]
        if is_new_store
        else [f"✓ Merged into existing cluster: {store.name}"]
    )
    reasons = extraction.cluster_match_reasons if not is_new_store and extraction.cluster_match_reasons else default_reason

    new_review = StorefrontReview(
        id=review_id,
        author_user_id=author_user_id,
        author_name=author_name,
        highlight_quote=extraction.highlight_quote or extraction.transcript,
        transcript=extraction.transcript,
        items_mentioned=mentioned_display_names,
        match_reasons=reasons,
        created_at=now_iso,
    )
    store.reviews = [new_review] + store.reviews

    return store
