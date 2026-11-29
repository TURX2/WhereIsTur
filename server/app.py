"""aiohttp application and WebSocket handlers for WhereIsTur."""

from __future__ import annotations

import asyncio
import base64
import html
import json
import math
import secrets
import time
from typing import Any, Optional

import aiohttp
from aiohttp import web

from . import config
from .geocoder import _haversine_km, reverse_geocode
from .spotify import DEFAULT_POLL_INTERVAL_SECONDS, SpotifyTracker
from .state import WhereIsTurState

STATE_KEY = web.AppKey("state", WhereIsTurState)
TUR_SECRET_KEY = web.AppKey("tur_secret", str)
MAPKIT_TOKEN_KEY = web.AppKey("mapkit_token", str)
USE_NETWORK_GEOCODER_KEY = web.AppKey("use_network_geocoder", bool)
HTTP_CLIENT_KEY = web.AppKey("http_client", aiohttp.ClientSession)
SPOTIFY_KEY = web.AppKey("spotify", SpotifyTracker)
SPOTIFY_WAKEUP_KEY = web.AppKey("spotify_wakeup", asyncio.Event)
SPOTIFY_POLL_INTERVAL_KEY = web.AppKey("spotify_poll_interval", float)


def create_app(
    tur_secret: str = config.TUR_SECRET,
    mapkit_token: str = config.APPLE_MAPKIT_TOKEN,
    use_network_geocoder: bool = True,
    spotify_client_id: str = config.SPOTIFY_CLIENT_ID,
    spotify_client_secret: str = config.SPOTIFY_CLIENT_SECRET,
    spotify_refresh_token: str = config.SPOTIFY_REFRESH_TOKEN,
    spotify_poll_interval: float = DEFAULT_POLL_INTERVAL_SECONDS,
    http_client: Optional[Any] = None,
) -> web.Application:
    app = web.Application()
    state = WhereIsTurState()
    spotify = SpotifyTracker(
        client_id=spotify_client_id,
        client_secret=spotify_client_secret,
        refresh_token=spotify_refresh_token,
    )
    state.spotify_connected = spotify.connected

    app[STATE_KEY] = state
    app[TUR_SECRET_KEY] = tur_secret
    app[MAPKIT_TOKEN_KEY] = mapkit_token
    app[USE_NETWORK_GEOCODER_KEY] = use_network_geocoder
    app[SPOTIFY_KEY] = spotify
    app[SPOTIFY_WAKEUP_KEY] = asyncio.Event()
    app[SPOTIFY_POLL_INTERVAL_KEY] = spotify_poll_interval
    if http_client is not None:
        app[HTTP_CLIENT_KEY] = http_client

    spotify_task: Optional[asyncio.Task[None]] = None

    async def on_startup(application: web.Application) -> None:
        nonlocal spotify_task
        if HTTP_CLIENT_KEY not in application:
            application[HTTP_CLIENT_KEY] = aiohttp.ClientSession()
        spotify_task = asyncio.create_task(_spotify_poll_loop(application))

    async def on_cleanup(application: web.Application) -> None:
        nonlocal spotify_task
        if spotify_task is not None:
            spotify_task.cancel()
            try:
                await spotify_task
            except asyncio.CancelledError:
                pass
            spotify_task = None
        client = application.get(HTTP_CLIENT_KEY)
        if client is not None:
            await client.close()

    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)

    # Page routes
    app.router.add_get("/", handle_viewer_page)
    app.router.add_get("/tur", handle_tur_page)

    # API routes
    app.router.add_get("/api/status", handle_status)
    app.router.add_get("/api/config", handle_config)
    app.router.add_post("/api/tur/auth", handle_tur_auth)
    app.router.add_post("/api/tur/state", handle_tur_state)
    app.router.add_post("/api/tur/tracking", handle_tur_tracking)
    app.router.add_post("/api/tur/location", handle_tur_location)
    app.router.add_post("/api/owntracks", handle_owntracks)
    app.router.add_get("/api/owntracks/config", handle_owntracks_config)
    app.router.add_get("/api/owntracks/config.otrc", handle_owntracks_otrc)
    app.router.add_post("/api/spotify/status", handle_spotify_status)
    app.router.add_post("/api/spotify/auth-url", handle_spotify_auth_url)
    app.router.add_get("/api/spotify/callback", handle_spotify_callback)
    app.router.add_post("/api/spotify/disconnect", handle_spotify_disconnect)
    app.router.add_post("/api/verify-viewer", handle_verify_viewer)

    # WebSocket routes
    app.router.add_get("/ws/tur", handle_ws_tur)
    app.router.add_get("/ws/viewer", handle_ws_viewer)

    # Static assets
    app.router.add_static("/static", config.STATIC_DIR, name="static")

    return app


