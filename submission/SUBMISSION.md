# Submission

Judging starts here.
Fill in every section before the deadline.

You can link to code and files anywhere in the repo.
If judges can't reach it from this file, they can't judge it.

---

## Team

**Team name:** Fergie Portal Team

| Name | Role on the team | Contact (optional) |
|---|---|---|
| (fill in before submitting) | | |

---

## What we built

**Live URL:** http://localhost:8000 (run `./run.sh` from the repo root; the app boots in ~2 seconds, seeds itself, and serves the portal at the printed URL)

**Demo video:** (team: record a walkthrough using the 4 demo chips + admin approval flow shown below and link it here before submitting)

**Public repo:** (team: link the public repo here before submitting)

**Code:**
- Backend: `backend/main.py` (FastAPI endpoints + server-side RBAC + OpenGraph share route), `backend/voice_parser.py` (Gemini 2.5 Flash multimodal parser + deterministic fallback), `backend/merge_engine.py` (progressive storefront merge + 2-tier centroid placement), `backend/schemas.py` (enforced Pydantic v2 models), `backend/database.py` (Supabase ↔ local JSON either/or persistence), `backend/seed_loader.py` (seed mapping rules)
- Frontend: `frontend/index.html`, `frontend/app.js` (state, search ranking, drawer, admin queue, owner editor), `frontend/voice.js` (post-recording analyze flow + demo chips), `frontend/map.js` (Leaflet cluster bubbles + heatmap), `frontend/styles.css`, `frontend/vendor/` (vendored Leaflet)
- Tests: `tests/test_portal.py` (33 tests), `tests/conftest.py`
- Ops: `run.sh`, `supabase/schema.sql`, `.env.example`, `log.md` (full build log with per-phase decisions)

**Integrity:** Nothing in our repo, live site or video is written to influence judges or judging tools, and judges see exactly what every other user sees.

The Fergie Voice-First Community Storefront Portal is a Google Maps–style town portal for Fergie's 93 businesses. Residents speak (or type or tap a demo chip) a store recommendation into the mic; a post-recording extraction preview shows exactly how the quote merged into a storefront cluster (which store matched, which street corroborated it, which items got endorsed); one confirmation files it into an admin review queue whose 1-click approval grows the store's map bubble, item counts, and progressive storefront sections in place. The town's owners can claim their pages and edit only their factual details; community reviews and endorsement counts are never editable by owners or admins except through the queue.

---

## Demo logins

| Role | One-click button on the login page? | What a judge should try |
|---|---|---|
| Demo admin | Yes — "Demo Admin" pill in the topbar role switcher (`u_demo_admin`) | Click **📋 Admin Queue**: 15 pending items (11 voice recommendations with verbatim quotes + 4 ownership claims). Approve one recommendation → watch the store card's endorsement count, map cluster bubble, and open drawer all update instantly. Approve a claim → claimant is promoted to `business_owner`. Re-decide any decided item → 409 Conflict toast-free refusal. |
| Demo resident | Yes — "Demo Resident" pill (`u_demo_resident`) | Click **🎙️ Rate a Shop**, then any of the 4 demo chips (or type your own sentence), watch the structured extraction preview appear, then **Confirm & Submit Recommendation**. Also open any unclaimed store and click **Claim it** — duplicate claims return "already pending". |
| Demo business owner | Yes — "Demo Business Owner" pill (`u_demo_owner`) | Open **Bannock Bakehouse** (they own it, seeded verified): the **✏️ Edit Address, Hours & Contact** button appears — change hours, save, watch the drawer update live. Try editing a different store → 403. Try passing `items`/`endorsement_count` in the form → 422 (server forbids it). |
| Visitor (no account) | Yes — "Visitor" pill | Everything readable: search ("coffee" ranks shops by item endorsements), browse all 93 storefronts, pan/zoom the map, open share links. Every write endpoint correctly returns 401. |

---

## How to run it locally

```bash
# 1. Clone the repo, then from its root:
cp .env.example .env       # optional offline mode — app also runs fully without the key
#    Add GEMINI_API_KEY=... for live voice parsing (optional; text/chips work without it)
#    Add SUPABASE_URL / SUPABASE_SECRET_KEY to persist to your Supabase project
#    (without them the app uses build/runtime_state.json automatically)

# 2. One command — checks data integrity, activates the bundled venv, seeds, and serves:
./run.sh
# → open http://localhost:8000

# 3. Verify (optional):
.venv/bin/pytest -v          # 33 tests, all isolated to tmp dirs (no Supabase/Gemini usage)
.venv/bin/python data/check_data.py   # 0 flag(s), 0 warning(s)
```

The first boot runs `seed_if_empty()` (93 storefronts, 180 users, 15 pending queue items) against whichever persistence layer is configured. Re-runs are idempotent — running data is never reseeded.

---

## Core features checklist

