(() => {
  const authScreen = document.getElementById("tur-auth-screen");
  const authForm = document.getElementById("tur-auth-form");
  const secretInput = document.getElementById("tur-secret-input");
  const authError = document.getElementById("tur-auth-error");

  const hudLeft = document.getElementById("tur-hud-left");
  const hudRight = document.getElementById("tur-hud-right");
  const turSheet = document.getElementById("tur-sheet");
  const viewerCountEl = document.getElementById("tur-viewer-count");
  const statusText = document.getElementById("tur-status-text");

  const btnOn = document.getElementById("btn-track-on");
  const btnOff = document.getElementById("btn-track-off");
  const btnSim = document.getElementById("btn-sim-drive");
  const btnOwnTracksSetup = document.getElementById("btn-owntracks-setup");
  const ownTracksModal = document.getElementById("owntracks-modal");
  const ownTracksUrlInput = document.getElementById("owntracks-url-input");
  const ownTracksDeepLink = document.getElementById("owntracks-deep-link");
  const ownTracksDownloadLink = document.getElementById("owntracks-download-link");
  const ownTracksCopyBtn = document.getElementById("owntracks-copy-btn");
  const ownTracksCloseBtn = document.getElementById("owntracks-close-btn");
  const recenterBtn = document.getElementById("tur-recenter-btn");

  const notificationsList = document.getElementById("notifications-list");
  const regionsList = document.getElementById("regions-list");
  const toastContainer = document.getElementById("toast-container");

  const mapAdapter = new TurMapAdapter("tur-map");
  let mapInitialized = false;
  let ws = null;
  let turSecret = new URLSearchParams(location.search).get("secret") || sessionStorage.getItem("tur_secret") || "";
  let trackingEnabled = false;
  let geoWatchId = null;
  let simTimer = null;
  let currentViewerCount = 0;
  let compassHeading = null;
  let compassListening = false;
  let latestGPS = null;
  let lastCompassSentAt = 0;
  let speedAnchorFix = null; // { lat, lng, timestamp } over >=1.5s window
  let smoothedSpeedMph = 0;

  // Demo route in Northern Virginia (Leesburg -> Ashburn -> Reston) for desktop testing
  const demoRoute = [
    { lat: 39.1157, lng: -77.5636, speed_mph: 34, heading: 118 },
    { lat: 39.0920, lng: -77.5280, speed_mph: 47, heading: 122 },
    { lat: 39.0438, lng: -77.4874, speed_mph: 52, heading: 125 },
    { lat: 39.0050, lng: -77.4210, speed_mph: 45, heading: 115 },
    { lat: 38.9586, lng: -77.3570, speed_mph: 28, heading: 110 },
  ];
  let simStep = 0;

  async function verifyAndUnlock(secret) {
    authError.textContent = "";
    try {
      const res = await fetch("/api/tur/auth", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ secret }),
      });
      if (!res.ok) {
        authError.textContent = "Invalid broadcaster passcode.";
        sessionStorage.removeItem("tur_secret");
        return;
      }
      turSecret = secret;
      sessionStorage.setItem("tur_secret", secret);
      authScreen.classList.add("hidden");
      hudLeft.classList.remove("hidden");
      hudRight.classList.remove("hidden");
      turSheet.classList.remove("hidden");

      if (!mapInitialized) {
        await mapAdapter.init();
        mapInitialized = true;
      }
      connectTurSocket();
    } catch {
      authError.textContent = "Unable to connect to server.";
    }
  }

  function connectTurSocket() {
    if (ws) ws.close();
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    ws = new WebSocket(`${proto}//${location.host}/ws/tur?secret=${encodeURIComponent(turSecret)}`);

    ws.onmessage = (event) => {
      const msg = JSON.parse(event.data);
      if (msg.type === "state_sync") {
        trackingEnabled = msg.tracking_enabled;
        updateTrackingUI();
        setViewerCount(msg.viewer_count);
        renderNotifications(msg.notifications || []);
        renderRegions(msg.recent_regions || []);
      } else if (msg.type === "viewer_count") {
        setViewerCount(msg.viewer_count);
      } else if (msg.type === "viewer_joined") {
        setViewerCount(msg.viewer_count);
        showToast(`🔔 Viewer joined from ${msg.region}`);
        prependNotification(msg.region);
        renderRegions(msg.recent_regions || []);
      } else if (msg.type === "tur_location_ack") {
        if (trackingEnabled) {
          const extras = [];
          if (typeof msg.speed_mph === "number") extras.push(`${msg.speed_mph.toFixed(1)} mph`);
          if (typeof msg.heading === "number") extras.push(`${Math.round(msg.heading)}°`);
          if (msg.update_count) extras.push(`#${msg.update_count}`);
          statusText.textContent = extras.length
            ? `Live in ${msg.state_code} • ${extras.join(" • ")}`
            : `Live in ${msg.state_code}`;
        }
      }
    };

    ws.onclose = () => {
      setTimeout(() => {
        if (turSecret) connectTurSocket();
      }, 2500);
    };
  }

  function setViewerCount(count) {
    currentViewerCount = count;
    viewerCountEl.textContent = String(count);
    mapAdapter.updateViewerCount(count);
  }

  function updateTrackingUI() {
    if (trackingEnabled) {
      btnOn.classList.add("active-on");
      btnOff.classList.remove("active-off");
      statusText.textContent = "Location sharing active";
    } else {
      btnOn.classList.remove("active-on");
      btnOff.classList.add("active-off");
      statusText.textContent = "Location sharing disabled";
      stopGPSWatch();
      stopCompassWatch();
      stopSimulator();
      latestGPS = null;
      speedAnchorFix = null;
      smoothedSpeedMph = 0;
      mapAdapter.clearMarker();
    }
  }

  function sendTrackingState(enabled) {
    trackingEnabled = enabled;
    updateTrackingUI();
    if (ws && ws.readyState === WebSocket.OPEN) {
      ws.send(JSON.stringify({ type: "set_tracking", enabled }));
    }
    if (enabled) {
      startCompassWatch();
      startGPSWatch();
    }
  }

  function sendLocationUpdate({ lat, lng, speed_mph, heading }) {
    if (!trackingEnabled) return;
    mapAdapter.updatePosition({
      lat,
      lng,
      speed_mph,
      heading,
      viewer_count: currentViewerCount,
    });
    if (ws && ws.readyState === WebSocket.OPEN) {
      ws.send(
        JSON.stringify({
          type: "location_update",
          lat,
          lng,
          speed_mph,
          heading,
        })
      );
    }
  }

  function handleOrientation(event) {
    let heading = null;
    if (typeof event.webkitCompassHeading === "number" && !Number.isNaN(event.webkitCompassHeading)) {
      // iOS Safari magnetic compass heading (0 = North, 90 = East)
      heading = event.webkitCompassHeading;
    } else if (event.absolute === true && typeof event.alpha === "number") {
      // Android / W3C absolute orientation
      heading = (360 - event.alpha) % 360;
    } else if (typeof event.alpha === "number") {
      heading = (360 - event.alpha) % 360;
    }

    if (heading === null || Number.isNaN(heading)) return;
    compassHeading = (heading + 360) % 360;

    if (!trackingEnabled || simTimer || !latestGPS) return;
    const now = Date.now();
    if (now - lastCompassSentAt >= 250) {
      lastCompassSentAt = now;
      sendLocationUpdate({
        lat: latestGPS.lat,
        lng: latestGPS.lng,
        speed_mph: latestGPS.speed_mph,
        heading: compassHeading,
      });
    }
  }

  async function startCompassWatch() {
    if (compassListening || typeof window.DeviceOrientationEvent === "undefined") return;
    try {
      if (typeof DeviceOrientationEvent.requestPermission === "function") {
        const perm = await DeviceOrientationEvent.requestPermission();
        if (perm !== "granted") return;
      }
      window.addEventListener("deviceorientationabsolute", handleOrientation, true);
      window.addEventListener("deviceorientation", handleOrientation, true);
      compassListening = true;
    } catch {
      // Compass permission denied or unavailable; falls back to GPS heading
    }
  }

  function stopCompassWatch() {
    if (!compassListening) return;
    window.removeEventListener("deviceorientationabsolute", handleOrientation, true);
    window.removeEventListener("deviceorientation", handleOrientation, true);
    compassListening = false;
  }

  function haversineMeters(lat1, lng1, lat2, lng2) {
    const dLat = ((lat2 - lat1) * Math.PI) / 180;
    const dLng = ((lng2 - lng1) * Math.PI) / 180;
    const a =
      Math.sin(dLat / 2) ** 2 +
      Math.cos((lat1 * Math.PI) / 180) *
        Math.cos((lat2 * Math.PI) / 180) *
        Math.sin(dLng / 2) ** 2;
    return 6371000 * 2 * Math.atan2(Math.sqrt(a), Math.sqrt(1 - a));
  }

  function computeSmoothSpeedMph(pos, nowMs) {
    const { latitude: lat, longitude: lng, speed, accuracy } = pos.coords;
    const deviceMph = speed != null && speed >= 0 ? speed * 2.23694 : null;

    let windowCalcMph = null;
    if (!speedAnchorFix) {
      speedAnchorFix = { lat, lng, timestamp: nowMs };
    } else {
      const dtSec = (nowMs - speedAnchorFix.timestamp) / 1000;
      if (dtSec >= 1.5) {
        const distM = haversineMeters(speedAnchorFix.lat, speedAnchorFix.lng, lat, lng);
        const noiseFloorM = Math.min(8, Math.max(2.0, (accuracy || 10) * 0.25));
        windowCalcMph = distM < noiseFloorM && (deviceMph === null || deviceMph < 0.8)
          ? 0
          : (distM / dtSec) * 2.23694;
        speedAnchorFix = { lat, lng, timestamp: nowMs };
      }
    }

    // Prefer Doppler hardware speed when present; blend with >=1.5s distance window
    let instantMph = smoothedSpeedMph;
    if (deviceMph !== null && windowCalcMph !== null) {
      instantMph = deviceMph * 0.7 + windowCalcMph * 0.3;
    } else if (deviceMph !== null) {
      instantMph = deviceMph;
    } else if (windowCalcMph !== null) {
      instantMph = windowCalcMph;
    }

    smoothedSpeedMph = smoothedSpeedMph * 0.4 + instantMph * 0.6;
    if (smoothedSpeedMph < 0.4) smoothedSpeedMph = 0;
    return Math.round(smoothedSpeedMph * 10) / 10;
  }

  function startGPSWatch() {
    if (simTimer) return;
    if (!navigator.geolocation) {
      statusText.textContent = "No browser GPS — use Demo Drive";
      return;
    }
    stopGPSWatch();
    speedAnchorFix = null;
    smoothedSpeedMph = 0;
    geoWatchId = navigator.geolocation.watchPosition(
      (pos) => {
        const now = typeof pos.timestamp === "number" ? pos.timestamp : Date.now();
        const lat = pos.coords.latitude;
        const lng = pos.coords.longitude;
        const speedMph = computeSmoothSpeedMph(pos, now);

        const gpsHeading = pos.coords.heading != null && !Number.isNaN(pos.coords.heading)
          ? pos.coords.heading : 0;
        const heading = compassHeading !== null ? compassHeading : gpsHeading;
        latestGPS = { lat, lng, speed_mph: speedMph };
        sendLocationUpdate({ lat, lng, speed_mph: speedMph, heading });
      },
      () => {
        statusText.textContent = "GPS unavailable — try Demo Drive";
      },
      { enableHighAccuracy: true, maximumAge: 0, timeout: 5000 }
    );
  }

  function stopGPSWatch() {
    if (geoWatchId !== null && navigator.geolocation) {
      navigator.geolocation.clearWatch(geoWatchId);
      geoWatchId = null;
    }
  }

  function toggleSimulator() {
    if (simTimer) {
      stopSimulator();
      if (trackingEnabled) startGPSWatch();
      return;
    }
    stopGPSWatch();
    if (!trackingEnabled) {
      sendTrackingState(true);
    }
    btnSim.classList.add("active");
    btnSim.textContent = "Stop Demo";

    const pushPoint = () => {
      const pt = demoRoute[simStep % demoRoute.length];
      simStep += 1;
      sendLocationUpdate(pt);
    };
    pushPoint();
    simTimer = setInterval(pushPoint, 3000);
  }

  function stopSimulator() {
    if (simTimer) {
      clearInterval(simTimer);
      simTimer = null;
    }
    btnSim.classList.remove("active");
    btnSim.textContent = "Demo Drive (VA)";
  }

  function showToast(text) {
    const el = document.createElement("div");
    el.className = "toast";
    el.textContent = text;
    toastContainer.appendChild(el);
    setTimeout(() => {
      el.remove();
    }, 4000);
  }

  function prependNotification(region) {
    const empty = notificationsList.querySelector(".activity-empty");
    if (empty) empty.remove();
    const li = document.createElement("li");
    li.textContent = `🔔 Viewer joined from ${region}`;
    notificationsList.prepend(li);
    while (notificationsList.children.length > 20) {
      notificationsList.lastElementChild.remove();
    }
  }

  function renderNotifications(items) {
    notificationsList.innerHTML = "";
    if (!items.length) {
      notificationsList.innerHTML = `<li class="activity-empty">No viewers yet</li>`;
      return;
    }
    for (const item of items) {
      const li = document.createElement("li");
      li.textContent = `🔔 Viewer joined from ${item.region}`;
      notificationsList.appendChild(li);
    }
  }

  function renderRegions(regions) {
    regionsList.innerHTML = "";
    if (!regions.length) {
      regionsList.innerHTML = `<li class="activity-empty">None yet</li>`;
      return;
    }
    for (const region of regions) {
      const li = document.createElement("li");
      li.textContent = region;
      regionsList.appendChild(li);
    }
  }

  async function openOwnTracksSetup() {
    try {
      const res = await fetch(`/api/owntracks/config?secret=${encodeURIComponent(turSecret)}`);
      const data = await res.json();
      if (res.ok && data.ok) {
        ownTracksUrlInput.value = data.webhook_url;
        ownTracksDeepLink.href = data.deep_link;
        if (ownTracksDownloadLink) {
          ownTracksDownloadLink.href = `/api/owntracks/config.otrc?secret=${encodeURIComponent(turSecret)}`;
        }
        ownTracksModal.classList.remove("hidden");
        return;
      }
    } catch {}
    ownTracksUrlInput.value = `${location.origin}/api/owntracks?secret=${encodeURIComponent(turSecret)}`;
    ownTracksModal.classList.remove("hidden");
  }

  authForm.addEventListener("submit", (e) => {
    e.preventDefault();
    verifyAndUnlock(secretInput.value.trim());
  });

  btnOn.addEventListener("click", () => sendTrackingState(true));
  btnOff.addEventListener("click", () => sendTrackingState(false));
  btnSim.addEventListener("click", toggleSimulator);
  recenterBtn.addEventListener("click", () => mapAdapter.recenter());

  if (btnOwnTracksSetup) {
    btnOwnTracksSetup.addEventListener("click", openOwnTracksSetup);
    ownTracksCloseBtn.addEventListener("click", () => ownTracksModal.classList.add("hidden"));
    ownTracksCopyBtn.addEventListener("click", async () => {
      try {
        await navigator.clipboard.writeText(ownTracksUrlInput.value);
        showToast("📋 Webhook URL copied");
      } catch {
        ownTracksUrlInput.select();
        document.execCommand("copy");
        showToast("📋 Webhook URL copied");
      }
    });
  }

  if (turSecret) {
    verifyAndUnlock(turSecret);
  }
})();
