"""Enforced Pydantic v2 schemas for the Fergie portal (architectures.md Section 7.1)."""
import copy
import re
from typing import Any, Literal
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


NeighbourhoodSlug = Literal[
    "downtown",
    "mill-flats",
    "north-ward",
    "bardsley-corners",
    "orchard-hill",
    "rural",
]

StoreCategory = Literal[
    "food-drink",
    "shopping",
    "home-trades",
    "health",
    "personal-care",
    "professional",
    "arts-culture",
    "farms-markets",
    "lodging-tourism",
    "auto-transport",
    "community",
    "pets",
    "other",
]

PriceLevel = Literal["$", "$$", "$$$", "$$$$"]


# ============================================================
# 1. PARSER OUTPUT SCHEMA
#    - GeminiVoiceSchema (without extra="forbid") is passed to
#      google-genai's response_schema=... so the SDK converts it
#      natively without additionalProperties: false errors.
#    - VoiceRecommendationOutput (with extra="forbid" and conditional
#      non-blank validation when is_valid_recommendation=True) validates
#      the returned JSON in Python.
# ============================================================

class GeminiExtractedItem(BaseModel):
    item_key: str = Field(
        description="Normalized singular lowercase key using hyphens for spaces, e.g. 'coffee', 'cookie', 'butter-tart'",
    )
    display_name: str = Field(
        description="Clean display name, e.g. 'Coffee', 'Cookie', 'Butter Tart'",
    )
    verbatim_quote: str = Field(
        description="Exact verbatim substring from the transcript proving this item was positively mentioned",
    )


class GeminiExtractedLocation(BaseModel):
    street: str | None = Field(
        default=None,
        description="Street name if mentioned, e.g. 'Queen Street', 'Market Square', 'Mill Street'",
    )
    neighbourhood: NeighbourhoodSlug | None = Field(
        default=None,
        description="Fergie neighbourhood slug if explicitly mentioned",
    )
    landmark: str | None = Field(
        default=None,
        description="Nearby landmark if mentioned, e.g. 'near Clock Tower', 'by the river'",
    )


class GeminiExtractedAttributes(BaseModel):
    price_level: PriceLevel | None = None
    vibe_tags: list[str] = Field(
        default_factory=list,
        description="Short lowercase attribute tags mentioned in speech, e.g. ['patio', 'cozy', 'friendly staff']",
    )
    dietary_options: list[str] = Field(
        default_factory=list,
        description="Dietary tags explicitly mentioned, e.g. ['vegan', 'gluten-free', 'vegetarian', 'halal']",
    )


class GeminiVoiceSchema(BaseModel):
    transcript: str = Field(
        default="",
        description="Complete verbatim transcript of what the user said",
    )
    is_valid_recommendation: bool = Field(
        description="True if this is a genuine store/item recommendation; False if gibberish, spam, or empty"
    )
    matched_business_id: str | None = Field(
        default=None,
        description="Exact id of an existing store from the provided catalog if matched, otherwise None",
    )
    store_name: str = Field(
        default="",
        description="Name of the store being recommended (empty string if is_valid_recommendation is False)",
    )
    category: StoreCategory | None = None
    location: GeminiExtractedLocation = Field(default_factory=GeminiExtractedLocation)
    cluster_match_reasons: list[str] = Field(
        default_factory=list,
        description="Human-readable reasons why this matched an existing store cluster or discovered a new one",
    )
    endorsed_items: list[GeminiExtractedItem] = Field(default_factory=list)
    attributes: GeminiExtractedAttributes = Field(default_factory=GeminiExtractedAttributes)
    highlight_quote: str = Field(
        default="",
        description="Short 1-sentence excerpt from the transcript capturing the endorsement",
    )


class ExtractedItem(GeminiExtractedItem):
    model_config = ConfigDict(extra="forbid")
    item_key: str = Field(min_length=1)
    display_name: str = Field(min_length=1)
    verbatim_quote: str = Field(min_length=1)


class ExtractedLocation(GeminiExtractedLocation):
    model_config = ConfigDict(extra="forbid")


class ExtractedAttributes(GeminiExtractedAttributes):
    model_config = ConfigDict(extra="forbid")


class VoiceRecommendationOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    transcript: str = Field(default="")
    is_valid_recommendation: bool
    matched_business_id: str | None = None
    store_name: str = Field(default="")
    category: StoreCategory | None = None
    location: ExtractedLocation = Field(default_factory=ExtractedLocation)
    cluster_match_reasons: list[str] = Field(default_factory=list)
    endorsed_items: list[ExtractedItem] = Field(default_factory=list)
    attributes: ExtractedAttributes = Field(default_factory=ExtractedAttributes)
    highlight_quote: str = Field(default="")

    @model_validator(mode="after")
    def check_required_when_valid(self) -> "VoiceRecommendationOutput":
        self.transcript = self.transcript.strip()
        self.store_name = self.store_name.strip()
        self.highlight_quote = self.highlight_quote.strip()
        if self.is_valid_recommendation:
            if not self.transcript:
                raise ValueError("transcript must not be blank when is_valid_recommendation=True")
            if not self.store_name:
                raise ValueError("store_name must not be blank when is_valid_recommendation=True")
            if not self.highlight_quote:
                self.highlight_quote = self.transcript
        return self


# ============================================================
# 2. DEFAULT PROGRESSIVE STOREFRONT SCHEMA
# ============================================================

class StorefrontItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    item_key: str
    display_name: str
    endorsement_count: int = Field(default=1, ge=1)
    sample_quotes: list[str] = Field(default_factory=list)


class StorefrontReview(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    author_user_id: str
    author_name: str
    highlight_quote: str
    transcript: str
    items_mentioned: list[str] = Field(default_factory=list)
    match_reasons: list[str] = Field(default_factory=list)
    created_at: str


class OwnerClaimedFacts(BaseModel):
    model_config = ConfigDict(extra="forbid")
    claim_status: Literal["unclaimed", "pending", "verified"] = "unclaimed"
    owner_user_id: str | None = None
    full_address: str | None = None
    hours_summary: str | None = None
    phone: str | None = None
    website: str | None = None
    owner_note: str | None = None
    owner_last_updated: str | None = None


class Storefront(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # Core Identity & Map Cluster
    id: str
    name: str
    category: str | None = None
    subcategory: str | None = None
    description: str | None = None
    street: str | None = None
    neighbourhood: str | None = None
    landmark: str | None = None
    lat: float
    lon: float
    endorsement_count: int = Field(default=0, ge=0)

    # Community-Built Menu / Endorsed Items (Hidden in UI when empty)
    items: list[StorefrontItem] = Field(default_factory=list)

    # Progressive Crowd Attributes (Each hidden in UI when None / empty)
    price_level: PriceLevel | None = None
    price_level_votes: dict[str, int] = Field(default_factory=dict)
    vibe_tags: dict[str, int] = Field(default_factory=dict)
    dietary_options: list[str] = Field(default_factory=list)

    # Approved Community Voice Testimonies (Hidden in UI when empty)
    reviews: list[StorefrontReview] = Field(default_factory=list)

    # Verified Business Owner Facts (Editable by the store's verified owner or admin)
    owner_facts: OwnerClaimedFacts = Field(default_factory=OwnerClaimedFacts)


# ============================================================
# 3. API REQUEST / RESPONSE PAYLOADS (All with extra="forbid")
# ============================================================

class DemoLoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    user_id: str = Field(min_length=1)


class RecommendationSubmitRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    extraction: VoiceRecommendationOutput
    hint_store_id: str | None = None


class ClaimBusinessRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    note: str = Field(
        default="I am the owner of this business in Fergie.",
        min_length=1,
        max_length=500,
    )


class OwnerFactsUpdateRequest(BaseModel):
    """
    Strictly forbids extra keys (items, reviews, endorsement_count, etc.).
    Use model_dump(exclude_unset=True) when applying partial updates so omitted
    fields are preserved.
    """
    model_config = ConfigDict(extra="forbid")
    full_address: str | None = Field(default=None, max_length=300)
    hours_summary: str | None = Field(default=None, max_length=300)
    phone: str | None = Field(default=None, max_length=60)
    website: str | None = Field(default=None, max_length=300)
    owner_note: str | None = Field(default=None, max_length=600)

    @field_validator("website")
    @classmethod
    def validate_http_url(cls, v: str | None) -> str | None:
        if v is None or v.strip() == "":
            return None
        cleaned = v.strip()
        if not re.match(r"^https?://[^\s/$.?#].[^\s]*$", cleaned, re.IGNORECASE):
            raise ValueError("Website must be a valid http:// or https:// URL")
        return cleaned


class QueueDecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: Literal["approved", "rejected"]
    reason: str | None = Field(default=None, max_length=500)


class QueueItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    kind: Literal["recommendation", "claim"]
    status: Literal["pending", "approved", "rejected"]
    submitted_by: str
    submitter_name: str
    target_store_id: str | None = None
    target_store_name: str
    payload: dict[str, Any]
    decision_reason: str | None = None
    created_at: str
    reviewed_by: str | None = None
    reviewed_at: str | None = None


class UserProfile(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    display_name: str
    roles: list[str]
    email: str | None = None
    is_demo: bool = False
    neighbourhood: str | None = None


class CategoryInfo(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    name: str


class TownInfo(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    province: str
    country: str
    nickname: str
    summary: str
    map_center: dict[str, float]
    default_zoom: int = 15
    neighbourhoods: list[dict[str, Any]]


class BootstrapResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    current_user: UserProfile
    demo_users: list[UserProfile]
    storefronts: list[Storefront]
    pending_queue_count: int
    categories: list[CategoryInfo]
    town: TownInfo


class RecommendationSubmitResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ok: bool = True
    queue_item: QueueItem
    pending_queue_count: int


class ClaimResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ok: bool = True
    queue_item: QueueItem
    storefront: Storefront
    pending_queue_count: int


class OwnerFactsResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ok: bool = True
    storefront: Storefront


class QueueListResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ok: bool = True
    items: list[QueueItem]
    pending_count: int


class QueueDecisionResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ok: bool = True
    queue_item: QueueItem
    storefront: Storefront | None = None
    pending_queue_count: int


# ============================================================
# 4. GEMINI SCHEMA EXPORT HELPER
# ============================================================

def clean_schema_for_gemini() -> dict[str, Any]:
    """
    Returns a JSON-schema-style dict for GeminiVoiceSchema minus any
    `additionalProperties` keys, because google-genai's OpenAPI subset
    parser rejects additionalProperties while accepting everything else.
    Server-side validation still uses VoiceRecommendationOutput with
    ConfigDict(extra="forbid").
    """
    schema = GeminiVoiceSchema.model_json_schema()
    cleaned = copy.deepcopy(schema)
    return cleaned