async def handle_viewer_page(request: web.Request) -> web.FileResponse:
    return web.FileResponse(config.STATIC_DIR / "viewer.html")


async def handle_tur_page(request: web.Request) -> web.FileResponse:
    return web.FileResponse(config.STATIC_DIR / "tur.html")


async def handle_status(request: web.Request) -> web.Response:
    state = request.app[STATE_KEY]
    online = state.tracking_enabled and state.tur_location is not None
    payload: dict[str, Any] = {
        "online": online,
        "tracking_enabled": state.tracking_enabled,
    }
    if online and state.tur_location is not None:
        # Expose only ~10km coarse region center for blurred preview before verification
        payload["preview_center"] = {
            "lat": round(state.tur_location.lat, 1),
            "lng": round(state.tur_location.lng, 1),
        }
    return web.json_response(payload)


async def handle_config(request: web.Request) -> web.Response:
    token = request.app[MAPKIT_TOKEN_KEY]
    return web.json_response(
        {
            "mapkit_token": token if token else None,
            "map_provider": "apple_mapkit" if token else "fallback",
        }
    )


def _is_valid_tur_secret(request: web.Request, provided: Any) -> bool:
    expected = request.app[TUR_SECRET_KEY]
    return secrets.compare_digest(str(provided or ""), expected)


def _extract_tur_secret(request: web.Request, body: Optional[dict[str, Any]] = None) -> str:
    """Extract broadcaster secret from query, headers, Basic Auth, or JSON body."""
    if secret := request.query.get("secret"):
        return secret
    if secret := request.headers.get("X-Tur-Secret"):
        return secret

    auth_header = request.headers.get("Authorization", "")
    if auth_header.lower().startswith("basic "):
        try:
            decoded = base64.b64decode(auth_header[6:].strip()).decode("utf-8")
            user, _, password = decoded.partition(":")
            return password or user
        except Exception:
            pass

    if body and body.get("secret"):
        return str(body["secret"])
    return ""


async def _parse_tur_json_with_auth(
    request: web.Request,
) -> tuple[Optional[dict[str, Any]], Optional[web.Response]]:
    try:
        body: dict[str, Any] = await request.json()
    except Exception:
        return None, web.json_response({"ok": False, "error": "Invalid JSON"}, status=400)

    if not _is_valid_tur_secret(request, _extract_tur_secret(request, body)):
        return None, web.json_response({"ok": False, "error": "Invalid passcode"}, status=401)
    return body, None


async def _apply_tur_location_update(
    request: web.Request,
    state: WhereIsTurState,
    data: dict[str, Any],
    source: str = "ws",
) -> Optional[dict[str, Any]]:
    """Validate, geocode state, and broadcast a single Tur location update."""
    try:
        lat = float(data["lat"])
        lng = float(data["lng"])
        speed_mph = round(max(0.0, float(data.get("speed_mph", 0) or 0)), 1)
        heading = float(data.get("heading", 0) or 0)
    except (KeyError, TypeError, ValueError):
        return None

    if not (-90.0 <= lat <= 90.0 and -180.0 <= lng <= 180.0):
        return None

    now = time.time()
    should_query_network = (
        request.app[USE_NETWORK_GEOCODER_KEY]
        and (state.tur_location is None or (now - state.last_network_geocode_at) >= 5.0)
    )
    if should_query_network:
        state.last_network_geocode_at = now

    region = await reverse_geocode(
        lat,
        lng,
        session=request.app.get(HTTP_CLIENT_KEY),
        use_network=should_query_network,
    )
    state_code = (
        region.state_code
        if region is not None
        else (state.tur_location.state_code if state.tur_location else None)
    )
    if not state_code:
        return None

    await state.update_tur_location(
        lat=lat,
        lng=lng,
        speed_mph=speed_mph,
        heading=heading,
        state_code=state_code,
        source=source,
    )
    return {
        "type": "tur_location_ack",
        "state_code": state_code,
        "viewer_count": state.viewer_count,
        "source": source,
        "update_count": state.update_count,
        "speed_mph": speed_mph,
        "heading": round(heading % 360.0, 1),
    }