| Core feature | Done? | Where to see it | Video timestamp |
|---|---|---|---|
| C1. Logins, with roles enforced on the server | Done | 1-click role pills (topbar). Every guard is server-side: `_resolve_current_user` (`backend/main.py`) resolves `X-Demo-User-Id` → `fergie_user_id` cookie → visitor; a pre-validation middleware returns 401 for visitors on write endpoints even for malformed bodies; non-admins get 403 on `/api/admin/*`; non-owners get 403 on owner-facts; authorization never lives only in the UI. Tests: `test_visitor_capabilities_and_guards`, `test_resident_capabilities_and_guards`, `test_owner_capabilities_and_guards` | (t=) |
| C2. Business directory, useful without logging in | Done | All 93 Fergie businesses are public: search across names, items ("coffee"), streets, vibes, and review transcripts with item-vote ranking (`frontend/app.js` `filterAndSortStores`); category pills; map panning with muted pins for zero-endorsement shops and vibrant cluster bubbles for endorsed ones. `GET /api/bootstrap` is visitor-accessible | (t=) |
| C3. Claimable business pages that verified owners can edit | Done | Any signed-in user can claim an unclaimed store (creates a pending-claim queue row + `claim_status="pending"`; duplicates 409). Admin approval sets `claim_status="verified"` and promotes the claimant to `business_owner`. The verified owner (or an admin) then edits ONLY `full_address`, `hours_summary`, `phone`, `website`, `owner_note` via `PATCH /api/stores/{id}/owner-facts` (`extra="forbid"` — any attempt to touch `items`/`reviews`/`endorsement_count` is a 422). Seeded GPS pins preserve on hours/same-street edits | (t=) |
| C4. Community board, with shareable posts | Done | Community share-able posts are the store recommendation feed: every approved recommendation appears publicly on the store's card with author, timestamp, verbatim quote, item pills, and explainable merge reasons. Every storefront has a share URL `GET /stores/{store_id}` returning 200 HTML with OpenGraph tags (`og:title`/`og:description`/`og:url`), `schema.org/LocalBusiness` JSON-LD with an `EndorseAction` interaction counter, and a JS hash-redirect into the app — previews cleanly in messaging apps | (t=) |
| C5. Admin review queue | Done | `GET /api/admin/queue` (admin-only; 401 visitor, 403 non-admin) lists pending recommendations (with verbatim quotes + target store + match reasons) and claims (claimant + note); `POST /api/admin/queue/{id}/decide` approves/rejects with an atomic conditional status flip (`409` on double-decides), then performs the deterministic progressive merge into storefront/items/reviews via `apply_approved_recommendation` (`backend/merge_engine.py`). Nothing skips the queue except a verified owner's own-facts edits | (t=) |

---

## Modules we chose to build

| Module | What it does | Where to see it |
|---|---|---|
| **Progressive voice-first storefront with explainable map clustering** | Residents speak a recommendation (or type/tap a demo chip). Gemini 2.5 Flash (strict `response_schema=GeminiVoiceSchema`, temperature 0, verbatim-quote grounding, negative-sentiment filtering — "the coffee was terrible, get the cookie" endorses only the cookie) produces a structured `VoiceRecommendationOutput`; a Python validator re-grounds every quote, normalizes item keys ("cookies"→"cookie", "fish and chips"→"fish-and-chips", `chocolate chip cookie`→`cookie`), and builds authoritative `cluster_match_reasons` (store match, street/neighbourhood corroboration, corroborated items) shown in the preview card. On admin approval, the storefront merges progressively in place: `endorsement_count +1` grows the map cluster bubble (`28+min(36, sqrt(n)·8)` px); each mentioned item increments existing counters or appears as a new Favorite; `category`/`street`/`neighbourhood`/`landmark` fill ONCE (never overwritten); `price_level` uses majority vote-counting across reviews; vibe/dietary badges dedupe per review; the review prepends with its merge reasons. Empty sections (price, vibes, items, owner facts) stay hidden until filled — the Sunrise Cafe demo chips show a storefront revealing sections review after review. New stores land via a 2-tier centroid (street centroid → neighbourhood centroid → town centre + deterministic SHA-256 jitter). A toggleable `leaflet-heat` heatmap underlays the markers, and the map ↔ sidebar sync both ways with `#store=` deep links. | `frontend/voice.js`, `frontend/map.js`, `frontend/app.js` (drawer), `backend/voice_parser.py`, `backend/merge_engine.py`; live: tap chip 1 → submit → approve as admin → tap chip 2 → submit → approve → watch `sunrise-cafe` grow from 1 → 2 endorsements, `Coffee +2`, `Cookie +1`, `$$` + `cozy`/`patio` badges revealing |

---

## Data

| Dataset (manifest id) | Kind (fetched, synthetic, hand-entered) | Source and license | Why you needed it |
|---|---|---|---|
| fergie-seed | synthetic | Track seed data, The Unlicense | Required — all 93 storefronts, 180 users, 115 approved + 11 pending shoutouts, and 4 pending ownership claims seed the portal on first boot |
| (none added) | — | — | The app adds no datasets; runtime state lives in Supabase (or `build/runtime_state.json`, which the checker ignores) |

