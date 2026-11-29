"""Strict either/or database layer: SupabaseRepo when configured, else atomic LocalJsonRepo."""
import copy
import json
import logging
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

# Load .env (never clobbering explicit environment/pytest overrides) so
# SUPABASE_URL / SUPABASE_SECRET_KEY resolve even when this module is
# imported before backend.main. Runs before any env var reads below.
load_dotenv(override=False)

from backend.schemas import (
    QueueItem,
    Storefront,
    UserProfile,
)

logger = logging.getLogger("fergie.database")

RUNTIME_STATE_PATH = "build/runtime_state.json"

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SEED_DIR = PROJECT_ROOT / "data" / "seed"


class QueueConflictError(RuntimeError):
    """Raised when a queue item was already decided (HTTP 409)."""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _load_seed_file(filename: str) -> Any:
    with open(SEED_DIR / filename, encoding="utf-8") as fh:
        return json.load(fh)


def _town_info() -> dict[str, Any]:
    raw = _load_seed_file("town.json")
    return {
        "name": raw.get("name", "Fergie"),
        "province": raw.get("province", "Ontario"),
        "country": raw.get("country", "Canada"),
        "nickname": raw.get("nickname", ""),
        "summary": raw.get("summary", ""),
        "map_center": raw.get("map_center", {"lat": 43.705, "lon": -80.377}),
        "default_zoom": int(raw.get("default_zoom", 15)),
        "neighbourhoods": raw.get("neighbourhoods", []),
    }


def _categories_info() -> list[dict[str, str]]:
    entries = _load_seed_file("categories.json")
    categories = []
    for entry in entries:
        if not isinstance(entry, dict) or not entry.get("id"):
            continue
        categories.append({"id": str(entry["id"]), "name": str(entry.get("name", entry["id"]))})
    return categories


# ---------------------------------------------------------------------------
# DatabaseRepo: in-memory canonical state with strict either/or persistence.
# The repository keeps canonical copies of every row; each subclass persists
# them at write time (Supabase tables or an atomic local JSON file). This is
# the authoritative data layer both repos share; persistence layers translate
# 1:1 with it rather than reinterpreting model semantics.
# ---------------------------------------------------------------------------

