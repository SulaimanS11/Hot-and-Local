"""FastAPI backend: server-side RBAC, 9 endpoints, OpenGraph share route, static mount (Section 7.5)."""
import html
import json
import logging
import os
import re
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

import httpx
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from backend.database import (
    DatabaseRepo,
    LocalJsonRepo,
    QueueConflictError,
    create_repo,
)
from backend.merge_engine import (
    apply_approved_recommendation,
    extract_canonical_street_name,
    normalize_street_and_neighbourhood,
    resolve_store_coordinates,
    slugify,
)
from backend.schemas import (
    BootstrapResponse,
    ClaimBusinessRequest,
    ClaimResponse,
    CategoryInfo,
    DemoLoginRequest,
    OwnerFactsResponse,
    OwnerFactsUpdateRequest,
    QueueDecisionRequest,
    QueueDecisionResponse,
    QueueItem,
    QueueListResponse,
    RecommendationSubmitRequest,
    RecommendationSubmitResponse,
    Storefront,
    TownInfo,
    UserProfile,
    VoiceRecommendationOutput,
)
from backend.seed_loader import seed_if_empty
from backend.voice_parser import analyze_submission, validate_and_normalize_extraction

# Load .env without clobbering explicit test overrides.
load_dotenv(override=False)

logger = logging.getLogger("fergie.main")

PROJECT_ROOT = Path(__file__).resolve().parent.parent
FRONTEND_DIR = PROJECT_ROOT / "frontend"

DEFAULT_REPO_JSON_PATH = "build/runtime_state.json"

DEMO_USER_IDS = ["visitor", "u_demo_resident", "u_demo_owner", "u_demo_admin"]


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _visitor_profile() -> UserProfile:
    return UserProfile(
        id="visitor",
        display_name="Visitor (No Account)",
        roles=["visitor"],
        is_demo=True,
    )


def _resolve_current_user(request: Request, repo: DatabaseRepo) -> UserProfile:
    """
    Auth precedence (Section 7.5):
    1. X-Demo-User-Id header first.
    2. fergie_user_id cookie second.
    3. Default visitor profile.
    """
    user_id = (request.headers.get("X-Demo-User-Id") or "").strip()
    if not user_id:
        user_id = (request.cookies.get("fergie_user_id") or "").strip()
    if not user_id or user_id == "visitor":
        return _visitor_profile()
    user = repo.get_user(user_id)
    if user is None:
        return _visitor_profile()
    return user


def _require_signed_in(user: UserProfile) -> UserProfile:
    """401 for visitors on resident/owner/admin endpoints."""
    if user.id == "visitor" or "visitor" in (user.roles or []):
        raise HTTPException(
            status_code=401,
            detail="Sign in as a demo resident, business owner, or admin to do that.",
        )
    return user


def _require_admin(user: UserProfile) -> UserProfile:
    """401 for visitors, 403 for signed-in non-admins."""
    _require_signed_in(user)
    if "admin" not in (user.roles or []):
        raise HTTPException(status_code=403, detail="Admin role required.")
    return user


def _queue_item_from_request(
    *,
    queue_id: str,
    kind: str,
    submitted_by: str,
    submitter_name: str,
    target_store_id: str | None,
    target_store_name: str,
    payload: dict,
    created_at: str | None = None,
) -> QueueItem:
    return QueueItem(
        id=queue_id,
        kind=kind,  # type: ignore[arg-type]
        status="pending",
        submitted_by=submitted_by,
        submitter_name=submitter_name,
        target_store_id=target_store_id,
        target_store_name=target_store_name,
        payload=payload,
        decision_reason=None,
        created_at=created_at or _utc_now_iso(),
        reviewed_by=None,
        reviewed_at=None,
    )


def _sorted_storefronts(repo: DatabaseRepo) -> list[Storefront]:
    stores = repo.list_storefronts()
    return sorted(stores, key=lambda s: (-s.endorsement_count, s.name.lower()))


