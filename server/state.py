"""In-memory real-time state for WhereIsTur.

Enforces single-broadcaster control and strict viewer privacy:
viewer GPS coordinates are never stored in state.
"""

from __future__ import annotations

import secrets
import time
from dataclasses import dataclass, field
from typing import Any, Optional

from aiohttp import web

from .geocoder import GeoRegion


@dataclass
class TurLocation:
    lat: float
    lng: float
    speed_mph: float
    heading: float
    state_code: str
    updated_at: float

    def to_viewer_payload(
        self,
        viewer_count: int,
        now_playing: Optional[str] = None,
    ) -> dict[str, Any]:
        return {
            "type": "tur_location",
            "lat": self.lat,
            "lng": self.lng,
            "speed_mph": self.speed_mph,
            "heading": self.heading,
            "viewer_count": viewer_count,
            "now_playing": now_playing,
            "updated_at": self.updated_at,
        }


@dataclass
class ViewerSession:
    viewer_id: str
    region: GeoRegion
    ws: web.WebSocketResponse
    joined_at: float = field(default_factory=time.time)


@dataclass
class PendingViewerToken:
    token: str
    region: GeoRegion
    created_at: float = field(default_factory=time.time)


class WhereIsTurState:
    """Manages Tur's live presence and active same-state viewers."""

    TOKEN_TTL_SECONDS = 120.0
    MAX_RECENT_REGIONS = 20
    MAX_NOTIFICATIONS = 30

    def __init__(self) -> None:
        self.tracking_enabled: bool = False
        self.manually_disabled_at: Optional[float] = None
        self.tur_location: Optional[TurLocation] = None
        self.last_source: Optional[str] = None
        self.update_count: int = 0
        self.last_network_geocode_at: float = 0.0
        self.now_playing: Optional[str] = None
        self.spotify_connected: bool = False
        self.tur_sockets: set[web.WebSocketResponse] = set()
        self.active_viewers: dict[str, ViewerSession] = {}
        self.pending_tokens: dict[str, PendingViewerToken] = {}
        self.recent_regions: list[str] = []
        self.notifications: list[dict[str, Any]] = []

    @property
    def viewer_count(self) -> int:
        return len(self.active_viewers)

    def issue_viewer_token(self, region: GeoRegion) -> str:
        """Issue a short-lived token bound only to the viewer's City, ST."""
        self._prune_expired_tokens()
        token = secrets.token_urlsafe(24)
        self.pending_tokens[token] = PendingViewerToken(token=token, region=region)
        return token

    def consume_viewer_token(self, token: str) -> Optional[GeoRegion]:
        """Validate and consume a viewer token, returning its GeoRegion."""
        self._prune_expired_tokens()
        pending = self.pending_tokens.pop(token, None)
        if pending is None:
            return None
        return pending.region

    def _prune_expired_tokens(self) -> None:
        now = time.time()
        expired = [
            tok
            for tok, item in self.pending_tokens.items()
            if now - item.created_at > self.TOKEN_TTL_SECONDS
        ]
        for tok in expired:
            del self.pending_tokens[tok]

    def tur_dashboard_snapshot(self) -> dict[str, Any]:
        loc = self.tur_location
        return {
            "type": "state_sync",
            "tracking_enabled": self.tracking_enabled,
            "viewer_count": self.viewer_count,
            "recent_regions": list(self.recent_regions),
            "notifications": list(self.notifications),
            "tur_state": loc.state_code if loc else None,
            "has_location": loc is not None,
            "last_source": self.last_source,
            "update_count": self.update_count,
            "last_speed_mph": loc.speed_mph if loc else None,
            "last_heading": round(loc.heading, 1) if loc else None,
            "last_update_age_s": round(time.time() - loc.updated_at, 1) if loc else None,
            "now_playing": self.now_playing,
            "spotify_connected": self.spotify_connected,
        }

    async def set_tracking(self, enabled: bool) -> None:
        self.tracking_enabled = enabled
        if enabled:
            self.manually_disabled_at = None
        else:
            # Immediately remove live position and deny/disconnect all viewers.
            self.manually_disabled_at = time.time()
            self.tur_location = None
            self.last_source = None
            self.update_count = 0
            self.last_network_geocode_at = 0.0
            self.now_playing = None
            self.pending_tokens.clear()
            await self._disconnect_all_viewers(
                payload={"type": "tracking_off", "message": "Tur is currently offline."}
            )
        await self._broadcast_to_tur(self.tur_dashboard_snapshot())

    async def set_now_playing(self, now_playing: Optional[str]) -> None:
        normalized = (
            now_playing.strip()
            if isinstance(now_playing, str) and now_playing.strip()
            else None
        )
        if normalized == self.now_playing:
            return
        self.now_playing = normalized
        payload = {"type": "now_playing", "now_playing": self.now_playing}
        await self._broadcast_to_tur(payload)
        for viewer in list(self.active_viewers.values()):
            await self._safe_send(viewer.ws, payload)

    async def update_tur_location(
        self,
        lat: float,
        lng: float,
        speed_mph: float,
        heading: float,
        state_code: str,
        source: str = "ws",
    ) -> None:
        if not self.tracking_enabled:
            return

        self.last_source = source
        self.update_count += 1
        self.tur_location = TurLocation(
            lat=lat,
            lng=lng,
            speed_mph=round(max(0.0, float(speed_mph)), 1),
            heading=float(heading) % 360.0,
            state_code=state_code,
            updated_at=time.time(),
        )

        # Enforce Same-State Rule if Tur crossed into a new state.
        mismatched_ids = [
            vid
            for vid, viewer in self.active_viewers.items()
            if viewer.region.state_code != state_code
        ]
        for vid in mismatched_ids:
            viewer = self.active_viewers.pop(vid, None)
            if viewer is not None:
                await self._safe_send(
                    viewer.ws,
                    {
                        "type": "state_mismatch",
                        "message": "Access unavailable: Tur is no longer in your state.",
                    },
                )
                await self._safe_close(viewer.ws)

        if mismatched_ids:
            await self._broadcast_viewer_count()

        await self._broadcast_tur_location()

    async def register_viewer(self, ws: web.WebSocketResponse, region: GeoRegion) -> Optional[str]:
        """Register an active same-state viewer and notify Tur."""
        if not self.tracking_enabled or self.tur_location is None:
            await self._safe_send(
                ws, {"type": "tracking_off", "message": "Tur is currently offline."}
            )
            return None

        if region.state_code != self.tur_location.state_code:
            await self._safe_send(
                ws,
                {
                    "type": "state_mismatch",
                    "message": "Access denied: you must be in the same state as Tur.",
                },
            )
            return None

        viewer_id = secrets.token_hex(12)
        self.active_viewers[viewer_id] = ViewerSession(
            viewer_id=viewer_id,
            region=region,
            ws=ws,
        )

        region_label = region.label
        # Maintain recent regions list (most recent first, unique).
        if region_label in self.recent_regions:
            self.recent_regions.remove(region_label)
        self.recent_regions.insert(0, region_label)
        del self.recent_regions[self.MAX_RECENT_REGIONS :]

        notification = {
            "type": "viewer_joined",
            "region": region_label,
            "viewer_count": self.viewer_count,
            "recent_regions": list(self.recent_regions),
            "timestamp": time.time(),
        }
        self.notifications.insert(0, {"region": region_label, "timestamp": notification["timestamp"]})
        del self.notifications[self.MAX_NOTIFICATIONS :]

        # Send initial live location to this new viewer.
        await self._safe_send(
            ws,
            self.tur_location.to_viewer_payload(self.viewer_count, self.now_playing),
        )

        # Notify Tur and update viewer count for all other viewers.
        await self._broadcast_to_tur(notification)
        await self._broadcast_viewer_count(exclude_viewer_id=viewer_id, notify_tur=False)
        return viewer_id

    async def unregister_viewer(self, viewer_id: str) -> None:
        if viewer_id in self.active_viewers:
            del self.active_viewers[viewer_id]
            await self._broadcast_viewer_count()

    async def _broadcast_tur_location(self) -> None:
        if self.tur_location is None:
            return
        payload = self.tur_location.to_viewer_payload(self.viewer_count, self.now_playing)
        for viewer in list(self.active_viewers.values()):
            await self._safe_send(viewer.ws, payload)

    async def _broadcast_viewer_count(
        self,
        exclude_viewer_id: Optional[str] = None,
        notify_tur: bool = True,
    ) -> None:
        count = self.viewer_count
        if notify_tur:
            await self._broadcast_to_tur({"type": "viewer_count", "viewer_count": count})
        payload = {"type": "viewer_count", "viewer_count": count}
        for vid, viewer in list(self.active_viewers.items()):
            if vid != exclude_viewer_id:
                await self._safe_send(viewer.ws, payload)

    async def _broadcast_to_tur(self, payload: dict[str, Any]) -> None:
        for ws in list(self.tur_sockets):
            await self._safe_send(ws, payload)

    async def _disconnect_all_viewers(self, payload: dict[str, Any]) -> None:
        viewers = list(self.active_viewers.values())
        self.active_viewers.clear()
        for viewer in viewers:
            await self._safe_send(viewer.ws, payload)
            await self._safe_close(viewer.ws)

    @staticmethod
    async def _safe_send(ws: web.WebSocketResponse, payload: dict[str, Any]) -> None:
        if not ws.closed:
            try:
                await ws.send_json(payload)
            except Exception:
                pass

    @staticmethod
    async def _safe_close(ws: web.WebSocketResponse) -> None:
        if not ws.closed:
            try:
                await ws.close()
            except Exception:
                pass
