/**
 * Unified Map Adapter for WhereIsTur.
 * Uses Apple MapKit JS when APPLE_MAPKIT_TOKEN is configured on the server,
 * and falls back to an Apple-styled Leaflet map for local development.
 */
class TurMapAdapter {
  static MODES = [
    { id: "day", label: "Day", shortLabel: "Day", icon: "☀️", appleType: "standard", appleScheme: "light", tileSource: "street" },
    { id: "muted", label: "Muted", shortLabel: "Muted", icon: "◐", appleType: "mutedStandard", appleScheme: "light", tileSource: "street" },
    { id: "night", label: "Night", shortLabel: "Night", icon: "🌙", appleType: "standard", appleScheme: "dark", tileSource: "street" },
    { id: "satellite", label: "Satellite", shortLabel: "Sat", icon: "🛰️", appleType: "hybrid", appleScheme: null, tileSource: "satellite" },
  ];

  static STORAGE_KEY = "whereistur_map_mode";

  static _getModeSpec(modeId) {
    return TurMapAdapter.MODES.find((m) => m.id === modeId) || TurMapAdapter.MODES[0];
  }

  constructor(containerId) {
    this.containerId = containerId;
    this.provider = null; // "apple_mapkit" | "fallback"
    this.map = null;
    this.marker = null;
    this.lastPosition = null;
    this.followMode = true;
    this.markerEl = null;
    this.viewerCountEl = null;
    this.trackEl = null;
    this.speedEl = null;
    this.arrowEl = null;
    this.currentNowPlaying = null;
    this.renderedLat = null;
    this.renderedLng = null;
    this.targetLat = null;
    this.targetLng = null;
    this.lastGlideAt = 0;
    this.isZooming = false;
    this.renderedHeading = 0;
    this.animFrameId = null;
    this.baseTileLayer = null;
    this.labelTileLayer = null;
    this.tileSourceKey = null;
    this.modeControls = [];
    this.mapMode = this._loadSavedMode();
  }

  _loadSavedMode() {
    try {
      const saved = localStorage.getItem(TurMapAdapter.STORAGE_KEY);
      if (saved && TurMapAdapter.MODES.some((m) => m.id === saved)) {
        return saved;
      }
    } catch {}
    return "day";
  }

  async init() {
    const res = await fetch("/api/config");
    const cfg = await res.json();

    if (cfg.mapkit_token) {
      try {
        await this._initAppleMapKit(cfg.mapkit_token);
        this.provider = "apple_mapkit";
        return this.provider;
      } catch (err) {
        console.warn("Apple MapKit JS failed to load, falling back:", err);
      }
    }

    await this._initLeafletFallback();
    this.provider = "fallback";
    return this.provider;
  }

  _buildMarkerElement() {
    const root = document.createElement("div");
    root.className = "tur-live-marker";

    const badge = document.createElement("div");
    badge.className = "tur-marker-badge";

    const viewers = document.createElement("div");
    viewers.className = "tur-marker-viewers";
    viewers.textContent = "👁 0";

    const track = document.createElement("div");
    track.className = "tur-marker-track hidden";

    const speed = document.createElement("div");
    speed.className = "tur-marker-speed";
    speed.textContent = "0 mph";

    badge.appendChild(viewers);
    badge.appendChild(track);
    badge.appendChild(speed);

    const arrowWrap = document.createElement("div");
    arrowWrap.className = "tur-marker-arrow-wrap";
    arrowWrap.innerHTML = `
      <span class="tur-marker-pulse"></span>
      <svg class="tur-marker-arrow" viewBox="0 0 24 24" fill="none">
        <path d="M12 2L19 20L12 16L5 20L12 2Z" fill="#0A84FF" stroke="#FFFFFF" stroke-width="1.8" stroke-linejoin="round"/>
      </svg>
    `;

    root.appendChild(badge);
    root.appendChild(arrowWrap);

    this.markerEl = root;
    this.viewerCountEl = viewers;
    this.trackEl = track;
    this.speedEl = speed;
    this.arrowEl = arrowWrap.querySelector(".tur-marker-arrow");
    return root;
  }

