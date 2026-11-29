/* Interactive Leaflet map: vendored assets, CartoDB Positron No-Labels tiles,
 * scaled cluster bubbles, heatmap underlay, bi-directional sync, deep links. */
"use strict";

const FergieMap = (() => {
  let map = null;
  let markerLayer = null;
  let heatLayer = null;
  let heatEnabled = false;
  let town = { map_center: { lat: 43.705, lon: -80.377 }, default_zoom: 15 };
  let allMarkers = new Map(); // store_id -> marker
  let currentStores = [];

  const CATEGORY_ICONS = {
    "food-drink": "🍽️",
    "shopping": "🛍️",
    "home-trades": "🔧",
    "health": "🩺",
    "personal-care": "💇",
    "professional": "💼",
    "arts-culture": "🎭",
    "farms-markets": "🌾",
    "lodging-tourism": "🛏️",
    "auto-transport": "🚗",
    "community": "🏛️",
    "pets": "🐾",
    "other": "📍",
  };

  function esc(str) {
    return String(str == null ? "" : str).replace(/[&<>"']/g, (c) => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
    }[c]));
  }

  function iconFor(store) {
    return CATEGORY_ICONS[store.category] || CATEGORY_ICONS.other;
  }

  function clusterSize(count) {
    return Math.round(28 + Math.min(36, Math.sqrt(count) * 8));
  }

  function markerHtml(store) {
    if (store.endorsement_count >= 1) {
      const size = clusterSize(store.endorsement_count);
      return `<div class="cluster-marker" style="width:${size}px;height:${size}px;line-height:${Math.max(1, Math.floor(size / 44))};">
        <span class="cat">${iconFor(store)}</span>
        <span class="n">${store.endorsement_count}</span>
      </div>`;
    }
    return `<div class="pin-marker" title="${esc(store.name)}"><span>${iconFor(store)}</span></div>`;
  }

  function heatPoints(stores) {
    return stores
      .filter((s) => s.endorsement_count >= 1)
      .map((s) => [
        s.lat,
        s.lon,
        Math.min(1.0, Math.max(0.25, s.endorsement_count / 10)),
      ]);
  }

  function ensureHeatLayer(stores) {
    const initial = heatPoints(stores);
    heatLayer = L.heatLayer(initial, {
      radius: 28,
      blur: 22,
      maxZoom: 17,
      minOpacity: 0.25,
      gradient: {
        0.25: "#cfe6b8",
        0.45: "#93c465",
        0.65: "#f0b23f",
        0.85: "#e2691e",
        1.0: "#a33b2e",
      },
    });
  }

  function renderMapClusters(filteredStores) {
    if (!map) return;
    currentStores = filteredStores;
    if (markerLayer) markerLayer.remove();
    markerLayer = L.layerGroup().addTo(map);
    allMarkers.clear();
    const existingIds = new Set();
    for (const store of filteredStores) {
      existingIds.add(store.id);
      const marker = L.marker([store.lat, store.lon], {
        icon: L.divIcon({
          className: "",
          html: markerHtml(store),
          iconSize: null,
        }),
        title: `${store.name} — ${store.endorsement_count} endorsement(s)`,
        riseOnHover: true,
      });
      marker.bindPopup(
        `<strong>${esc(store.name)}</strong><br>${store.endorsement_count} community endorsement(s)`
      );
      marker.on("click", () => {
        if (typeof window.selectStorefront === "function") {
          window.selectStorefront(store.id, { fromMap: true });
        }
      });
      marker.addTo(markerLayer);
      allMarkers.set(store.id, marker);
    }
    if (heatEnabled && heatLayer) {
      heatLayer.setLatLngs(heatPoints(filteredStores));
    }
  }

  function toggleHeatmap() {
    heatEnabled = !heatEnabled;
    if (!map) return heatEnabled;
    if (heatEnabled) {
      ensureHeatLayer(currentStores.length ? currentStores : window.AppState?.stores || []);
      // Insert BELOW the clickable markers: add first, then re-add markerLayer on top.
      if (markerLayer) markerLayer.remove();
      heatLayer.addTo(map);
      if (markerLayer) markerLayer.addTo(map);
    } else if (heatLayer && map.hasLayer(heatLayer)) {
      map.removeLayer(heatLayer);
      // Live-updating on next render too: renderMapClusters refreshes latlngs.
    }
    return heatEnabled;
  }

  function recenter(opt_zoom) {
    if (!map) return;
    map.flyTo(
      [town.map_center.lat, town.map_center.lon],
      opt_zoom || town.default_zoom || 15,
      { duration: 0.6 }
    );
  }

  function flyToStore(lat, lon, opt_zoom, id) {
    if (!map) return;
    const targetZoom = typeof opt_zoom === "number" ? opt_zoom : 16;
    map.flyTo([lat, lon], targetZoom, { duration: 0.6 });
    if (id !== undefined && allMarkers.has(id)) {
      try { allMarkers.get(id).openPopup(); } catch (e) { /* non-fatal */ }
    }
  }

  function initMap(townInfo) {
    if (typeof L === "undefined") {
      document.getElementById("mapFallback").textContent =
        "Map library failed to load — store list and search still work.";
      return null;
    }
    if (townInfo) town = townInfo;
    map = L.map("fergieMap", {
      center: [town.map_center.lat, town.map_center.lon],
      zoom: town.default_zoom || 15,
      minZoom: 13,
      maxZoom: 18,
      zoomControl: true,
    });
    L.tileLayer(
      "/api/tiles/{z}/{x}/{y}{r}.png",
      {
        maxZoom: 19,
        attribution:
          '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors &copy; <a href="https://carto.com/attributions">CARTO</a>',
      }
    ).addTo(map);
    markerLayer = L.layerGroup().addTo(map);
    return map;
  }

  function isHeatEnabled() {
    return heatEnabled;
  }

  return {
    initMap,
    renderMapClusters,
    toggleHeatmap,
    recenter,
    flyToStore,
    isHeatEnabled,
    get map() {
      return map;
    },
  };
})();

window.FergieMap = FergieMap;
