/* App shell: bootstrap state, role switcher, search + item-aware ranking,
 * progressive storefront drawer, admin queue, owner facts, claim flow. */
"use strict";

const App = (() => {
  const CATEGORY_ICONS = {
    "food-drink": "🍽️", "shopping": "🛍️", "home-trades": "🔧", "health": "🩺",
    "personal-care": "💇", "professional": "💼", "arts-culture": "🎭",
    "farms-markets": "🌾", "lodging-tourism": "🛏️", "auto-transport": "🚗",
    "community": "🏛️", "pets": "🐾", "other": "📍",
  };

  const AppState = {
    currentUser: null,
    demoUsers: [],
    stores: [],
    pendingQueueCount: 0,
    categories: [],
    town: null,
    selectedStoreId: null,
    searchQuery: "",
    categoryFilter: "all",
  };

  const $ = (id) => document.getElementById(id);

  function esc(str) {
    return String(str == null ? "" : str).replace(/[&<>"']/g, (c) => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
    }[c]));
  }

  function safeWebsiteUrl(url) {
    if (!url) return null;
    try {
      const parsed = new URL(url, window.location.origin);
      if (parsed.protocol === "http" || parsed.protocol === "https") return parsed.href;
    } catch (e) { /* fall through */ }
    return null;
  }

  function toast(msg) {
    const t = $("toast");
    t.textContent = msg;
    t.classList.remove("hidden");
    clearTimeout(t._timer);
    t._timer = setTimeout(() => t.classList.add("hidden"), 2600);
  }

  async function api(path, opts = {}) {
    const headers = Object.assign({}, opts.headers || {});
    if (AppState.currentUser && AppState.currentUser.id) {
      headers["X-Demo-User-Id"] = AppState.currentUser.id;
    }
    if (opts.json !== undefined) {
      headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(opts.json);
      opts.method = opts.method || "POST";
    }
    const res = await fetch(path, Object.assign({}, opts, { headers }));
    let data = null;
    try {
      const contentType = res.headers.get("content-type") || "";
      data = contentType.includes("json") ? await res.json() : await res.text();
    } catch (e) { /* non-JSON body or network interruption */ }
    return { ok: res.ok, status: res.status, data };
  }

  // ---------- bootstrap ----------
  async function refresh() {
    const res = await api("/api/bootstrap");
    if (!res.ok) { toast("Failed to load portal data."); return; }
    const b = res.data;
    AppState.currentUser = b.current_user;
    AppState.demoUsers = b.demo_users;
    AppState.stores = b.storefronts;
    AppState.pendingQueueCount = b.pending_queue_count;
    AppState.categories = b.categories;
    AppState.town = b.town;
    renderTopbar();
    renderPills();
    applyFilters();
    if (b.town && b.town.nickname) $("townNickname").textContent = b.town.nickname;
  }

  function renderTopbar() {
    const u = AppState.currentUser;
    const name = u ? u.display_name : "Visitor";
    const role = u ? (u.roles || []).join("/") : "visitor";
    $("roleSwitcher").innerHTML = `
      <span class="muted small">Signed in: ${esc(name)} (${esc(role)})</span>
      <button class="pill" data-login="visitor" type="button">Visitor</button>
      ${AppState.demoUsers.filter((d) => d.id !== "visitor").map((d) =>
        `<button class="pill ${u && u.id === d.id ? "active" : ""}" data-login="${esc(d.id)}" type="button">${esc(d.display_name)}</button>`
      ).join("")}
    `;
    const isAdmin = u && (u.roles || []).includes("admin");
    $("adminQueueBtn").classList.toggle("hidden", !isAdmin);
    $("pendingBadge").textContent = String(AppState.pendingQueueCount);
  }

  async function switchRole(userId) {
    const res = await api("/api/auth/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ user_id: userId }),
    });
    if (!res.ok) { toast(res.data && res.data.detail ? res.data.detail : "Login failed."); return; }
    // Update in-memory identity BEFORE refresh so the bootstrap call goes out
    // with the NEW X-Demo-User-Id (header takes precedence over the cookie).
    AppState.currentUser = res.data;
    await refresh();
    toast(userId === "visitor" ? "Browsing as Visitor" : `Signed in as ${res.data.display_name}`);
    if (AppState.selectedStoreId) {
      const store = AppState.stores.find((s) => s.id === AppState.selectedStoreId);
      if (store) renderStorefrontDrawer(store);
    }
  }

  function renderPills() {
    const pills = [{ id: "all", name: "All" }].concat(AppState.categories || []);
    $("categoryPills").innerHTML = pills
      .map((c) =>
        `<button class="pill ${AppState.categoryFilter === c.id ? "active" : ""}" data-cat="${esc(c.id)}" type="button">${esc(c.name)}</button>`
      ).join("");
  }

  // ---------- filter / search ----------
  function storeMatches(store, q) {
    if (!q) return true;
    const hay = [
      store.name, store.category, store.subcategory, store.description,
      store.street, store.neighbourhood, store.landmark,
      store.owner_facts && store.owner_facts.full_address,
    ];
    for (const h of hay) {
      if (h && String(h).toLowerCase().includes(q)) return true;
    }
    for (const item of store.items || []) {
      if (item.display_name.toLowerCase().includes(q) || item.item_key.includes(q)) return true;
    }
    for (const tag of Object.keys(store.vibe_tags || {})) {
      if (tag.toLowerCase().includes(q)) return true;
    }
    for (const d of store.dietary_options || []) {
      if (d.toLowerCase().includes(q)) return true;
    }
    for (const r of store.reviews || []) {
      if (r.transcript && r.transcript.toLowerCase().includes(q)) return true;
    }
    return false;
  }

  function itemVotes(store, q) {
    return (store.items || [])
      .filter((i) => i.display_name.toLowerCase().includes(q) || i.item_key.includes(q))
      .reduce((sum, i) => sum + i.endorsement_count, 0);
  }

  function filterAndSortStores() {
    const cat = AppState.categoryFilter;
    const q = AppState.searchQuery.trim().toLowerCase();
    let list = AppState.stores.filter(
      (s) => cat === "all" || s.category === cat
    );
    list = list.filter((s) => storeMatches(s, q));
    list.sort((a, b) => {
      if (q) {
        const av = itemVotes(a, q);
        const bv = itemVotes(b, q);
        if (av !== bv) return bv - av;
      }
      if (a.endorsement_count !== b.endorsement_count) {
        return b.endorsement_count - a.endorsement_count;
      }
      return a.name.localeCompare(b.name);
    });
    return list;
  }

  function applyFilters() {
    const list = filterAndSortStores();
    renderStoreList(list);
    if (window.FergieMap) window.FergieMap.renderMapClusters(list);
    $("storeCount").textContent = `${list.length} of ${AppState.stores.length} shops`;
    if (AppState.selectedStoreId) {
      const stillVisible = list.some((s) => s.id === AppState.selectedStoreId);
      const sel = AppState.stores.find((s) => s.id === AppState.selectedStoreId);
      if (sel && stillVisible) renderStorefrontDrawer(sel);
      else showListMode();
    }
  }

  // ---------- store list ----------
  function renderStoreList(list) {
    const box = $("storeList");
    if (!list.length) {
      box.innerHTML = `<p class="muted">No shops match — try a different search or category.</p>`;
      return;
    }
    box.innerHTML = list.map((s) => {
      const top = (s.items || []).slice(0, 3);
      const icon = CATEGORY_ICONS[s.category] || CATEGORY_ICONS.other;
      const verified = s.owner_facts && s.owner_facts.claim_status === "verified";
      return `<article class="store-card ${AppState.selectedStoreId === s.id ? "selected" : ""}" data-store="${esc(s.id)}" tabindex="0">
        <div class="card-head">
          <div>
            <h3>${icon} ${esc(s.name)}</h3>
            <p class="card-sub">${esc([s.category, s.subcategory].filter(Boolean).join(" · ") || "Community storefront")}</p>
            <p class="card-sub">📍 ${esc([s.street, s.neighbourhood].filter(Boolean).join(" · ") || "Location not yet shared")}</p>
          </div>
          <span class="endorse-pill ${s.endorsement_count === 0 ? "zero" : ""}">✦ ${s.endorsement_count}</span>
        </div>
        ${top.length ? `<div class="top-items">${top.map((i) =>
          `<span class="item-chip">${esc(i.display_name)}<span class="count">+${i.endorsement_count}</span></span>`).join("")}</div>` : ""}
        ${verified ? `<div class="owner-flag">✓ Verified owner</div>` : ""}
      </article>`;
    }).join("");
  }

  // ---------- storefront drawer ----------
  function showListMode() {
    AppState.selectedStoreId = null;
    $("storefrontDrawer").classList.add("hidden");
    $("storeList").classList.remove("hidden");
    $("listHeader").classList.remove("hidden");
  }

  function renderStorefrontDrawer(store) {
    AppState.selectedStoreId = store.id;
    $("storeList").classList.add("hidden");
    $("listHeader").classList.add("hidden");
    const drawer = $("storefrontDrawer");
    drawer.classList.remove("hidden");

    const u = AppState.currentUser;
    const facts = store.owner_facts || {};
    const catLine = [store.category, store.subcategory].filter(Boolean).join(" · ");
    const icon = CATEGORY_ICONS[store.category] || CATEGORY_ICONS.other;

    let html = `<button class="back-link" id="backBtn" type="button">← All Fergie Shops</button>
      <h2>${icon} ${esc(store.name)}</h2>
      <p class="cat-sub">${esc(catLine || "Community storefront")}</p>
      <div class="endorse-line">
        <span class="endorse-pill ${store.endorsement_count === 0 ? "zero" : ""}">✦ ${store.endorsement_count === 0 ? "Be the first to endorse" : store.endorsement_count + " Community Endorsements"}</span>
      </div>
      <div class="drawer-actions">
        <button class="btn btn-primary" id="endorseShopBtn" type="button">🎙️ Endorse This Shop</button>
        <button class="btn" id="shareBtn" type="button">🔗 Share</button>
      </div>`;

    // 2. Description (only when present)
    if (store.description) {
      html += `<section><p>${esc(store.description)}</p></section>`;
    }

    // 3. Location bar (only when any location fact present)
    const fullAddress = facts.full_address;
    const hasLoc = fullAddress || store.street || store.neighbourhood || store.landmark;
    if (hasLoc) {
      const sep = fullAddress
        ? `📍 ${esc(fullAddress)}<span class="verified-flag">✓ Verified Address</span>`
        : `📍 ${esc([store.street, store.neighbourhood, store.landmark].filter(Boolean).join(" · "))}`;
      html += `<section><div class="loc-bar">${sep}</div></section>`;
    }

    // 4. Popular items (only when non-empty)
    if ((store.items || []).length) {
      html += `<section><h3>⭐ Community Favorites</h3><div class="items-list">${
        store.items.map((i) => {
          const quotes = (i.sample_quotes || []).slice(0, 3).map((q) => `<li>“${esc(q)}”</li>`).join("");
          return `<div class="item-row"><div class="row-head"><span>${esc(i.display_name)}</span><span class="votes">+${i.endorsement_count}</span></div>${
            quotes ? `<ul class="item-quotes">${quotes}</ul>` : ""}</div>`;
        }).join("")}</div></section>`;
    }

    // 5. Crowd attributes (only when present)
    const vibes = Object.keys(store.vibe_tags || {});
    const diets = store.dietary_options || [];
    if (store.price_level || vibes.length || diets.length) {
      html += `<section><h3>🌈 Vibe &amp; Amenities</h3><div class="attr-row">${
        store.price_level ? `<span class="price-badge">${esc(store.price_level)}</span>` : ""
      }${vibes.map((v) => `<span class="vibe-chip">${esc(v)} (${store.vibe_tags[v]})</span>`).join("")
      }${diets.map((d) => `<span class="diet-chip">🌱 ${esc(d)}</span>`).join("")}</div></section>`;
    }

    // 6. Owner facts (progressive; claim affordances by state)
    const ownerRows = [];
    if (facts.full_address) ownerRows.push(`📍 Address: ${esc(facts.full_address)}`);
    if (facts.hours_summary) ownerRows.push(`🕒 Hours: ${esc(facts.hours_summary)}`);
    if (facts.phone) ownerRows.push(`📞 Phone: ${esc(facts.phone)}`);
    const web = safeWebsiteUrl(facts.website);
    if (web) ownerRows.push(`🌐 <a href="${esc(web)}" target="_blank" rel="noopener noreferrer">${esc(web)}</a>`);
    if (facts.owner_note) ownerRows.push(`📢 Owner Note: ${esc(facts.owner_note)}`);
    let claimLine = "";
    if (facts.claim_status === "unclaimed") {
      claimLine = u && u.id !== "visitor" && !(u.roles || []).includes("visitor")
        ? `<button class="btn" id="claimBtn" type="button">Own this business? Claim it</button>`
        : `<p class="muted small">Own this business? Sign in to claim it.</p>`;
    } else if (facts.claim_status === "pending") {
      claimLine = `<p class="claim-pending">⏳ Ownership claim pending admin review</p>`;
    }
    const canEdit =
      u &&
      ((facts.claim_status === "verified" && facts.owner_user_id === u.id) ||
        (u.roles || []).includes("admin"));
    if (ownerRows.length || claimLine || canEdit) {
      html += `<section><h3>📋 Address, Hours &amp; Contact</h3>${
        ownerRows.map((r) => `<div class="owner-fact-row">${r}</div>`).join("")
      }${claimLine ? `<div class="claim-banner">${claimLine}</div>` : ""}${
        canEdit ? `<div class="drawer-actions"><button class="btn" id="editFactsBtn" type="button">✏️ Edit Address, Hours &amp; Contact</button></div>` : ""
      }</section>`;
    }

    // 7. Community reviews (only when present)
    if ((store.reviews || []).length) {
      html += `<section><h3>🗣️ Community Voice</h3>${
        store.reviews.map((r) => `<div class="review-card">
          <div class="review-head"><span>${esc(r.author_name)}</span><span>${esc(r.created_at)}</span></div>
          <p class="review-quote">“${esc(r.highlight_quote)}”</p>
          ${(r.items_mentioned || []).length ? `<div class="q-items">${r.items_mentioned.map((i) => `<span class="item-chip">${esc(i)}</span>`).join("")}</div>` : ""}
          ${(r.match_reasons || []).length ? `<ul class="review-reasons">${r.match_reasons.map((m) => `<li>${esc(m)}</li>`).join("")}</ul>` : ""}
        </div>`).join("")}</section>`;
    }

    drawer.innerHTML = html;

    $("backBtn").addEventListener("click", () => {
      history.replaceState(null, "", location.pathname + location.search);
      showListMode();
      applyFilters();
    });
    $("endorseShopBtn").addEventListener("click", () => window.Voice.open(store.id));
    $("shareBtn").addEventListener("click", async () => {
      const url = `${location.origin}/stores/${store.id}`;
      try {
        await navigator.clipboard.writeText(url);
        toast(`Copied link: ${url}`);
      } catch (e) {
        toast(url);
      }
    });
    const claimBtn = $("claimBtn");
    if (claimBtn) claimBtn.addEventListener("click", () => openClaimModal(store));
    const editFactsBtn = $("editFactsBtn");
    if (editFactsBtn) editFactsBtn.addEventListener("click", () => openOwnerModal(store));
  }

  // ---------- select store / deep link ----------
  function selectStorefront(storeId, opts = {}) {
    const store = AppState.stores.find((s) => s.id === storeId);
    if (!store) return;
    renderStorefrontDrawer(store);
    history.replaceState(null, "", "#store=" + encodeURIComponent(storeId));
    if (window.FergieMap && !opts.fromMap) {
      window.FergieMap.flyToStore(store.lat, store.lon, 16, store.id);
    }
  }

  function handleHash() {
    const m = (location.hash || "").match(/^#store=(.+)$/);
    if (m) {
      const id = decodeURIComponent(m[1]);
      if (AppState.stores.some((s) => s.id === id)) {
        selectStorefront(id, { fromList: true });
      }
    }
  }

  // ---------- owner modal ----------
  let ownerTargetStore = null;

  function openOwnerModal(store) {
    ownerTargetStore = store;
    const f = store.owner_facts || {};
    $("ofAddress").value = f.full_address || "";
    $("ofHours").value = f.hours_summary || "";
    $("ofPhone").value = f.phone || "";
    $("ofWebsite").value = f.website || "";
    $("ofNote").value = f.owner_note || "";
    $("ownerSaveStatus").textContent = "";
    $("ownerModal").classList.remove("hidden");
  }

  async function saveOwnerFacts(ev) {
    ev.preventDefault();
    if (!ownerTargetStore) return;
    const current = ownerTargetStore.owner_facts || {};
    const payload = {};
    const fields = [
      ["full_address", "ofAddress"],
      ["hours_summary", "ofHours"],
      ["phone", "ofPhone"],
      ["website", "ofWebsite"],
      ["owner_note", "ofNote"],
    ];
    for (const [key, inputId] of fields) {
      const val = $(inputId).value;
      const orig = current[key] || "";
      if (val !== orig) payload[key] = val === "" ? null : val;
    }
    if (!Object.keys(payload).length) {
      $("ownerSaveStatus").textContent = "Nothing changed.";
      return;
    }
    const res = await api(`/api/stores/${ownerTargetStore.id}/owner-facts`, {
      method: "PATCH",
      json: payload,
    });
    if (res.ok) {
      $("ownerSaveStatus").textContent = "Saved!";
      $("ownerModal").classList.add("hidden");
      await refresh();
      const updated = AppState.stores.find((s) => s.id === ownerTargetStore.id);
      if (updated) renderStorefrontDrawer(updated);
      toast("Owner facts updated.");
    } else {
      const detail = res.data && res.data.detail;
      $("ownerSaveStatus").textContent =
        typeof detail === "string" ? detail : `Save failed (${res.status}).`;
    }
  }

  // ---------- claim modal ----------
  let claimStore = null;

  function openClaimModal(store) {
    claimStore = store;
    $("claimNote").value = "I am the owner of this business in Fergie.";
    $("claimStatus").textContent = "";
    $("claimModal").classList.remove("hidden");
  }

  async function submitClaim(ev) {
    ev.preventDefault();
    if (!claimStore) return;
    const res = await api(`/api/stores/${claimStore.id}/claim`, {
      method: "POST",
      json: { note: $("claimNote").value },
    });
    if (res.ok) {
      $("claimModal").classList.add("hidden");
      await refresh();
      const updated = AppState.stores.find((s) => s.id === claimStore.id);
      if (updated) renderStorefrontDrawer(updated);
      toast("Claim submitted — an admin will review it.");
    } else {
      const detail = res.data && res.data.detail;
      $("claimStatus").textContent =
        typeof detail === "string" ? detail : `Claim failed (${res.status}).`;
    }
  }

  // ---------- admin queue ----------
  async function loadQueue() {
    const res = await api("/api/admin/queue?status=pending");
    if (!res.ok) {
      toast(res.status === 403 ? "Admin access required." : "Failed to load queue.");
      return;
    }
    const { items, pending_count } = res.data;
    $("queueCountBadge").textContent = `(pending: ${pending_count})`;
    $("pendingBadge").textContent = String(pending_count);
    if (!items.length) {
      $("queueList").innerHTML = `<p class="muted">Queue is empty — the town is fully moderated! 🎉</p>`;
    } else {
      $("queueList").innerHTML = items.map((item) => renderQueueItem(item)).join("");
      wireQueueDecisions();
    }
    $("adminModal").classList.remove("hidden");
  }

  function renderQueueItem(item) {
    if (item.kind === "claim") {
      const note = (item.payload && (item.payload.claim_note || item.payload.note)) || "";
      return `<div class="queue-item" data-qid="${esc(item.id)}">
        <div class="q-head">
          <span><span class="kind-tag claim">CLAIM</span> <strong>${esc(item.target_store_name)}</strong></span>
          <span class="who">by ${esc(item.submitter_name)} · ${esc(item.created_at)}</span>
        </div>
        <div class="q-details">🔑 Claim note: “${esc(note)}”</div>
        <div class="q-decision">
          <button class="btn btn-approve" data-decide="approved" type="button">✓ Approve</button>
          <button class="btn btn-reject" data-decide="rejected" type="button">✕ Reject</button>
        </div>
      </div>`;
    }
    const p = item.payload || {};
    const itemsRow = (p.endorsed_items || []).map((i) =>
      `<span class="item-chip">☕ ${esc(i.display_name)}<span class="count">+1</span></span>`).join("");
    const quotes = (p.endorsed_items || []).map((i) => `<li>“${esc(i.verbatim_quote)}” — ${esc(i.display_name)}</li>`).join("");
    const reasons = (p.cluster_match_reasons || []).map((r) => `<li>${esc(r)}</li>`).join("");
    const target = item.target_store_id
      ? `Matched: <strong>${esc(item.target_store_name)}</strong> (${esc(item.target_store_id)})`
      : `✦ New store discovery: <strong>${esc(p.store_name || item.target_store_name)}</strong>`;
    return `<div class="queue-item" data-qid="${esc(item.id)}">
      <div class="q-head">
        <span><span class="kind-tag recommendation">RECOMMENDATION</span> ${target}</span>
        <span class="who">by ${esc(item.submitter_name)} · ${esc(item.created_at)}</span>
      </div>
      <div class="q-details">“${esc(p.transcript || "")}”</div>
      ${itemsRow ? `<div class="q-items">${itemsRow}</div>` : ""}
      ${quotes ? `<ul class="review-reasons">${quotes}</ul>` : ""}
      ${reasons ? `<ul class="review-reasons">${reasons}</ul>` : ""}
      <div class="q-decision">
        <button class="btn btn-approve" data-decide="approved" type="button">✓ Approve</button>
        <button class="btn btn-reject" data-decide="rejected" type="button">✕ Reject</button>
      </div>
    </div>`;
  }

  function wireQueueDecisions() {
    document.querySelectorAll(".queue-item").forEach((el) => {
      el.querySelectorAll("[data-decide]").forEach((btn) => {
        btn.addEventListener("click", async () => {
          const qid = el.dataset.qid;
          const decision = btn.dataset.decide;
          const res = await api(`/api/admin/queue/${qid}/decide`, {
            method: "POST",
            json: { decision },
          });
          if (res.ok) {
            const updatedStore = res.data.storefront;
            if (updatedStore) {
              const idx = AppState.stores.findIndex((s) => s.id === updatedStore.id);
              if (idx >= 0) AppState.stores[idx] = updatedStore;
            }
            AppState.pendingQueueCount = res.data.pending_queue_count;
            toast(decision === "approved" ? "Approved & merged ✓" : "Rejected");
            applyFilters();
            if (AppState.selectedStoreId) {
              const sel = AppState.stores.find((s) => s.id === AppState.selectedStoreId);
              if (sel) renderStorefrontDrawer(sel);
            }
            await loadQueue(); // refresh list + counts
            await refresh();
          } else {
            toast(res.data && typeof res.data.detail === "string" ? res.data.detail : "Decision failed.");
          }
        });
      });
    });
  }

  // ---------- wiring ----------
  function wire() {
    $("searchInput").addEventListener("input", (ev) => {
      AppState.searchQuery = ev.target.value;
      applyFilters();
    });
    $("categoryPills").addEventListener("click", (ev) => {
      const pill = ev.target.closest("[data-cat]");
      if (!pill) return;
      AppState.categoryFilter = pill.dataset.cat;
      renderPills();
      applyFilters();
    });
    $("roleSwitcher").addEventListener("click", (ev) => {
      const btn = ev.target.closest("[data-login]");
      if (btn) switchRole(btn.dataset.login);
    });
    $("rateShopBtn").addEventListener("click", () => {
      if (!AppState.currentUser || AppState.currentUser.id === "visitor") {
        toast("Sign in as a demo resident to rate a shop.");
        return;
      }
      window.Voice.open(null);
    });
    $("adminQueueBtn").addEventListener("click", loadQueue);
    $("toggleHeatBtn").addEventListener("click", () => {
      const on = window.FergieMap.toggleHeatmap();
      $("toggleHeatBtn").textContent = on ? "🔥 Hide Heatmap" : "🔥 Toggle Heatmap";
    });
    $("recenterBtn").addEventListener("click", () => window.FergieMap.recenter());
    $("storeList").addEventListener("click", (ev) => {
      const card = ev.target.closest("[data-store]");
      if (card) selectStorefront(card.dataset.store, { fromList: true });
    });
    $("storeList").addEventListener("keydown", (ev) => {
      if (ev.key === "Enter") {
        const card = ev.target.closest("[data-store]");
        if (card) selectStorefront(card.dataset.store, { fromList: true });
      }
    });
    function closeModal(id) {
      if (id === "voiceModal" && window.Voice) window.Voice.close();
      else $(id).classList.add("hidden");
    }
    document.querySelectorAll(".close-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        closeModal(btn.dataset.close);
      });
    });
    document.querySelectorAll(".modal").forEach((modal) => {
      modal.addEventListener("click", (ev) => {
        if (ev.target === modal) closeModal(modal.id);
      });
    });
    document.addEventListener("keydown", (ev) => {
      if (ev.key === "Escape") {
        document.querySelectorAll(".modal:not(.hidden)").forEach((m) => closeModal(m.id));
      }
    });
    $("ownerFactsForm").addEventListener("submit", saveOwnerFacts);
    $("claimForm").addEventListener("submit", submitClaim);
    window.addEventListener("hashchange", handleHash);
  }

  async function init() {
    wire();
    window.Voice.wire();
    await refresh();
    window.FergieMap.initMap(AppState.town);
    applyFilters();
    handleHash();
  }

  return {
    init,
    refresh,
    toast,
    selectStorefront,
    applyFilters,
    AppState,
  };
})();

window.AppState = App.AppState;
window.App = App;
window.selectStorefront = App.selectStorefront;

document.addEventListener("DOMContentLoaded", () => App.init());