def _og_share_html(store: Storefront, town_name: str = "Fergie") -> str:
    """Complete HTML document with OpenGraph meta tags, schema.org/LocalBusiness
    JSON-LD (EndorseAction), readable fallback card, and JS hash redirect."""
    esc = html.escape
    name = esc(store.name)
    description = esc(
        store.description
        or (
            f"{store.endorsement_count} community endorsement(s) for {store.name} in {town_name}."
        )
    )
    address = esc(store.owner_facts.full_address or "Fergie, Ontario")
    phone = esc(store.owner_facts.phone or "")
    hours = esc(store.owner_facts.hours_summary or "")
    website = esc(store.owner_facts.website or "")
    items = [i.display_name for i in store.items[:5]]
    items_text = esc(", ".join(items)) if items else ""
    street = esc(store.street or "")
    neighbourhood = esc(store.neighbourhood or "")

    json_ld = {
        "@context": "https://schema.org",
        "@type": "LocalBusiness",
        "name": store.name,
        "address": store.owner_facts.full_address
        or ", ".join(filter(None, [store.street, store.neighbourhood, "Fergie, ON"])),
        "telephone": store.owner_facts.phone or None,
        "openingHours": store.owner_facts.hours_summary or None,
        "url": store.owner_facts.website or None,
        "interactionStatistic": {
            "@type": "InteractionCounter",
            "interactionType": "https://schema.org/EndorseAction",
            "userInteractionCount": store.endorsement_count,
        },
    }
    json_ld_text = json.dumps(json_ld, ensure_ascii=False).replace("</script>", "<\\/script>")

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{name} — {esc(town_name)} Storefront</title>
<meta property="og:title" content="{name} — {esc(town_name)} Storefront">
<meta property="og:description" content="{description}">
<meta property="og:type" content="business.business">
<meta property="og:url" content="/stores/{esc(store.id)}">
<meta name="twitter:card" content="summary">
<meta name="description" content="{description}">
<script type="application/ld+json">{json_ld_text}</script>
<style>
body{{font-family:Georgia,'Times New Roman',serif;margin:0;padding:2rem;background:#f7f3ea;color:#2a2a2a}}
.card{{max-width:34rem;margin:0 auto;background:#fffdf8;border:1px solid #d8cfb8;border-radius:12px;padding:1.6rem}}
h1{{font-size:1.5rem;margin:0 0 .3rem}}
.meta{{color:#7a705b;font-size:.95rem;margin:.15rem 0}}
.badge{{display:inline-block;background:#5b7a3f;color:#fff;border-radius:999px;padding:.2rem .7rem;font-size:.85rem;margin-top:.6rem}}
.items{{margin-top:.9rem;font-size:.95rem}}
a{{color:#3f5d2a}}
</style>
</head>
<body>
<div class="card">
<h1>{name}</h1>
{f'<p class="meta">📍 {address}</p>' if address else ''}
{f'<p class="meta">🕒 {hours}</p>' if hours else ''}
{f'<p class="meta">📞 {phone}</p>' if phone else ''}
{f'<p class="meta">🌐 <a href="{website}">{website}</a></p>' if website else ''}
{f'<p class="meta">🏙️ {street} · {neighbourhood}</p>' if street and neighbourhood else (f'<p class="meta">🏙️ {street or neighbourhood}</p>' if street or neighbourhood else '')}
<span class="badge">✦ {store.endorsement_count} Community Endorsements</span>
{f'<p class="items">Popular items: {items_text}</p>' if items_text else ''}
{f'<p class="items">{description}</p>' if not store.description else ''}
</div>
<script>window.location.replace("/#store=" + encodeURIComponent({json.dumps(store.id)}));</script>
</body>
</html>"""


def create_app(repo: DatabaseRepo | None = None) -> FastAPI:
    """
    App factory. `repo=None` initializes the default repository (Supabase when
    configured & reachable, else atomic local JSON) and seeds it on startup via
    lifespan. Tests inject an isolated LocalJsonRepo directly.
    """

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if repo is None:
            default_repo = create_repo()
            seed_if_empty(default_repo)
            app.state.repo = default_repo
        else:
            seed_if_empty(repo)
            app.state.repo = repo
        async with httpx.AsyncClient(timeout=10.0) as tile_client:
            app.state.tile_client = tile_client
            yield

    app = FastAPI(title="Fergie Community Storefront Portal", lifespan=lifespan)

    def get_repo() -> DatabaseRepo:
        current = getattr(app.state, "repo", None)
        if current is None:
            # TestClient enters lifespan; still guard direct calls.
            fallback = LocalJsonRepo(DEFAULT_REPO_JSON_PATH)
            seed_if_empty(fallback)
            app.state.repo = fallback
            return fallback
        return current

    # ------------------------------------------------------------------
    # Pre-validation RBAC guard: FastAPI body-parses before handler code, so
    # these routes must reject visitors at the middleware level (401) even
    # when the request body is malformed (spec: 401 if visitor).
    # ------------------------------------------------------------------
    SIGNED_IN_ONLY_PATHS = {
        ("POST", "/api/voice/analyze"),
        ("POST", "/api/recommendations"),
    }
    SIGNED_IN_ONLY_PREFIXES = (
        ("/api/stores/", "/claim"),
        ("/api/stores/", "/owner-facts"),
    )

    @app.middleware("http")
    async def enforce_auth_before_body(request: Request, call_next):
        path = request.url.path
        method = request.method
        needs_auth = (method, path) in SIGNED_IN_ONLY_PATHS or any(
            path.startswith(prefix) and path.endswith(suffix)
            for prefix, suffix in SIGNED_IN_ONLY_PREFIXES
        )
        if needs_auth:
            repo_now = getattr(app.state, "repo", None)
            user_now = _resolve_current_user(request, repo_now) if repo_now else _visitor_profile()
            if user_now.id == "visitor" or "visitor" in (user_now.roles or []):
                return JSONResponse(
                    status_code=401,
                    content={"detail": "Sign in as a demo resident, business owner, or admin to do that."},
                )
        return await call_next(request)

    # ------------------------------------------------------------------
    # GET /api/bootstrap
    # ------------------------------------------------------------------
    @app.get("/api/bootstrap", response_model=BootstrapResponse)
    def bootstrap(request: Request) -> BootstrapResponse:
        current_repo = get_repo()
        current_user = _resolve_current_user(request, current_repo)
        demo_users = [
            current_repo.get_user(uid) or _visitor_profile()
            if uid != "visitor"
            else _visitor_profile()
            for uid in DEMO_USER_IDS
        ]
        categories = [CategoryInfo(**c) for c in current_repo.load_categories()]
        town_raw = current_repo.load_town()
        town = TownInfo(**town_raw)
        return BootstrapResponse(
            current_user=current_user,
            demo_users=demo_users,
            storefronts=_sorted_storefronts(current_repo),
            pending_queue_count=current_repo.pending_queue_count(),
            categories=categories,
            town=town,
        )

    # ------------------------------------------------------------------
    # POST /api/auth/login
    # ------------------------------------------------------------------
    @app.post("/api/auth/login", response_model=UserProfile)
    def login(request: Request, payload: DemoLoginRequest) -> JSONResponse:
        current_repo = get_repo()
        target = payload.user_id.strip()
        if target == "visitor":
            response = JSONResponse(content=_visitor_profile().model_dump())
            response.delete_cookie("fergie_user_id", path="/")
            return response
        user = current_repo.get_user(target)
        if user is None:
            raise HTTPException(status_code=404, detail=f"Unknown demo user: {target}")
        response = JSONResponse(content=user.model_dump())
        response.set_cookie(
            key="fergie_user_id",
            value=user.id,
            httponly=False,
            samesite="lax",
            path="/",
            max_age=86400 * 7,
        )
        return response

    # ------------------------------------------------------------------
    # POST /api/voice/analyze
    # ------------------------------------------------------------------
    @app.post("/api/voice/analyze", response_model=VoiceRecommendationOutput)
    async def voice_analyze(
        request: Request,
        audio: UploadFile | None = File(default=None),
        text: str = Form(default=""),
        hint_store_id: str = Form(default=""),
    ) -> VoiceRecommendationOutput:
        current_repo = get_repo()
        _require_signed_in(_resolve_current_user(request, current_repo))

        audio_bytes = await audio.read() if audio is not None else b""
        if not audio_bytes:
            audio_bytes = b""
        stores = current_repo.list_storefronts()
        hint = hint_store_id.strip() or None
        mime = audio.content_type if audio is not None else None
        return analyze_submission(
            audio_bytes=audio_bytes or None,
            text=text,
            existing_stores=stores,
            hint_store_id=hint,
            mime_type=mime,
        )

    # ------------------------------------------------------------------
    # POST /api/recommendations
    # ------------------------------------------------------------------
    @app.post("/api/recommendations", response_model=RecommendationSubmitResponse, status_code=201)
    def submit_recommendation(
        request: Request,
        payload: RecommendationSubmitRequest,
    ) -> RecommendationSubmitResponse:
        current_repo = get_repo()
        user = _require_signed_in(_resolve_current_user(request, current_repo))

        stores = current_repo.list_storefronts()
        # Server-side re-validation (blocks client tampering).
        extraction = validate_and_normalize_extraction(
            payload.extraction, stores, hint_store_id=payload.hint_store_id
        )
        if not extraction.is_valid_recommendation:
            raise HTTPException(
                status_code=422,
                detail="This submission is not a valid store recommendation.",
            )

        queue_id = f"q_{uuid.uuid4().hex[:12]}"
        queue_item = _queue_item_from_request(
            queue_id=queue_id,
            kind="recommendation",
            submitted_by=user.id,
            submitter_name=user.display_name,
            target_store_id=extraction.matched_business_id,
            target_store_name=extraction.store_name or "(new store)",
            payload=extraction.model_dump(),
        )
        current_repo.add_queue_item(queue_item)
        return RecommendationSubmitResponse(
            ok=True,
            queue_item=queue_item,
            pending_queue_count=current_repo.pending_queue_count(),
        )

    # ------------------------------------------------------------------
    # POST /api/stores/{store_id}/claim
    # ------------------------------------------------------------------
    @app.post(
        "/api/stores/{store_id}/claim",
        response_model=ClaimResponse,
        status_code=201,
    )
    def claim_business(
        request: Request,
        store_id: str,
        payload: ClaimBusinessRequest,
    ) -> ClaimResponse:
        current_repo = get_repo()
        user = _require_signed_in(_resolve_current_user(request, current_repo))
        store = current_repo.get_storefront(store_id)
        if store is None:
            raise HTTPException(status_code=404, detail=f"Unknown store: {store_id}")
        if store.owner_facts.claim_status in ("pending", "verified"):
            raise HTTPException(
                status_code=409,
                detail=f"This business is already {store.owner_facts.claim_status}.",
            )

        store.owner_facts.claim_status = "pending"
        store.owner_facts.owner_user_id = user.id
        store = current_repo.upsert_storefront(store)

        queue_id = f"q_{uuid.uuid4().hex[:12]}"
        queue_item = _queue_item_from_request(
            queue_id=queue_id,
            kind="claim",
            submitted_by=user.id,
            submitter_name=user.display_name,
            target_store_id=store.id,
            target_store_name=store.name,
            payload={
                "kind": "claim",
                "claim_note": payload.note,
                "note": payload.note,
            },
        )
        current_repo.add_queue_item(queue_item)
        return ClaimResponse(
            ok=True,
            queue_item=queue_item,
            storefront=store,
            pending_queue_count=current_repo.pending_queue_count(),
        )

    # ------------------------------------------------------------------
    # PATCH /api/stores/{store_id}/owner-facts
    # ------------------------------------------------------------------
    @app.patch(
        "/api/stores/{store_id}/owner-facts",
        response_model=OwnerFactsResponse,
    )
    def update_owner_facts(
        request: Request,
        store_id: str,
        payload: OwnerFactsUpdateRequest,
    ) -> OwnerFactsResponse:
        current_repo = get_repo()
        user = _require_signed_in(_resolve_current_user(request, current_repo))
        store = current_repo.get_storefront(store_id)
        if store is None:
            raise HTTPException(status_code=404, detail=f"Unknown store: {store_id}")

        is_admin = "admin" in (user.roles or [])
        is_verified_owner = (
            store.owner_facts.claim_status == "verified"
            and store.owner_facts.owner_user_id == user.id
        )
        if not (is_verified_owner or is_admin):
            raise HTTPException(
                status_code=403,
                detail="Only the verified owner of this storefront (or an admin) can edit owner facts.",
            )

        updates = payload.model_dump(exclude_unset=True)
        old_street = store.street

        facts = store.owner_facts
        if "full_address" in updates:
            new_address = updates["full_address"]
            if new_address and new_address.strip():
                new_street, new_nbhd = normalize_street_and_neighbourhood(
                    new_address, store.neighbourhood
                )
                store.street = new_street
                store.neighbourhood = new_nbhd or store.neighbourhood
                # Coordinate Pin Preservation Rule:
                # Re-snap only when the store had no street before OR the
                # canonical street actually changed (never on hours/phone/
                # note edits or cosmetic address reformatting).
                if old_street is None or extract_canonical_street_name(
                    store.street
                ) != extract_canonical_street_name(old_street):
                    store.lat, store.lon = resolve_store_coordinates(
                        store_slug=store.id,
                        street=store.street,
                        neighbourhood=store.neighbourhood,
                        all_stores=current_repo.list_storefronts(),
                    )
                facts.full_address = new_address
            else:
                facts.full_address = None
        if "hours_summary" in updates:
            facts.hours_summary = updates["hours_summary"]
        if "phone" in updates:
            facts.phone = updates["phone"]
        if "website" in updates:
            facts.website = updates["website"]
        if "owner_note" in updates:
            facts.owner_note = updates["owner_note"]
        facts.owner_last_updated = _utc_now_iso()

        store = current_repo.upsert_storefront(store)
        return OwnerFactsResponse(ok=True, storefront=store)

    # ------------------------------------------------------------------
    # GET /api/admin/queue
    # ------------------------------------------------------------------
    @app.get("/api/admin/queue", response_model=QueueListResponse)
    def admin_queue(request: Request, status: str | None = None) -> QueueListResponse:
        current_repo = get_repo()
        _require_admin(_resolve_current_user(request, current_repo))
        items = current_repo.list_queue(status=status)
        return QueueListResponse(
            ok=True,
            items=items,
            pending_count=current_repo.pending_queue_count(),
        )

    # ------------------------------------------------------------------
    # POST /api/admin/queue/{queue_id}/decide
    # ------------------------------------------------------------------
    @app.post(
        "/api/admin/queue/{queue_id}/decide",
        response_model=QueueDecisionResponse,
    )
    def decide_queue(
        request: Request,
        queue_id: str,
        payload: QueueDecisionRequest,
    ) -> QueueDecisionResponse:
        current_repo = get_repo()
        admin = _require_admin(_resolve_current_user(request, current_repo))
        item = current_repo.get_queue_item(queue_id)
        if item is None:
            raise HTTPException(status_code=404, detail=f"Unknown queue item: {queue_id}")

        try:
            item = current_repo.decide_queue_item(
                queue_id=queue_id,
                decision=payload.decision,
                reviewed_by=admin.id,
                reason=payload.reason,
            )
        except QueueConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc))

        storefront_result: Storefront | None = None

        if item.kind == "recommendation" and payload.decision == "approved":
            all_stores = current_repo.list_storefronts()
            target_id = item.target_store_id or slugify(item.target_store_name)
            existing = current_repo.get_storefront(target_id)
            # Resolve by matched_business_id OR slug to prevent slug-collision
            # overwrites when two pending new-store reviews exist.
            extraction = VoiceRecommendationOutput.model_validate(item.payload)
            target_id = extraction.matched_business_id or slugify(extraction.store_name)
            existing = current_repo.get_storefront(target_id)

            review_id = f"rev_{uuid.uuid4().hex[:12]}"
            merged = apply_approved_recommendation(
                existing_store=existing,
                extraction=extraction,
                author_user_id=item.submitted_by,
                author_name=item.submitter_name,
                review_id=review_id,
                all_stores=all_stores,
            )
            storefront_result = current_repo.upsert_storefront(merged)
        elif item.kind == "claim":
            store = current_repo.get_storefront(item.target_store_id or "")
            if store is None:
                raise HTTPException(
                    status_code=404,
                    detail=f"Claim target store missing: {item.target_store_id}",
                )
            if payload.decision == "approved":
                store.owner_facts.claim_status = "verified"
                store.owner_facts.owner_user_id = item.submitted_by
                storefront_result = current_repo.upsert_storefront(store)
                current_repo.apply_claim_decision_to_user(item.submitted_by, "approved")
            else:
                store.owner_facts.claim_status = "unclaimed"
                store.owner_facts.owner_user_id = None
                storefront_result = current_repo.upsert_storefront(store)
                current_repo.apply_claim_decision_to_user(item.submitted_by, "rejected")

        return QueueDecisionResponse(
            ok=True,
            queue_item=item,
            storefront=storefront_result,
            pending_queue_count=current_repo.pending_queue_count(),
        )

    # ------------------------------------------------------------------
    # GET /api/tiles/{z}/{x}/{tile_file} — Server-side CARTO tile proxy
    # ------------------------------------------------------------------
    _TILE_FILE_RE = re.compile(r"^(\d+)(@2x)?\.png$")

    @app.get("/api/tiles/{z}/{x}/{tile_file}")
    async def proxy_carto_tile(z: int, x: int, tile_file: str) -> Response:
        m = _TILE_FILE_RE.match(tile_file)
        if not m or z < 0 or z > 20:
            raise HTTPException(status_code=404, detail="Invalid tile coordinates.")
        y = int(m.group(1))
        retina = m.group(2) or ""
        max_coord = 1 << z
        if x < 0 or x >= max_coord or y < 0 or y >= max_coord:
            raise HTTPException(status_code=404, detail="Tile coordinates out of range.")

        sub = "abcd"[(x + y) % 4]
        upstream = f"https://{sub}.basemaps.cartocdn.com/light_nolabels/{z}/{x}/{y}{retina}.png"
        carto_key = (
            os.environ.get("carto_key")
            or os.environ.get("CARTO_API_KEY")
            or ""
        ).strip()
        params = {"key": carto_key} if carto_key else None

        try:
            client = getattr(app.state, "tile_client", None)
            if client is not None:
                upstream_resp = await client.get(upstream, params=params)
            else:
                async with httpx.AsyncClient(timeout=10.0) as tmp_client:
                    upstream_resp = await tmp_client.get(upstream, params=params)
        except httpx.HTTPError as exc:
            raise HTTPException(status_code=502, detail=f"Tile fetch failed: {exc}")

        if upstream_resp.status_code != 200:
            raise HTTPException(status_code=502, detail="Upstream tile unavailable.")

        return Response(
            content=upstream_resp.content,
            media_type=upstream_resp.headers.get("content-type", "image/png"),
            headers={"Cache-Control": "public, max-age=86400"},
        )

    # ------------------------------------------------------------------
    # GET /stores/{store_id} — OpenGraph / schema.org share HTML
    # ------------------------------------------------------------------
    @app.get("/stores/{store_id}")
    def share_store(store_id: str, response: Response) -> Response:
        current_repo = get_repo()
        store = current_repo.get_storefront(store_id)
        if store is None:
            raise HTTPException(status_code=404, detail=f"Unknown store: {store_id}")
        return Response(
            content=_og_share_html(store),
            media_type="text/html; charset=utf-8",
        )

    # ------------------------------------------------------------------
    # Static frontend mount (LAST, after all API/store routes)
    # ------------------------------------------------------------------
    if FRONTEND_DIR.exists():
        app.mount(
            "/",
            StaticFiles(directory=str(FRONTEND_DIR), html=True),
            name="frontend",
        )

    return app


# Module-level app used by `uvicorn backend.main:app` (per run.sh).
app = create_app()
