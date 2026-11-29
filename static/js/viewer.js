(() => {
  const screenOffline = document.getElementById("screen-offline");
  const screenPermission = document.getElementById("screen-permission");
  const screenDenied = document.getElementById("screen-denied");
  const deniedReason = document.getElementById("denied-reason");
  const permissionError = document.getElementById("permission-error");

  const viewerMapEl = document.getElementById("viewer-map");
  const hudLeft = document.getElementById("viewer-hud-left");
  const hudRight = document.getElementById("viewer-hud-right");

  const allowBtn = document.getElementById("allow-location-btn");
  const retryBtn = document.getElementById("retry-btn");
  const recenterBtn = document.getElementById("recenter-btn");

  const mapAdapter = new TurMapAdapter("viewer-map");
  mapAdapter.mountModeControl(document.getElementById("viewer-map-mode"));
  let mapInitialized = false;
  let mapInitPromise = null;
  let ws = null;
  let statusPollTimer = null;
  let isLiveViewing = false;
  let hasVerifiedBefore = false;
  let previewCenter = null;

  async function ensureMapInitialized() {
    if (mapInitialized) return;
    if (!mapInitPromise) {
      mapInitPromise = mapAdapter
        .init()
        .then(() => {
          mapInitialized = true;
        })
        .catch((err) => {
          mapInitPromise = null;
          throw err;
        });
    }
    await mapInitPromise;
  }

  function showScreen(screen) {
    screenOffline.classList.add("hidden");
    screenPermission.classList.add("hidden");
    screenDenied.classList.add("hidden");
    viewerMapEl.classList.add("hidden");
    viewerMapEl.classList.remove("map-blurred");
    hudLeft.classList.add("hidden");
    hudRight.classList.add("hidden");

    if (screen === "offline") {
      screenOffline.classList.remove("hidden");
    } else if (screen === "permission") {
      viewerMapEl.classList.remove("hidden");
      viewerMapEl.classList.add("map-blurred");
      screenPermission.classList.remove("hidden");
      if (mapInitialized && previewCenter) {
        mapAdapter.showPreview(previewCenter);
      }
    } else if (screen === "denied") {
      screenDenied.classList.remove("hidden");
    } else if (screen === "live") {
      viewerMapEl.classList.remove("hidden");
      hudLeft.classList.remove("hidden");
      hudRight.classList.remove("hidden");
    }
  }

  function startStatusPolling() {
    stopStatusPolling();
    statusPollTimer = setInterval(checkStatus, 5000);
  }

  function stopStatusPolling() {
    if (statusPollTimer) {
      clearInterval(statusPollTimer);
      statusPollTimer = null;
    }
  }

  async function checkStatus() {
    if (isLiveViewing) return;
    try {
      const res = await fetch("/api/status");
      const data = await res.json();
      if (data.online) {
        stopStatusPolling();
        if (data.preview_center) {
          previewCenter = data.preview_center;
        }
        if (hasVerifiedBefore) {
          requestLocationAndVerify();
        } else {
          showScreen("permission");
          await ensureMapInitialized();
          if (previewCenter) {
            mapAdapter.showPreview(previewCenter);
          }
        }
      } else {
        showScreen("offline");
        startStatusPolling();
      }
    } catch {
      showScreen("offline");
      startStatusPolling();
    }
  }

  async function requestLocationAndVerify() {
    permissionError.textContent = "";
    allowBtn.disabled = true;
    allowBtn.textContent = "Verifying state...";

    if (!navigator.geolocation) {
      allowBtn.disabled = false;
      allowBtn.textContent = "Allow Location & Watch Live";
      permissionError.textContent = "Geolocation is not supported by your browser.";
      return;
    }

    navigator.geolocation.getCurrentPosition(
      async (pos) => {
        try {
          const res = await fetch("/api/verify-viewer", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              lat: pos.coords.latitude,
              lng: pos.coords.longitude,
            }),
          });
          const data = await res.json();

          if (!data.allowed) {
            allowBtn.disabled = false;
            allowBtn.textContent = "Allow Location & Watch Live";
            if (data.offline) {
              showScreen("offline");
              startStatusPolling();
            } else {
              deniedReason.textContent = data.reason || "Access denied.";
              showScreen("denied");
            }
            return;
          }

          hasVerifiedBefore = true;
          await connectViewerSocket(data.viewer_token);
        } catch {
          allowBtn.disabled = false;
          allowBtn.textContent = "Allow Location & Watch Live";
          permissionError.textContent = "Network error while verifying location.";
        }
      },
      (err) => {
        allowBtn.disabled = false;
        allowBtn.textContent = "Allow Location & Watch Live";
        if (err.code === err.PERMISSION_DENIED) {
          permissionError.textContent = "Location permission is required to verify your state.";
        } else {
          permissionError.textContent = "Unable to get your location. Please try again.";
        }
      },
      { enableHighAccuracy: false, timeout: 10000, maximumAge: 60000 }
    );
  }

  async function connectViewerSocket(token) {
    await ensureMapInitialized();

    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    ws = new WebSocket(`${proto}//${location.host}/ws/viewer?token=${encodeURIComponent(token)}`);

    ws.onopen = () => {
      isLiveViewing = true;
      allowBtn.disabled = false;
      allowBtn.textContent = "Allow Location & Watch Live";
    };

    ws.onmessage = (event) => {
      const msg = JSON.parse(event.data);
      if (msg.type === "tur_location") {
        showScreen("live");
        mapAdapter.updatePosition(msg);
      } else if (msg.type === "viewer_count") {
        mapAdapter.updateViewerCount(msg.viewer_count);
      } else if (msg.type === "now_playing") {
        mapAdapter.updateNowPlaying(msg.now_playing);
      } else if (msg.type === "tracking_off") {
        disconnectSocket();
        mapAdapter.clearMarker();
        showScreen("offline");
        startStatusPolling();
      } else if (msg.type === "state_mismatch" || msg.type === "denied") {
        disconnectSocket();
        mapAdapter.clearMarker();
        deniedReason.textContent = msg.message || "Access unavailable.";
        showScreen("denied");
      }
    };

    ws.onclose = () => {
      const wasLive = isLiveViewing;
      isLiveViewing = false;
      ws = null;
      if (wasLive && document.visibilityState === "visible") {
        checkStatus();
      }
    };
  }

  function disconnectSocket() {
    isLiveViewing = false;
    if (ws) {
      const socket = ws;
      ws = null;
      socket.close();
    }
  }

  allowBtn.addEventListener("click", requestLocationAndVerify);
  retryBtn.addEventListener("click", () => {
    hasVerifiedBefore = false;
    checkStatus();
  });
  recenterBtn.addEventListener("click", () => mapAdapter.recenter());

  // Count viewer only while page/map is actively being viewed.
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "hidden") {
      disconnectSocket();
    } else if (document.visibilityState === "visible" && !isLiveViewing) {
      checkStatus();
    }
  });

  window.addEventListener("pagehide", disconnectSocket);

  checkStatus();
})();