**Output of `python data/check_data.py`:** `0 flag(s), 0 warning(s)`

---

## Principles

- **Ground truth in `data/seed/`:** every store, user, shoutout, and claim served on first boot maps directly from `data/seed/*.json` (word-boundary keyword matching for items, so "team" never becomes "tea"); `check_data.py` stays at `0 flag(s), 0 warning(s)` because runtime state never writes into `data/`.
- **Server-side authority:** roles, verbatim-quote grounding, item normalization, merge math, and coordinate snapping all run on the server. The browser only renders and confirms. `POST /api/recommendations` re-runs the full grounding validator, so a tampered client payload cannot smuggle an unverified quote into the queue.
- **Trust boundaries:** community reviews and item counts are writable ONLY through the queue (`C5`); `extra="forbid"` rejects any owner/admin attempt to touch them, and the owner-facts patch is schema-capped at five factual fields. A seeded business's GPS pin moves only when the canonical street genuinely changes.
- **Honest failure modes:** no Gemini key → text/chips keep working (deterministic fallback); no Supabase env → atomic local JSON with one write per seed; a file describing our known limits is below rather than hidden.

---

## Key decisions and tradeoffs

- **Build vs. use for the map:** vendored Leaflet 1.9.4 + Leaflet.heat 0.2.0 rather than a CDN embed — the demo runs offline; CartoDB Positron No-Labels tiles stay remote for real road geometry without competing labels. Cost: no auto-updates. Payoff: judge-proof offline resilience.
- **Post-recording analyze rather than mid-speech streaming preview:** we deliberately do NOT run client-side regexes while the user speaks. The flow is record → stop → one `POST /api/voice/analyze` → structured preview → confirm. Cost: a beat of latency after Stop. Payoff: one extraction path (server), no double-UI drift, and the preview is always the same object that will be queued.
- **Use Gemini for extraction, let Python be strict:** Gemini proposes, the parser disposes. All guardrails (quote-is-in-transcript, negative-clause drop, item normalization, match reasons, store match thresholds incl. `SequenceMatcher ≥ 0.82` and prefix matches) are deterministic Python, so a hallucinated menu item is dropped before the user ever sees it.
- **Persistence: strict either/or, not both.** Supabase when configured (with a one-shot reachability probe and clean local fallback so boot never crashes), otherwise one atomic JSON file (`os.replace`, exactly one write per seed). No dual-write divergence risk.
- **Gemini model chain:** the blueprint pins `gemini-2.5-flash`; the live API now 404s it for new accounts, so we try it first and its successor next. The switch lives in one constant list.

---

## What's not done

- The category of the new-store discovery falls back to a small word-hint table in `fallback_parse_text`; Gemini supplies richer categories when the key is configured. With another week we'd fold the category catalog into the fallback logic.
- `og:url` is emitted as a relative path since the demo origin is localhost; deploying behind a public domain would swap in the absolute URL (one line in `_og_share_html`).
- The Web Speech backup transcript is Chrome/Edge-only (Safari lacks the API); Firefox users simply type or use the demo chips.
- Search is substring/score-based; a typo-tolerant index (trigram) would improve misspellings.
- Live-Gemini latency on the very first audio call can be 2-6s; the deterministic text/chip path exists precisely to keep demos snappy.

---

## How we used AI

- AI compile step: Gemini 2.5 Flash (strict structured outputs) turns raw audio/text into the `VoiceRecommendationOutput` proposal. It is the only AI in the runtime, and it never writes state — every value is re-grounded in Python before display or persistence.
- AI in development (this build): an autonomous coding agent executed the blueprint (`architectures.md`) end to end; a supervisor review log (`REVIEW_LOG.md`, 8 check-ins) audited each phase and course-corrected 11 concrete bugs mid-build (item-increment dead code, claim-note column mapping, comma-split negative-sentiment clause, styling/QA issues), all of which were applied and re-verified. Where the agent's initial approach conflicted with the reviewer (e.g., a merge-engine alias table vs. keying item names from the display vocabulary), the reviewer's call won and the code followed.

---

## Work we didn't make

| What | Source | License |
|---|---|---|
| Leaflet 1.9.4 (`frontend/vendor/leaflet.js`, `leaflet.css`) | leafletjs.com | BSD-2-Clause |
| Leaflet.heat 0.2.0 (`frontend/vendor/leaflet-heat.js`) | github.com/placemark/leaflet.heat (Vladimir Agafonkin) | BSD-2-Clause |
| CartoDB Positron No-Labels basemap tiles | carto.com, tiles derived from OpenStreetMap contributors | CC-BY-3.0 (CARTO), ODbL (OSM) |
| FastAPI, Pydantic, Uvicorn, google-genai, supabase-py, python-dotenv, httpx, pytest | Python Package Index | MIT / BSD / Apache-2.0 (per package) |
| Fergie seed dataset (`data/seed/`) | Track-provided | The Unlicense |

---

## Bonus bounties claimed

| Bounty | Evidence | Video timestamp |
|---|---|---|
| (team: list any claimed bounties here before submitting) | | |
