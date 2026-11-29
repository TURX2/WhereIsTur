"""Spotify Web API OAuth (PKCE) and currently-playing tracker for WhereIsTur."""

from __future__ import annotations

import base64
import hashlib
import secrets
import time
from typing import Any, Optional
from urllib.parse import urlencode

import aiohttp

SPOTIFY_AUTH_URL = "https://accounts.spotify.com/authorize"
SPOTIFY_TOKEN_URL = "https://accounts.spotify.com/api/token"
SPOTIFY_CURRENTLY_PLAYING_URL = "https://api.spotify.com/v1/me/player/currently-playing"
SPOTIFY_SCOPE = "user-read-currently-playing"
PENDING_AUTH_TTL_SECONDS = 600.0
DEFAULT_POLL_INTERVAL_SECONDS = 5.0


def format_currently_playing(payload: dict[str, Any]) -> Optional[str]:
    """Format Spotify's currently-playing JSON into 'Title — Artist' when actively playing."""
    if not isinstance(payload, dict) or not payload.get("is_playing"):
        return None

    item = payload.get("item")
    if not isinstance(item, dict):
        return None

    title = str(item.get("name") or "").strip()
    if not title:
        return None

    artists = item.get("artists")
    artist_names: list[str] = []
    if isinstance(artists, list):
        for artist in artists:
            if isinstance(artist, dict):
                name = str(artist.get("name") or "").strip()
                if name:
                    artist_names.append(name)

    if not artist_names and isinstance(item.get("show"), dict):
        show_name = str(item["show"].get("name") or "").strip()
        if show_name:
            artist_names.append(show_name)

    if artist_names:
        return f"{title} — {', '.join(artist_names)}"
    return title