async def handle_tur_auth(request: web.Request) -> web.Response:
    _, err = await _parse_tur_json_with_auth(request)
    if err is not None:
        return err
    return web.json_response({"ok": True})


async def handle_tur_state(request: web.Request) -> web.Response:
    """Return Tur's live dashboard snapshot via HTTP for mobile background sync."""
    _, err = await _parse_tur_json_with_auth(request)
    if err is not None:
        return err
    state = request.app[STATE_KEY]
    return web.json_response({"ok": True, **state.tur_dashboard_snapshot()})


async def handle_tur_tracking(request: web.Request) -> web.Response:
    """Toggle tracking over HTTP for native/background mobile clients."""
    body, err = await _parse_tur_json_with_auth(request)
    if err is not None:
        return err
    assert body is not None
    state = request.app[STATE_KEY]
    enabled = bool(body.get("enabled", False))
    await state.set_tracking(enabled)
    if enabled:
        request.app[SPOTIFY_WAKEUP_KEY].set()
    return web.json_response({"ok": True, "tracking_enabled": state.tracking_enabled})


async def handle_tur_location(request: web.Request) -> web.Response:
    """Accept a single background GPS push via HTTP while tracking is enabled."""
    body, err = await _parse_tur_json_with_auth(request)
    if err is not None:
        return err
    assert body is not None

    state = request.app[STATE_KEY]
    if not state.tracking_enabled:
        return web.json_response(
            {"ok": False, "tracking_enabled": False, "error": "Tracking is disabled"},
            status=409,
        )

    ack = await _apply_tur_location_update(request, state, body, source="http")
    if ack is None:
        return web.json_response({"ok": False, "error": "Invalid location payload"}, status=400)
    await state._broadcast_to_tur(ack)
    return web.json_response({"ok": True, **ack})