  _updateMarkerDOM({ speed_mph, heading, viewer_count, now_playing }) {
    if (!this.markerEl) return;
    if (typeof viewer_count === "number") {
      this.viewerCountEl.textContent = `👁 ${viewer_count}`;
    }
    if (now_playing !== undefined && this.trackEl) {
      const label = typeof now_playing === "string" ? now_playing.trim() : "";
      if (label) {
        this.trackEl.textContent = `🎵 ${label}`;
        this.trackEl.classList.remove("hidden");
      } else {
        this.trackEl.textContent = "";
        this.trackEl.classList.add("hidden");
      }
    }
    if (typeof speed_mph === "number") {
      this.speedEl.textContent = `${Math.max(0, speed_mph).toFixed(1)} mph`;
    }
    if (typeof heading === "number" && this.arrowEl) {
      // Shortest-angle rotation so crossing 0/360 never spins backwards
      const targetMod = ((heading % 360) + 360) % 360;
      const currentMod = ((this.renderedHeading % 360) + 360) % 360;
      let delta = targetMod - currentMod;
      if (delta > 180) delta -= 360;
      if (delta < -180) delta += 360;
      this.renderedHeading += delta;
      this.arrowEl.style.transform = `rotate(${this.renderedHeading.toFixed(1)}deg)`;
    }
  }

  async _initAppleMapKit(token) {
    await this._loadScript("https://cdn.apple-mapkit.com/mk/5.x.x/mapkit.js");
    mapkit.init({
      authorizationCallback: (done) => done(token),
    });

    const container = document.getElementById(this.containerId);
    const spec = TurMapAdapter._getModeSpec(this.mapMode);
    this.provider = "apple_mapkit";
    this.map = new mapkit.Map(container, {
      mapType: spec.appleType,
      colorScheme: spec.appleScheme || mapkit.Map.ColorSchemes.Light,
      showsCompass: mapkit.FeatureVisibility.Adaptive,
      showsScale: mapkit.FeatureVisibility.Hidden,
      showsUserLocation: false,
    });
    this._applyMapMode();

    this.map.addEventListener("region-change-start", () => {
      // Allow manual pan without snapping until user taps Re-center
    });
  }

  async _initLeafletFallback() {
    this._loadStylesheet("https://unpkg.com/leaflet@1.9.4/dist/leaflet.css");
    await this._loadScript("https://unpkg.com/leaflet@1.9.4/dist/leaflet.js");

    this.provider = "fallback";
    this.map = L.map(this.containerId, {
      zoomControl: false,
      attributionControl: false,
    }).setView([39.0438, -77.4874], 13);

    this._applyMapMode();

    this.map.on("dragstart", () => {
      this.followMode = false;
    });

    this.map.on("zoomstart", () => {
      this.isZooming = true;
    });

    this.map.on("zoomend", () => {
      this.isZooming = false;
    });
  }

  setMapMode(modeId) {
    const spec = TurMapAdapter._getModeSpec(modeId);
    this.mapMode = spec.id;
    try {
      localStorage.setItem(TurMapAdapter.STORAGE_KEY, spec.id);
    } catch {}
    this._applyMapMode();
    this._syncModeControls();
  }

  _applyMapMode() {
    const spec = TurMapAdapter._getModeSpec(this.mapMode);
    const container = document.getElementById(this.containerId);
    if (container) {
      for (const mode of TurMapAdapter.MODES) {
        container.classList.toggle(`map-mode-${mode.id}`, mode.id === spec.id);
      }
    }

    if (!this.map) return;

    if (this.provider === "apple_mapkit") {
      this.map.mapType = spec.appleType;
      if (spec.appleScheme) {
        this.map.colorScheme = spec.appleScheme;
      }
      return;
    }

    if (this.provider === "fallback" || typeof L !== "undefined") {
      if (this.tileSourceKey === spec.tileSource && this.baseTileLayer) {
        return;
      }
      if (this.baseTileLayer) {
        this.map.removeLayer(this.baseTileLayer);
        this.baseTileLayer = null;
      }
      if (this.labelTileLayer) {
        this.map.removeLayer(this.labelTileLayer);
        this.labelTileLayer = null;
      }

      if (spec.tileSource === "satellite") {
        this.baseTileLayer = L.tileLayer(
          "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
          { maxZoom: 19, maxNativeZoom: 18 }
        ).addTo(this.map);
        this.labelTileLayer = L.tileLayer(
          "https://server.arcgisonline.com/ArcGIS/rest/services/Reference/World_Boundaries_and_Places/MapServer/tile/{z}/{y}/{x}",
          { maxZoom: 19, maxNativeZoom: 16 }
        ).addTo(this.map);
      } else {
        this.baseTileLayer = L.tileLayer(
          "https://server.arcgisonline.com/ArcGIS/rest/services/World_Street_Map/MapServer/tile/{z}/{y}/{x}",
          { maxZoom: 19 }
        ).addTo(this.map);
      }
      this.tileSourceKey = spec.tileSource;
    }
  }