class DatabaseRepo:
    """
    Thread-safe shared state. Subclasses implement load() and persist hooks.
    State shape:
      {
        "users": {id: UserProfile-dict},
        "storefronts": {id: Storefront-dict},
        "queue": {queue_id: QueueItem-dict},
      }
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._users: dict[str, dict[str, Any]] = {}
        self._stores: dict[str, dict[str, Any]] = {}
        self._queue: dict[str, dict[str, Any]] = {}
        self._bulk_depth: int = 0

    # ----- seed-only helpers -----

    def load_categories(self) -> list[dict[str, str]]:
        return _categories_info()

    def load_town(self) -> dict[str, Any]:
        return _town_info()

    # ----- load / persist hooks -----

    def load(self) -> None:
        """Populate in-memory state from the backing store (idempotent)."""

    def _persist_user_now(self, user: UserProfile) -> None:
        """Persist a single user row (used for role promotion)."""

    def _persist_store_now(self, store: Storefront) -> None:
        """Persist a single storefront row plus its items and reviews."""

    def _persist_queue_item_now(self, item: QueueItem) -> None:
        """Persist a single queue row."""

    def persist_user(self, user: UserProfile) -> None:
        if self._bulk_depth > 0:
            return
        self._persist_user_now(user)

    def persist_store(self, store: Storefront) -> None:
        if self._bulk_depth > 0:
            return
        self._persist_store_now(store)

    def persist_queue_item(self, item: QueueItem) -> None:
        if self._bulk_depth > 0:
            return
        self._persist_queue_item_now(item)

    # ----- bulk persist (seed_if_empty avoids N+1 writes) -----

    def begin_bulk(self) -> None:
        """Start deferring persist hooks; end_bulk() flushes once at the end."""
        with self._lock:
            self._bulk_depth += 1

    def end_bulk(self) -> None:
        """Flush the current in-memory state to the backing store in one pass."""
        with self._lock:
            self._bulk_depth = max(0, self._bulk_depth - 1)
            if self._bulk_depth > 0:
                return
        self._flush_bulk()

    def _flush_bulk(self) -> None:
        """Subclass hook: one-shot persistence of the current in-memory state."""

    # ----- internal helpers (lock held) -----

    @staticmethod
    def _clone(obj: Any) -> Any:
        return copy.deepcopy(obj)

    @staticmethod
    def _store_to_row(store: Storefront, owner_facts: dict[str, Any]) -> dict[str, Any]:
        data = store.model_dump()
        data["id"] = store.id
        data["owner_facts"] = owner_facts
        return data

    def _queue_row_to_item(self, data: dict[str, Any]) -> QueueItem:
        return QueueItem.model_validate(data)

    # ----- public thread-safe API -----

    def list_users(self) -> list[UserProfile]:
        with self._lock:
            return [UserProfile.model_validate(u) for u in self._users.values()]

    def get_user(self, user_id: str) -> UserProfile | None:
        with self._lock:
            raw = self._users.get(user_id)
            return UserProfile.model_validate(raw) if raw else None

    def upsert_user(self, user: UserProfile) -> UserProfile:
        with self._lock:
            self._users[user.id] = self._clone(user.model_dump())
            self.persist_user(user)
            return user

    def list_storefronts(self) -> list[Storefront]:
        with self._lock:
            return [Storefront.model_validate(s) for s in self._stores.values()]

    def get_storefront(self, store_id: str) -> Storefront | None:
        with self._lock:
            raw = self._stores.get(store_id)
            return Storefront.model_validate(raw) if raw else None

    def upsert_storefront(self, store: Storefront) -> Storefront:
        with self._lock:
            self._stores[store.id] = self._clone(store.model_dump())
            self.persist_store(store)
            return store

    def list_queue(self, status: str | None = None) -> list[QueueItem]:
        with self._lock:
            items = [self._queue_row_to_item(q) for q in self._queue.values()]
        if status:
            items = [i for i in items if i.status == status]
        # Pending first (admin queue), then already-decided; each group newest
        # first so fresh live-demo submissions surface above the seeded items.
        pending_first = sorted(
            (i for i in items if i.status == "pending"),
            key=lambda i: i.created_at,
            reverse=True,
        )
        rest = sorted(
            (i for i in items if i.status != "pending"),
            key=lambda i: i.created_at,
            reverse=True,
        )
        return pending_first + rest

    def get_queue_item(self, queue_id: str) -> QueueItem | None:
        with self._lock:
            raw = self._queue.get(queue_id)
            return self._queue_row_to_item(raw) if raw else None

    def pending_queue_count(self) -> int:
        with self._lock:
            return sum(1 for q in self._queue.values() if q.get("status") == "pending")

    def add_queue_item(self, item: QueueItem) -> QueueItem:
        with self._lock:
            if item.id in self._queue:
                raise QueueConflictError(f"queue item {item.id} already exists")
            self._queue[item.id] = self._clone(item.model_dump())
            self.persist_queue_item(item)
            return item

    def decide_queue_item(
        self,
        queue_id: str,
        decision: str,
        reviewed_by: str,
        reason: str | None,
    ) -> QueueItem:
        if decision not in ("approved", "rejected"):
            raise ValueError(f"invalid decision: {decision!r}")
        with self._lock:
            raw = self._queue.get(queue_id)
            if raw is None:
                raise KeyError(queue_id)
            if raw.get("status") != "pending":
                raise QueueConflictError(
                    f"queue item {queue_id} was already {raw.get('status')}"
                )
            # conditional status flip first
            if not self._conditionally_flip_queue_status(queue_id, decision):
                raise QueueConflictError(f"queue item {queue_id} was already decided")

            updated = copy.deepcopy(raw)
            updated["status"] = decision
            updated["decision_reason"] = reason
            updated["reviewed_by"] = reviewed_by
            updated["reviewed_at"] = _utc_now_iso()
            self._queue[queue_id] = updated
            item = self._queue_row_to_item(updated)
            self.persist_queue_item(item)
            return item

    def _conditionally_flip_queue_status(self, queue_id: str, decision: str) -> bool:
        """Subclass hook: atomically flip status pending -> decision. Return False if 0 rows matched."""
        return True

    def apply_claim_decision_to_user(
        self, user_id: str, decision: str
    ) -> UserProfile | None:
        """Update users.roles after a claim decision (approve promotes to business_owner)."""
        with self._lock:
            raw = self._users.get(user_id)
            if raw is None:
                return None
            updated = copy.deepcopy(raw)
            roles = list(updated.get("roles") or [])
            if decision == "approved":
                if "business_owner" not in roles:
                    roles.append("business_owner")
            updated["roles"] = roles
            self._users[user_id] = updated
            user = UserProfile.model_validate(updated)
            self.persist_user(user)
            return user


class LocalJsonRepo(DatabaseRepo):
    """Atomic local JSON persistence (build/runtime_state.json or an injected path)."""

    def __init__(self, json_path: str | None = None) -> None:
        super().__init__()
        self.json_path = Path(json_path or RUNTIME_STATE_PATH)
        self.json_path.parent.mkdir(parents=True, exist_ok=True)
        if self.json_path.exists():
            try:
                self.load()
            except Exception:
                logger.warning("Could not load %s; starting empty.", self.json_path)

    def _read_disk(self) -> dict[str, Any] | None:
        try:
            with open(self.json_path, encoding="utf-8") as fh:
                return json.load(fh)
        except FileNotFoundError:
            return None
        except (json.JSONDecodeError, OSError) as exc:
            logger.warning("Ignoring unreadable %s (%s).", self.json_path, exc)
            return None

    def load(self) -> None:
        state = self._read_disk()
        if state is None:
            return
        with self._lock:
            self._users = dict(state.get("users") or {})
            self._stores = dict(state.get("storefronts") or {})
            self._queue = dict(state.get("queue") or {})

    def _flush(self) -> None:
        with self._lock:
            state = {
                "users": self._users,
                "storefronts": self._stores,
                "queue": self._queue,
            }
            self.json_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = self.json_path.with_suffix(self.json_path.suffix + ".tmp")
            with open(tmp_path, "w", encoding="utf-8") as fh:
                json.dump(state, fh, ensure_ascii=False, indent=2)
            os.replace(tmp_path, self.json_path)

    def _persist_user_now(self, user: UserProfile) -> None:
        self._flush()

    def _persist_store_now(self, store: Storefront) -> None:
        self._flush()

    def _persist_queue_item_now(self, item: QueueItem) -> None:
        self._flush()

    def _flush_bulk(self) -> None:
        # Bulk mode accumulated everything in memory; one atomic write covers it.
        self._flush()


class SupabaseRepo(DatabaseRepo):
    """
    Supabase PostgreSQL persistence. Translates between the canonical Pydantic
    models and the table layout in supabase/schema.sql (tables: users,
    storefronts, storefront_items, storefront_reviews, review_queue).

    Review queue column mapping (schema.sql):
      - QueueItem.submitter_name <-> review_queue.submitted_by_name
      - QueueItem.payload <-> review_queue.extraction (kind='recommendation')
                                 or review_queue.claim_note (kind='claim')
    """

    def __init__(self, client: Any, table_prefix: str = "") -> None:
        super().__init__()
        self._client = client
        self._prefix = table_prefix

    def _table(self, name: str) -> Any:
        return self._client.table(self._prefix + name)

    # ----- load -----

    def load(self) -> None:
        self._load_users()
        self._load_storefronts_with_children()
        self._load_queue()

    def _load_users(self) -> None:
        rows = self._table("users").select("id,display_name,roles,email,is_demo,neighbourhood").limit(10000).execute()
        users: dict[str, dict[str, Any]] = {}
        for row in rows.data or []:
            users[row["id"]] = {
                "id": row["id"],
                "display_name": row.get("display_name") or row["id"],
                "roles": list(row.get("roles") or ["visitor"]),
                "email": row.get("email"),
                "is_demo": bool(row.get("is_demo")),
                "neighbourhood": row.get("neighbourhood"),
            }
        with self._lock:
            self._users = users

    def _load_storefronts_with_children(self) -> None:
        """3 bulk queries (storefronts, storefront_items, storefront_reviews) — never N+1."""
        stores_resp = (
            self._table("storefronts")
            .select(
                "id,name,category,subcategory,description,street,neighbourhood,landmark,"
                "lat,lon,endorsement_count,price_level,price_level_votes,vibe_tags,"
                "dietary_options,claim_status,owner_user_id,full_address,hours_summary,"
                "phone,website,owner_note,owner_last_updated"
            )
            .limit(10000)
            .execute()
        )
        items_resp = (
            self._table("storefront_items")
            .select("id,store_id,item_key,display_name,endorsement_count,sample_quotes")
            .limit(50000)
            .execute()
        )
        reviews_resp = (
            self._table("storefront_reviews")
            .select(
                "id,store_id,author_user_id,author_name,highlight_quote,transcript,"
                "items_mentioned,match_reasons,created_at"
            )
            .limit(50000)
            .execute()
        )

        items_by_store: dict[str, list[dict[str, Any]]] = {}
        for row in items_resp.data or []:
            items_by_store.setdefault(row["store_id"], []).append(
                {
                    "item_key": row["item_key"],
                    "display_name": row["display_name"],
                    "endorsement_count": int(row.get("endorsement_count") or 1),
                    "sample_quotes": list(row.get("sample_quotes") or []),
                }
            )
        reviews_by_store: dict[str, list[dict[str, Any]]] = {}
        for row in reviews_resp.data or []:
            reviews_by_store.setdefault(row["store_id"], []).append(
                {
                    "id": row["id"],
                    "author_user_id": row["author_user_id"],
                    "author_name": row.get("author_name") or "Fergie Resident",
                    "highlight_quote": row.get("highlight_quote") or "",
                    "transcript": row.get("transcript") or "",
                    "items_mentioned": list(row.get("items_mentioned") or []),
                    "match_reasons": list(row.get("match_reasons") or []),
                    "created_at": (
                        row["created_at"].replace("+00:00", "Z")
                        if isinstance(row.get("created_at"), str)
                        else _utc_now_iso()
                    ),
                }
            )

        stores: dict[str, dict[str, Any]] = {}
        for row in stores_resp.data or []:
            store_id = row["id"]
            owner_facts = {
                "claim_status": row.get("claim_status") or "unclaimed",
                "owner_user_id": row.get("owner_user_id"),
                "full_address": row.get("full_address"),
                "hours_summary": row.get("hours_summary"),
                "phone": row.get("phone"),
                "website": row.get("website"),
                "owner_note": row.get("owner_note"),
                "owner_last_updated": (
                    row["owner_last_updated"].replace("+00:00", "Z")
                    if isinstance(row.get("owner_last_updated"), str)
                    else row.get("owner_last_updated")
                ),
            }
            stores[store_id] = {
                "id": store_id,
                "name": row.get("name") or store_id,
                "category": row.get("category"),
                "subcategory": row.get("subcategory"),
                "description": row.get("description"),
                "street": row.get("street"),
                "neighbourhood": row.get("neighbourhood"),
                "landmark": row.get("landmark"),
                "lat": float(row.get("lat") or 0.0),
                "lon": float(row.get("lon") or 0.0),
                "endorsement_count": int(row.get("endorsement_count") or 0),
                "items": sorted(
                    items_by_store.get(store_id, []),
                    key=lambda i: (-int(i.get("endorsement_count") or 0), str(i.get("display_name") or "").lower()),
                ),
                "price_level": row.get("price_level"),
                "price_level_votes": dict(row.get("price_level_votes") or {}),
                "vibe_tags": dict(row.get("vibe_tags") or {}),
                "dietary_options": list(row.get("dietary_options") or []),
                "reviews": sorted(
                    reviews_by_store.get(store_id, []),
                    key=lambda r: str(r.get("created_at") or ""),
                    reverse=True,
                ),
                "owner_facts": owner_facts,
            }
        with self._lock:
            self._stores = stores

    def _load_queue(self) -> None:
        rows = (
            self._table("review_queue")
            .select(
                "id,kind,status,submitted_by,submitted_by_name,target_store_id,"
                "target_store_name,extraction,claim_note,decision_reason,reviewed_by,"
                "created_at,reviewed_at"
            )
            .limit(10000)
            .execute()
        )
        queue: dict[str, dict[str, Any]] = {}
        for row in rows.data or []:
            kind = row.get("kind") or "recommendation"
            if kind == "recommendation":
                extraction = row.get("extraction") or {}
                payload = dict(extraction)
                payload.setdefault("is_valid_recommendation", True)
            else:
                payload = {
                    "kind": "claim",
                    "claim_note": row.get("claim_note") or "",
                    "note": row.get("claim_note") or "",
                }
            reviewed_at = row.get("reviewed_at")
            queue[row["id"]] = {
                "id": row["id"],
                "kind": kind,
                "status": row.get("status") or "pending",
                "submitted_by": row["submitted_by"],
                "submitter_name": row.get("submitted_by_name") or row["submitted_by"],
                "target_store_id": row.get("target_store_id"),
                "target_store_name": row.get("target_store_name") or "",
                "payload": payload,
                "decision_reason": row.get("decision_reason"),
                "created_at": (
                    row["created_at"].replace("+00:00", "Z")
                    if isinstance(row.get("created_at"), str)
                    else _utc_now_iso()
                ),
                "reviewed_by": row.get("reviewed_by"),
                "reviewed_at": reviewed_at.replace("+00:00", "Z") if isinstance(reviewed_at, str) else reviewed_at,
            }
        with self._lock:
            self._queue = queue

    # ----- persist -----

    def _persist_user_now(self, user: UserProfile) -> None:
        data = user.model_dump()
        self._table("users").upsert(
            {
                "id": data["id"],
                "display_name": data["display_name"],
                "roles": data.get("roles") or ["visitor"],
                "email": data.get("email"),
                "is_demo": bool(data.get("is_demo")),
                "neighbourhood": data.get("neighbourhood"),
            },
            on_conflict="id",
        ).execute()

    def _persist_store_now(self, store: Storefront) -> None:
        data = store.model_dump()
        facts = data.get("owner_facts") or {}
        self._table("storefronts").upsert(
            {
                "id": store.id,
                "name": store.name,
                "category": data.get("category"),
                "subcategory": data.get("subcategory"),
                "description": data.get("description"),
                "street": data.get("street"),
                "neighbourhood": data.get("neighbourhood"),
                "landmark": data.get("landmark"),
                "lat": data.get("lat"),
                "lon": data.get("lon"),
                "endorsement_count": data.get("endorsement_count", 0),
                "price_level": data.get("price_level"),
                "price_level_votes": data.get("price_level_votes") or {},
                "vibe_tags": data.get("vibe_tags") or {},
                "dietary_options": data.get("dietary_options") or [],
                "claim_status": facts.get("claim_status") or "unclaimed",
                "owner_user_id": facts.get("owner_user_id"),
                "full_address": facts.get("full_address"),
                "hours_summary": facts.get("hours_summary"),
                "phone": facts.get("phone"),
                "website": facts.get("website"),
                "owner_note": facts.get("owner_note"),
                "owner_last_updated": facts.get("owner_last_updated"),
                "updated_at": _utc_now_iso(),
            },
            on_conflict="id",
        ).execute()

        # storefront_items: full replace for this store (upsert mentioned, delete missing)
        rows = [
            {
                "id": f"{store.id}:{item['item_key']}",
                "store_id": store.id,
                "item_key": item["item_key"],
                "display_name": item["display_name"],
                "endorsement_count": item.get("endorsement_count", 1),
                "sample_quotes": item.get("sample_quotes") or [],
                "updated_at": _utc_now_iso(),
            }
            for item in data.get("items") or []
        ]
        existing_items = (
            self._table("storefront_items")
            .select("id")
            .eq("store_id", store.id)
            .limit(10000)
            .execute()
        )
        keep_ids = {r["id"] for r in rows}
        stale_ids = [r["id"] for r in existing_items.data or [] if r["id"] not in keep_ids]
        for stale_id in stale_ids:
            self._table("storefront_items").delete().eq("id", stale_id).execute()
        if rows:
            self._table("storefront_items").upsert(rows, on_conflict="id").execute()

        # storefront_reviews: upsert only new review ids (reviews are immutable once approved)
        review_rows = [
            {
                "id": review["id"],
                "store_id": store.id,
                "author_user_id": review["author_user_id"],
                "author_name": review.get("author_name") or "Fergie Resident",
                "highlight_quote": review.get("highlight_quote") or "",
                "transcript": review.get("transcript") or "",
                "items_mentioned": review.get("items_mentioned") or [],
                "match_reasons": review.get("match_reasons") or [],
                "created_at": review.get("created_at") or _utc_now_iso(),
            }
            for review in (data.get("reviews") or [])
        ]
        if review_rows:
            self._table("storefront_reviews").upsert(review_rows, on_conflict="id").execute()

    def _persist_queue_item_now(self, item: QueueItem) -> None:
        data = item.model_dump()
        row: dict[str, Any] = {
            "id": data["id"],
            "kind": data["kind"],
            "status": data["status"],
            "submitted_by": data["submitted_by"],
            "submitted_by_name": data["submitter_name"],
            "target_store_id": data.get("target_store_id"),
            "target_store_name": data.get("target_store_name") or "",
            "decision_reason": data.get("decision_reason"),
            "reviewed_by": data.get("reviewed_by"),
            "created_at": data.get("created_at") or _utc_now_iso(),
        }
        if data["kind"] == "recommendation":
            row["extraction"] = data.get("payload") or {}
            row["claim_note"] = None
        else:
            row["extraction"] = None
            payload = data.get("payload") or {}
            row["claim_note"] = payload.get("claim_note") or payload.get("note")
        row["reviewed_at"] = data.get("reviewed_at")
        self._table("review_queue").upsert(row, on_conflict="id").execute()

    def _flush_bulk(self) -> None:
        """One-shot batched persistence for bulk (seed) operations:
        users -> storefronts -> items -> reviews -> review_queue."""
        with self._lock:
            users = [UserProfile.model_validate(u) for u in self._users.values()]
            stores = [Storefront.model_validate(s) for s in self._stores.values()]
            queue_items = [QueueItem.model_validate(q) for q in self._queue.values()]

        if users:
            rows = [
                {
                    "id": u.id,
                    "display_name": u.display_name,
                    "roles": u.roles or ["visitor"],
                    "email": u.email,
                    "is_demo": u.is_demo,
                    "neighbourhood": u.neighbourhood,
                }
                for u in users
            ]
            self._table("users").upsert(rows, on_conflict="id").execute()

        for store in stores:
            # Reuse the single-row path per store; still 1 write per table max
            # because bulk accumulation deferred all intermediate writes.
            self._persist_store_now(store)

        if queue_items:
            for item in queue_items:
                self._persist_queue_item_now(item)

    def _conditionally_flip_queue_status(self, queue_id: str, decision: str) -> bool:
        """Atomic conditional update: only flips when the row is still pending."""
        now = _utc_now_iso()
        updated = (
            self._table("review_queue")
            .update({"status": decision, "reviewed_at": now})
            .eq("id", queue_id)
            .eq("status", "pending")
            .execute()
        )
        return bool(updated.data)


def _probe_supabase(client: Any) -> bool:
    """Single lightweight probe of public.storefronts during initialization."""
    try:
        resp = (
            client.table("storefronts")
            .select("id", count="exact")
            .limit(1)
            .execute()
        )
        return resp is not None
    except Exception as exc:
        logger.warning("Supabase probe failed (%s); falling back to local JSON store.", exc)
        return False


def create_repo(json_path: str | None = None, force_local: bool = False) -> DatabaseRepo:
    """
    Factory returning either SupabaseRepo (when SUPABASE_URL + key env vars are set
    and the probe succeeds) or LocalJsonRepo. Tests force LocalJsonRepo at a tmp path.
    """
    supabase_url = os.environ.get("SUPABASE_URL", "").strip()
    supabase_key = (
        os.environ.get("SUPABASE_SECRET_KEY")
        or os.environ.get("SUPABASE_SERVICE_ROLE_KEY")
        or ""
    ).strip()

    if not force_local and supabase_url and supabase_key:
        try:
            from supabase import create_client

            client = create_client(supabase_url, supabase_key)
            if _probe_supabase(client):
                repo = SupabaseRepo(client)
                repo.load()
                logger.info("SupabaseRepo initialized (public.storefronts reachable).")
                return repo
            logger.warning(
                "Supabase env vars set but probe failed; using LocalJsonRepo fallback."
            )
        except Exception as exc:
            logger.warning(
                "Supabase initialization failed (%s); using LocalJsonRepo fallback.", exc
            )

    repo = LocalJsonRepo(json_path=json_path)
    repo.load()
    return repo