def _bearing_degrees(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Compute initial compass bearing (0..360) from (lat1, lng1) to (lat2, lng2)."""
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    d_lng = math.radians(lng2 - lng1)
    y = math.sin(d_lng) * math.cos(phi2)
    x = math.cos(phi1) * math.sin(phi2) - math.sin(phi1) * math.cos(phi2) * math.cos(d_lng)
    return (math.degrees(math.atan2(y, x)) + 360.0) % 360.0


def _resolve_owntracks_heading(
    cog: Any,
    state: WhereIsTurState,
    lat: float,
    lng: float,
) -> float:
    try:
        if cog is not None and float(cog) >= 0:
            return float(cog) % 360.0
    except (TypeError, ValueError):
        pass

    if state.tur_location is not None:
        dist_km = _haversine_km(state.tur_location.lat, state.tur_location.lng, lat, lng)
        if dist_km >= 0.002:  # >= 2 meters displacement -> infer movement direction
            return _bearing_degrees(state.tur_location.lat, state.tur_location.lng, lat, lng)
        return state.tur_location.heading
    return 0.0


def _resolve_owntracks_speed_mph(
    body: dict[str, Any],
    state: WhereIsTurState,
    lat: float,
    lng: float,
    now_ts: float,
) -> float:
    vel_kmh = body.get("vel")
    if vel_kmh is not None:
        try:
            val = float(vel_kmh)
            if val >= 0:
                return round(val * 0.621371, 1)
        except (TypeError, ValueError):
            pass

    if state.tur_location is not None:
        dt_sec = now_ts - state.tur_location.updated_at
        if 0.5 <= dt_sec <= 60.0:
            dist_km = _haversine_km(state.tur_location.lat, state.tur_location.lng, lat, lng)
            if dist_km < 0.002:
                return 0.0
            return round((dist_km / (dt_sec / 3600.0)) * 0.621371, 1)
    return 0.0


async def handle_owntracks(request: web.Request) -> web.Response:
    """Webhook for OwnTracks iOS/Android HTTP mode (screen-off background GPS)."""
    try:
        body: dict[str, Any] = await request.json()
    except Exception:
        body = {}

    if not isinstance(body, dict):
        return web.json_response([])

    if not _is_valid_tur_secret(request, _extract_tur_secret(request, body)):
        return web.json_response({"error": "Invalid passcode"}, status=401)

    if body.get("_type") != "location":
        return web.json_response([])

    state = request.app[STATE_KEY]
    trigger = str(body.get("t", ""))

    if not state.tracking_enabled:
        # Ignore random passive pings ("p"); respect recent [OFF] click unless manually published ("u").
        if trigger == "p":
            return web.json_response([])
        if (
            trigger != "u"
            and state.manually_disabled_at is not None
            and (time.time() - state.manually_disabled_at) < 120.0
        ):
            return web.json_response([])
        await state.set_tracking(True)
        request.app[SPOTIFY_WAKEUP_KEY].set()

    try:
        lat = float(body["lat"])
        lng = float(body["lon"])
    except (KeyError, TypeError, ValueError):
        return web.json_response([])

    now_ts = time.time()
    speed_mph = _resolve_owntracks_speed_mph(body, state, lat, lng, now_ts)
    heading = _resolve_owntracks_heading(body.get("cog"), state, lat, lng)

    ack = await _apply_tur_location_update(
        request,
        state,
        {"lat": lat, "lng": lng, "speed_mph": speed_mph, "heading": heading},
        source="owntracks",
    )
    if ack is not None:
        print(
            f"[owntracks] state={ack['state_code']} trigger={trigger or 'move'} "
            f"speed_mph={ack['speed_mph']} heading={ack['heading']} viewers={ack['viewer_count']}",
            flush=True,
        )
        await state._broadcast_to_tur(ack)

    # OwnTracks HTTP mode expects a JSON array response.
    return web.json_response([])


def _build_owntracks_config_payload(request: web.Request, secret: str) -> dict[str, Any]:
    proto = request.headers.get("X-Forwarded-Proto", request.scheme)
    base_url = f"{proto}://{request.host}"
    webhook_url = f"{base_url}/api/owntracks?secret={secret}"
    otrc = {
        "_type": "configuration",
        "mode": 3,
        "url": webhook_url,
        "monitoring": 2,
        "locatorInterval": 1,
        "locatorDisplacement": 1,
        "ignoreInaccurateLocations": 0,
        "tid": "TR",
    }
    encoded = base64.b64encode(json.dumps(otrc).encode("utf-8")).decode("ascii")
    return {
        "webhook_url": webhook_url,
        "otrc": otrc,
        "deep_link": f"owntracks:///config?inline={encoded}",
    }


async def handle_owntracks_config(request: web.Request) -> web.Response:
    """Return canonical OwnTracks webhook URL, JSON config, and deep link."""
    secret = _extract_tur_secret(request)
    if not _is_valid_tur_secret(request, secret):
        return web.json_response({"ok": False, "error": "Invalid passcode"}, status=401)
    return web.json_response({"ok": True, **_build_owntracks_config_payload(request, secret)})


async def handle_owntracks_otrc(request: web.Request) -> web.Response:
    """Serve downloadable .otrc config file for 1-tap OwnTracks setup."""
    secret = _extract_tur_secret(request)
    if not _is_valid_tur_secret(request, secret):
        return web.json_response({"error": "Invalid passcode"}, status=401)

    payload = _build_owntracks_config_payload(request, secret)
    return web.Response(
        text=json.dumps(payload["otrc"], indent=2),
        content_type="application/json",
        headers={"Content-Disposition": 'attachment; filename="whereistur.otrc"'},
    )


def _spotify_redirect_uri(request: web.Request) -> str:
    proto = request.headers.get("X-Forwarded-Proto", request.scheme).split(",")[0].strip()
    host = request.host
    if proto == "http" and host.startswith("localhost"):
        host = "127.0.0.1" + host[len("localhost"):]
    return f"{proto}://{host}/api/spotify/callback"


async def sync_spotify_now_playing(application: web.Application) -> Optional[str]:
    """Fetch Spotify's currently playing track and broadcast changes when tracking is live."""
    state = application[STATE_KEY]
    spotify = application[SPOTIFY_KEY]
    client = application.get(HTTP_CLIENT_KEY)
    state.spotify_connected = spotify.connected

    if not state.tracking_enabled or not spotify.connected or client is None:
        if not spotify.connected and state.now_playing is not None:
            await state.set_now_playing(None)
        return state.now_playing

    authoritative, track = await spotify.fetch_currently_playing(client)
    state.spotify_connected = spotify.connected
    if authoritative:
        await state.set_now_playing(track)
    return state.now_playing


async def _spotify_poll_loop(application: web.Application) -> None:
    wakeup = application[SPOTIFY_WAKEUP_KEY]
    interval = application[SPOTIFY_POLL_INTERVAL_KEY]
    while True:
        try:
            await asyncio.wait_for(wakeup.wait(), timeout=interval)
            wakeup.clear()
        except asyncio.TimeoutError:
            pass
        try:
            await sync_spotify_now_playing(application)
        except asyncio.CancelledError:
            raise
        except Exception:
            pass


def _spotify_callback_html(success: bool, title: str, message: str) -> str:
    dot_class = "live" if success else "offline"
    badge_text = "Spotify Connected" if success else "Spotify Error"
    redirect_script = (
        '<script>setTimeout(() => { location.replace("/tur"); }, 900);</script>'
        if success
        else ""
    )
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover" />
  <title>{html.escape(title)} — WhereIsTur</title>
  <link rel="stylesheet" href="/static/css/styles.css?v=12" />
</head>
<body>
  <div class="overlay-screen">
    <div class="card">
      <div class="brand-pill">
        <span class="status-dot {dot_class}"></span>
        <span>{html.escape(badge_text)}</span>
      </div>
      <h1>{html.escape(title)}</h1>
      <p>{html.escape(message)}</p>
      <a class="btn btn-primary" href="/tur" style="display:block;text-decoration:none;text-align:center;">Return to Dashboard</a>
    </div>
  </div>
  {redirect_script}
</body>
</html>"""


async def handle_spotify_status(request: web.Request) -> web.Response:
    """Return authenticated Spotify connection status, redirect URI, and refresh token."""
    _, err = await _parse_tur_json_with_auth(request)
    if err is not None:
        return err

    state = request.app[STATE_KEY]
    spotify = request.app[SPOTIFY_KEY]
    state.spotify_connected = spotify.connected
    return web.json_response(
        {
            "ok": True,
            **spotify.status_snapshot(state.now_playing),
            "refresh_token": spotify.refresh_token,
            "redirect_uri": _spotify_redirect_uri(request),
        }
    )


async def handle_spotify_auth_url(request: web.Request) -> web.Response:
    """Generate a Spotify OAuth PKCE authorization URL for Tur."""
    body, err = await _parse_tur_json_with_auth(request)
    if err is not None:
        return err
    assert body is not None

    spotify = request.app[SPOTIFY_KEY]
    redirect_uri = _spotify_redirect_uri(request)
    client_id = str(body.get("client_id") or "").strip()
    try:
        auth_url = spotify.create_auth_url(redirect_uri, client_id=client_id or None)
    except ValueError as exc:
        return web.json_response({"ok": False, "error": str(exc)}, status=400)

    return web.json_response(
        {
            "ok": True,
            "auth_url": auth_url,
            "redirect_uri": redirect_uri,
        }
    )


async def handle_spotify_callback(request: web.Request) -> web.Response:
    """Handle Spotify's OAuth redirect and exchange the code for tokens."""
    if err_code := request.query.get("error"):
        return web.Response(
            text=_spotify_callback_html(
                False,
                "Spotify canceled",
                f"Spotify returned: {err_code}",
            ),
            content_type="text/html",
            status=400,
        )

    code = request.query.get("code", "")
    oauth_state = request.query.get("state", "")
    if not code or not oauth_state:
        return web.Response(
            text=_spotify_callback_html(
                False,
                "Missing authorization code",
                "Spotify did not provide an authorization code. Please retry from /tur.",
            ),
            content_type="text/html",
            status=400,
        )

    spotify = request.app[SPOTIFY_KEY]
    state = request.app[STATE_KEY]
    try:
        await spotify.exchange_code(code, oauth_state, request.app[HTTP_CLIENT_KEY])
    except Exception as exc:
        return web.Response(
            text=_spotify_callback_html(False, "Spotify link failed", str(exc)),
            content_type="text/html",
            status=400,
        )

    state.spotify_connected = spotify.connected
    if state.tracking_enabled:
        await sync_spotify_now_playing(request.app)
    await state._broadcast_to_tur(state.tur_dashboard_snapshot())

    return web.Response(
        text=_spotify_callback_html(
            True,
            "Spotify connected!",
            "Your currently playing track will appear below the eyeball whenever tracking is ON.",
        ),
        content_type="text/html",
    )


async def handle_spotify_disconnect(request: web.Request) -> web.Response:
    """Disconnect Spotify tokens and clear any live track label."""
    _, err = await _parse_tur_json_with_auth(request)
    if err is not None:
        return err

    spotify = request.app[SPOTIFY_KEY]
    state = request.app[STATE_KEY]
    spotify.disconnect()
    state.spotify_connected = False
    await state.set_now_playing(None)
    await state._broadcast_to_tur(state.tur_dashboard_snapshot())

    return web.json_response(
        {
            "ok": True,
            **spotify.status_snapshot(state.now_playing),
            "refresh_token": "",
            "redirect_uri": _spotify_redirect_uri(request),
        }
    )


async def handle_verify_viewer(request: web.Request) -> web.Response:
    """Verify viewer is in the same U.S. state as Tur.

    Viewer GPS coordinates are used strictly in-memory for this single check
    and are never stored, logged, or sent to Tur.
    """
    state = request.app[STATE_KEY]
    if not state.tracking_enabled or state.tur_location is None:
        return web.json_response(
            {
                "allowed": False,
                "offline": True,
                "reason": "Tur is currently offline.",
            }
        )

    try:
        body: dict[str, Any] = await request.json()
        lat = float(body["lat"])
        lng = float(body["lng"])
    except Exception:
        return web.json_response(
            {"allowed": False, "reason": "Valid GPS coordinates are required."},
            status=400,
        )

    if not (-90.0 <= lat <= 90.0 and -180.0 <= lng <= 180.0):
        return web.json_response(
            {"allowed": False, "reason": "Coordinates out of range."},
            status=400,
        )

    region = await reverse_geocode(
        lat,
        lng,
        session=request.app.get(HTTP_CLIENT_KEY),
        use_network=request.app[USE_NETWORK_GEOCODER_KEY],
    )
    # Discard raw coordinates immediately.
    del lat, lng, body

    if region is None:
        return web.json_response(
            {
                "allowed": False,
                "reason": "Unable to determine your U.S. state from your location.",
            }
        )

    if region.state_code != state.tur_location.state_code:
        return web.json_response(
            {
                "allowed": False,
                "reason": "Access denied: WhereIsTur is only visible to viewers in the same state as Tur.",
            }
        )

    token = state.issue_viewer_token(region)
    return web.json_response(
        {
            "allowed": True,
            "viewer_token": token,
            "region": region.label,
        }
    )


async def handle_ws_tur(request: web.Request) -> web.WebSocketResponse:
    secret = request.query.get("secret", "")
    if not _is_valid_tur_secret(request, secret):
        raise web.HTTPUnauthorized(text="Invalid broadcaster passcode")

    ws = web.WebSocketResponse(heartbeat=25.0)
    await ws.prepare(request)

    state = request.app[STATE_KEY]
    state.tur_sockets.add(ws)
    await ws.send_json(state.tur_dashboard_snapshot())

    try:
        async for msg in ws:
            if msg.type == aiohttp.WSMsgType.TEXT:
                try:
                    data = msg.json()
                except Exception:
                    continue

                msg_type = data.get("type")
                if msg_type == "set_tracking":
                    enabled = bool(data.get("enabled", False))
                    await state.set_tracking(enabled)
                    if enabled:
                        request.app[SPOTIFY_WAKEUP_KEY].set()
                elif msg_type == "location_update" and state.tracking_enabled:
                    ack = await _apply_tur_location_update(request, state, data)
                    if ack is not None:
                        await ws.send_json(ack)
            elif msg.type == aiohttp.WSMsgType.ERROR:
                break
    finally:
        state.tur_sockets.discard(ws)

    return ws


async def handle_ws_viewer(request: web.Request) -> web.WebSocketResponse:
    ws = web.WebSocketResponse(heartbeat=25.0)
    await ws.prepare(request)

    state = request.app[STATE_KEY]
    token = request.query.get("token", "")
    region = state.consume_viewer_token(token)

    if region is None:
        await ws.send_json(
            {
                "type": "denied",
                "message": "Session expired or invalid. Please re-verify your location.",
            }
        )
        await ws.close()
        return ws

    viewer_id = await state.register_viewer(ws, region)
    if viewer_id is None:
        await ws.close()
        return ws

    try:
        async for msg in ws:
            if msg.type == aiohttp.WSMsgType.ERROR:
                break
    finally:
        await state.unregister_viewer(viewer_id)

    return ws


def main() -> None:
    app = create_app()
    web.run_app(app, host=config.HOST, port=config.PORT)


if __name__ == "__main__":
    main()