  mountModeControl(container) {
    if (!container) return;
    container.innerHTML = "";

    const trigger = document.createElement("button");
    trigger.type = "button";
    trigger.className = "hud-btn map-mode-trigger";
    trigger.setAttribute("aria-haspopup", "true");
    trigger.setAttribute("aria-expanded", "false");

    const menu = document.createElement("div");
    menu.className = "map-mode-menu hidden";
    menu.setAttribute("role", "menu");

    const optionButtons = TurMapAdapter.MODES.map((mode) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "map-mode-option";
      btn.setAttribute("role", "menuitemradio");
      btn.dataset.mode = mode.id;
      btn.innerHTML = `<span class="map-mode-opt-left"><span>${mode.icon}</span><span>${mode.label}</span></span><span class="map-mode-check">✓</span>`;
      btn.addEventListener("click", (e) => {
        e.stopPropagation();
        this.setMapMode(mode.id);
        this._closeAllModeMenus();
      });
      menu.appendChild(btn);
      return btn;
    });

    trigger.addEventListener("click", (e) => {
      e.stopPropagation();
      const willOpen = menu.classList.contains("hidden");
      this._closeAllModeMenus();
      if (willOpen) {
        menu.classList.remove("hidden");
        trigger.setAttribute("aria-expanded", "true");
      }
    });

    container.appendChild(trigger);
    container.appendChild(menu);

    const record = { container, trigger, menu, optionButtons };
    this.modeControls.push(record);
    this._syncModeControls();