class SpotifyTracker:
    """Manages Spotify PKCE OAuth state, token refreshes, and currently-playing queries."""

    def __init__(
        self,
        client_id: str = "",
        client_secret: str = "",
        refresh_token: str = "",
    ) -> None:
        self.client_id: str = client_id.strip()
        self.client_secret: str = client_secret.strip()
        self.refresh_token: str = refresh_token.strip()
        self.access_token: Optional[str] = None
        self.expires_at: float = 0.0
        self.last_error: Optional[str] = None
        # state_token -> (code_verifier, redirect_uri, client_id, created_at)
        self.pending_states: dict[str, tuple[str, str, str, float]] = {}

    @property
    def connected(self) -> bool:
        return bool(self.client_id and (self.refresh_token or self.access_token))

    def _prune_pending_states(self) -> None:
        now = time.time()
        expired = [
            key
            for key, (_, _, _, created_at) in self.pending_states.items()
            if (now - created_at) > PENDING_AUTH_TTL_SECONDS
        ]
        for key in expired:
            del self.pending_states[key]

    def create_auth_url(self, redirect_uri: str, client_id: Optional[str] = None) -> str:
        """Create a Spotify OAuth 2.0 Authorization Code + PKCE URL."""
        cid = (client_id if client_id is not None and client_id.strip() else self.client_id).strip()
        if not cid:
            raise ValueError("Spotify Client ID is required.")

        self.client_id = cid
        self._prune_pending_states()

        code_verifier = secrets.token_urlsafe(64)
        digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
        code_challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
        oauth_state = secrets.token_urlsafe(24)

        self.pending_states[oauth_state] = (code_verifier, redirect_uri, cid, time.time())
        params = {
            "client_id": cid,
            "response_type": "code",
            "redirect_uri": redirect_uri,
            "code_challenge_method": "S256",
            "code_challenge": code_challenge,
            "state": oauth_state,
            "scope": SPOTIFY_SCOPE,
            "show_dialog": "true",
        }
        return f"{SPOTIFY_AUTH_URL}?{urlencode(params)}"

    def _apply_token_response(self, data: dict[str, Any]) -> None:
        self.access_token = str(data["access_token"])
        if data.get("refresh_token"):
            self.refresh_token = str(data["refresh_token"])
        expires_in = float(data.get("expires_in", 3600) or 3600)
        self.expires_at = time.time() + max(30.0, expires_in - 30.0)
        self.last_error = None

    async def exchange_code(
        self,
        code: str,
        oauth_state: str,
        session: aiohttp.ClientSession,
    ) -> None:
        """Exchange an OAuth authorization code + PKCE verifier for tokens."""
        self._prune_pending_states()
        pending = self.pending_states.pop(oauth_state, None)
        if pending is None:
            raise ValueError("Spotify authorization state expired or is invalid. Please try again.")

        code_verifier, redirect_uri, cid, _ = pending
        form: dict[str, str] = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "client_id": cid,
            "code_verifier": code_verifier,
        }
        if self.client_secret:
            form["client_secret"] = self.client_secret

        async with session.post(
            SPOTIFY_TOKEN_URL,
            data=form,
            timeout=aiohttp.ClientTimeout(total=10),
        ) as resp:
            try:
                data = await resp.json()
            except Exception:
                data = {}
            if resp.status != 200 or "access_token" not in data:
                msg = str(data.get("error_description") or data.get("error") or f"HTTP {resp.status}")
                self.last_error = msg
                raise RuntimeError(f"Spotify token exchange failed: {msg}")

        self.client_id = cid
        self._apply_token_response(data)

    async def refresh_access_token(self, session: aiohttp.ClientSession) -> bool:
        """Refresh the Spotify access token using the stored refresh token."""
        if not self.client_id or not self.refresh_token:
            return False

        form: dict[str, str] = {
            "grant_type": "refresh_token",
            "refresh_token": self.refresh_token,
            "client_id": self.client_id,
        }
        if self.client_secret:
            form["client_secret"] = self.client_secret

        try:
            async with session.post(
                SPOTIFY_TOKEN_URL,
                data=form,
                timeout=aiohttp.ClientTimeout(total=10),
            ) as resp:
                try:
                    data = await resp.json()
                except Exception:
                    data = {}
                if resp.status == 200 and "access_token" in data:
                    self._apply_token_response(data)
                    return True

                error_code = str(data.get("error") or "")
                if resp.status in (400, 401) and error_code in ("invalid_grant", "unauthorized_client"):
                    self.access_token = None
                    self.refresh_token = ""
                    self.expires_at = 0.0
                    self.last_error = "Spotify session expired. Reconnect in /tur."
                    return False

                self.last_error = str(data.get("error_description") or error_code or f"HTTP {resp.status}")
                return False
        except Exception as exc:
            self.last_error = str(exc)
            return False

    async def fetch_currently_playing(self, session: aiohttp.ClientSession) -> tuple[bool, Optional[str]]:
        """Query Spotify for the currently playing track.

        Returns `(authoritative, track_label)` so transient errors do not clear UI state.
        """
        if not self.connected:
            return True, None

        if not self.access_token or time.time() >= self.expires_at:
            if not await self.refresh_access_token(session):
                return (True, None) if not self.connected else (False, None)

        for attempt in range(2):
            headers = {"Authorization": f"Bearer {self.access_token}"}
            try:
                async with session.get(
                    SPOTIFY_CURRENTLY_PLAYING_URL,
                    headers=headers,
                    timeout=aiohttp.ClientTimeout(total=8),
                ) as resp:
                    if resp.status == 401 and attempt == 0:
                        if await self.refresh_access_token(session):
                            continue
                        return (True, None) if not self.connected else (False, None)

                    if resp.status == 204:
                        self.last_error = None
                        return True, None

                    if resp.status == 200:
                        data = await resp.json()
                        self.last_error = None
                        return True, format_currently_playing(data)

                    self.last_error = f"Spotify API returned HTTP {resp.status}"
                    return False, None
            except Exception as exc:
                self.last_error = str(exc)
                return False, None

        return False, None

    def disconnect(self) -> None:
        """Clear stored Spotify tokens while retaining configured client_id."""
        self.access_token = None
        self.refresh_token = ""
        self.expires_at = 0.0
        self.last_error = None
        self.pending_states.clear()

    def status_snapshot(self, now_playing: Optional[str]) -> dict[str, Any]:
        return {
            "connected": self.connected,
            "has_client_id": bool(self.client_id),
            "client_id": self.client_id,
            "now_playing": now_playing,
            "last_error": self.last_error,
        }
