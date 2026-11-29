/**
 * Unified Map Adapter for WhereIsTur.
 * Uses Apple MapKit JS when APPLE_MAPKIT_TOKEN is configured on the server,
 * and falls back to an Apple-styled Leaflet map for local development.
 */
class TurMapAdapter {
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
    this.map = new mapkit.Map(container, {
      colorScheme: mapkit.Map.ColorSchemes.Dark,
      showsCompass: mapkit.FeatureVisibility.Adaptive,
      showsScale: mapkit.FeatureVisibility.Hidden,
      showsUserLocation: false,
    });

    this.map.addEventListener("region-change-start", () => {
      // Allow manual pan without snapping until user taps Re-center
    });
  }

  async _initLeafletFallback() {
    this._loadStylesheet("https://unpkg.com/leaflet@1.9.4/dist/leaflet.css");
    await this._loadScript("https://unpkg.com/leaflet@1.9.4/dist/leaflet.js");

    this.map = L.map(this.containerId, {
      zoomControl: false,
      attributionControl: false,
    }).setView([39.0438, -77.4874], 13);

    L.tileLayer("https://server.arcgisonline.com/ArcGIS/rest/services/World_Street_Map/MapServer/tile/{z}/{y}/{x}", {
      maxZoom: 19,
    }).addTo(this.map);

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