    if (!this._boundOutsideClose) {
      this._boundOutsideClose = true;
      document.addEventListener("click", () => this._closeAllModeMenus());
    }
  }

  _closeAllModeMenus() {
    for (const ctrl of this.modeControls) {
      ctrl.menu.classList.add("hidden");
      ctrl.trigger.setAttribute("aria-expanded", "false");
    }
  }

  _syncModeControls() {
    const spec = TurMapAdapter._getModeSpec(this.mapMode);
    for (const ctrl of this.modeControls) {
      ctrl.trigger.textContent = `${spec.icon} ${spec.shortLabel}`;
      for (const btn of ctrl.optionButtons) {
        const active = btn.dataset.mode === spec.id;
        btn.classList.toggle("active", active);
        btn.setAttribute("aria-checked", active ? "true" : "false");
      }
    }
  }

  showPreview(center) {
    if (!this.map || !center) return;
    const { lat, lng } = center;
    if (typeof lat !== "number" || typeof lng !== "number") return;
    if (this.provider === "apple_mapkit") {
      const coord = new mapkit.Coordinate(lat, lng);
      this.map.region = new mapkit.CoordinateRegion(coord, new mapkit.CoordinateSpan(0.06, 0.06));
    } else if (this.provider === "fallback") {
      this.map.invalidateSize();
      this.map.setView([lat, lng], 12, { animate: false });
    }
  }

  updatePosition({ lat, lng, speed_mph = 0, heading = 0, viewer_count = 0, now_playing }) {
    if (now_playing !== undefined) {
      this.currentNowPlaying = now_playing || null;
    }
    const effectiveTrack = this.currentNowPlaying;
    this.lastPosition = { lat, lng, speed_mph, heading, viewer_count, now_playing: effectiveTrack };

    if (!this.map) return;

    if (this.provider === "apple_mapkit") {
      const coord = new mapkit.Coordinate(lat, lng);
      if (!this.marker) {
        const el = this._buildMarkerElement();
        this._updateMarkerDOM({ speed_mph, heading, viewer_count, now_playing: effectiveTrack });
        this.marker = new mapkit.Annotation(coord, () => el, {
          anchorOffset: new DOMPoint(0, -10),
        });
        this.map.addAnnotation(this.marker);
        const span = new mapkit.CoordinateSpan(0.02, 0.02);
        this.map.region = new mapkit.CoordinateRegion(coord, span);
      } else {
        this.marker.coordinate = coord;
        this._updateMarkerDOM({ speed_mph, heading, viewer_count, now_playing: effectiveTrack });
        if (this.followMode) {
          this.map.setCenterAnimated(coord, true);
        }
      }
    } else if (this.provider === "fallback") {
      if (!this.marker) {
        this.map.invalidateSize();
        const el = this._buildMarkerElement();
        this.renderedLat = lat;
        this.renderedLng = lng;
        this._updateMarkerDOM({ speed_mph, heading, viewer_count, now_playing: effectiveTrack });
        const icon = L.divIcon({
          className: "",
          html: el,
          iconSize: [0, 0],
          iconAnchor: [0, 0],
        });
        this.marker = L.marker([lat, lng], { icon }).addTo(this.map);
        this.map.setView([lat, lng], 15, { animate: false });
      } else {
        this._updateMarkerDOM({ speed_mph, heading, viewer_count, now_playing: effectiveTrack });
        this._glideMarkerTo(lat, lng);
      }
    }
  }

  _glideMarkerTo(targetLat, targetLng) {
    if (this.renderedLat === null || this.renderedLng === null) {
      this.renderedLat = targetLat;
      this.renderedLng = targetLng;
      this.targetLat = targetLat;
      this.targetLng = targetLng;
      this.marker.setLatLng([targetLat, targetLng]);
      return;
    }

    // Ignore duplicate target updates (e.g. compass-only ticks) so active glide isn't reset
    if (
      this.targetLat !== null &&
      Math.abs(targetLat - this.targetLat) < 1e-7 &&
      Math.abs(targetLng - this.targetLng) < 1e-7
    ) {
      return;
    }

    const startLat = this.renderedLat;
    const startLng = this.renderedLng;
    const dLat = targetLat - startLat;
    const dLng = targetLng - startLng;

    // Skip animation for tiny sub-meter jitter
    if (Math.abs(dLat) < 1e-6 && Math.abs(dLng) < 1e-6) {
      return;
    }

    this.targetLat = targetLat;
    this.targetLng = targetLng;

    if (this.animFrameId !== null) {
      cancelAnimationFrame(this.animFrameId);
      this.animFrameId = null;
    }

    const nowTs = performance.now();
    const dtMs = this.lastGlideAt > 0 ? nowTs - this.lastGlideAt : 900;
    this.lastGlideAt = nowTs;
    // Match or slightly exceed GPS update interval so consecutive glides overlap seamlessly
    const durationMs = Math.min(1400, Math.max(450, dtMs * 1.1));
    const startTime = nowTs;

    const step = (now) => {
      const elapsed = now - startTime;
      const t = Math.min(1, elapsed / durationMs);
      // Mostly linear glide with soft start/end cushion (prevents teleport surges)
      const eased = t * 0.85 + (0.5 - 0.5 * Math.cos(Math.PI * t)) * 0.15;

      this.renderedLat = startLat + dLat * eased;
      this.renderedLng = startLng + dLng * eased;

      if (this.marker) {
        this.marker.setLatLng([this.renderedLat, this.renderedLng]);
      }
      if (this.followMode && !this.isZooming && this.map) {
        this.map.setView([this.renderedLat, this.renderedLng], this.map.getZoom(), {
          animate: false,
        });
      }

      if (t < 1) {
        this.animFrameId = requestAnimationFrame(step);
      } else {
        this.renderedLat = targetLat;
        this.renderedLng = targetLng;
        this.animFrameId = null;
      }
    };

    this.animFrameId = requestAnimationFrame(step);
  }

  updateViewerCount(viewer_count) {
    if (this.lastPosition) {
      this.lastPosition.viewer_count = viewer_count;
    }
    this._updateMarkerDOM({ viewer_count });
  }

  updateNowPlaying(nowPlaying) {
    this.currentNowPlaying = nowPlaying || null;
    if (this.lastPosition) {
      this.lastPosition.now_playing = this.currentNowPlaying;
    }
    this._updateMarkerDOM({ now_playing: this.currentNowPlaying });
  }

  recenter() {
    this.followMode = true;
    if (!this.lastPosition || !this.map) return;
    const { lat, lng } = this.lastPosition;
    if (this.provider === "apple_mapkit") {
      this.map.setCenterAnimated(new mapkit.Coordinate(lat, lng), true);
    } else if (this.provider === "fallback") {
      this.map.setView([lat, lng], Math.max(this.map.getZoom(), 15), { animate: true });
    }
  }

  clearMarker() {
    if (this.animFrameId !== null) {
      cancelAnimationFrame(this.animFrameId);
      this.animFrameId = null;
    }
    this.renderedLat = null;
    this.renderedLng = null;
    this.targetLat = null;
    this.targetLng = null;
    this.lastGlideAt = 0;
    this.isZooming = false;
    if (!this.marker || !this.map) return;
    if (this.provider === "apple_mapkit") {
      this.map.removeAnnotation(this.marker);
    } else if (this.provider === "fallback") {
      this.map.removeLayer(this.marker);
    }
    this.marker = null;
    this.markerEl = null;
    this.viewerCountEl = null;
    this.trackEl = null;
    this.speedEl = null;
    this.arrowEl = null;
    this.currentNowPlaying = null;
    this.lastPosition = null;
  }

  _loadScript(src) {
    return new Promise((resolve, reject) => {
      if (document.querySelector(`script[src="${src}"]`)) {
        resolve();
        return;
      }
      const s = document.createElement("script");
      s.src = src;
      s.crossOrigin = "anonymous";
      s.onload = resolve;
      s.onerror = reject;
      document.head.appendChild(s);
    });
  }

  _loadStylesheet(href) {
    if (document.querySelector(`link[href="${href}"]`)) return;
    const l = document.createElement("link");
    l.rel = "stylesheet";
    l.href = href;
    document.head.appendChild(l);
  }
}

window.TurMapAdapter = TurMapAdapter;
