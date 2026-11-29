"""End-to-end async tests for WhereIsTur MVP."""

import base64
import unittest
from urllib.parse import parse_qs, urlparse

from aiohttp.test_utils import TestClient, TestServer

from server.app import STATE_KEY, create_app, sync_spotify_now_playing
from server.spotify import format_currently_playing
from server.state import WhereIsTurState


class WhereIsTurTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.secret = "test-secret"
        self.app = create_app(
            tur_secret=self.secret,
            mapkit_token="",
            use_network_geocoder=False,
        )
        self.server = TestServer(self.app)
        self.client = TestClient(self.server)
        await self.client.start_server()

    async def asyncTearDown(self) -> None:
        await self.client.close()

    async def test_tur_auth_rejects_invalid_and_accepts_valid(self) -> None:
        bad = await self.client.post("/api/tur/auth", json={"secret": "wrong"})
        self.assertEqual(bad.status, 401)

        good = await self.client.post("/api/tur/auth", json={"secret": self.secret})
        self.assertEqual(good.status, 200)
        data = await good.json()
        self.assertTrue(data["ok"])

    async def test_offline_by_default_denies_viewers(self) -> None:
        status_resp = await self.client.get("/api/status")
        status_data = await status_resp.json()
        self.assertFalse(status_data["online"])
        self.assertNotIn("preview_center", status_data)

        verify_resp = await self.client.post(
            "/api/verify-viewer",
            json={"lat": 38.9586, "lng": -77.3570},
        )
        verify_data = await verify_resp.json()
        self.assertFalse(verify_data["allowed"])
        self.assertTrue(verify_data["offline"])
        self.assertEqual(verify_data["reason"], "Tur is currently offline.")

    async def test_same_state_rule_privacy_and_viewer_count(self) -> None:
        state: WhereIsTurState = self.app[STATE_KEY]

        async with self.client.ws_connect(f"/ws/tur?secret={self.secret}") as tur_ws:
            init_msg = await tur_ws.receive_json()
            self.assertEqual(init_msg["type"], "state_sync")
            self.assertFalse(init_msg["tracking_enabled"])

            # Turn tracking ON and send Tur's location in Leesburg, VA
            await tur_ws.send_json({"type": "set_tracking", "enabled": True})
            sync_msg = await tur_ws.receive_json()
            self.assertTrue(sync_msg["tracking_enabled"])

            await tur_ws.send_json(
                {
                    "type": "location_update",
                    "lat": 39.1157,
                    "lng": -77.5636,
                    "speed_mph": 47,
                    "heading": 90,
                }
            )
            ack = await tur_ws.receive_json()
            self.assertEqual(ack["type"], "tur_location_ack")
            self.assertEqual(ack["state_code"], "VA")

            # Out-of-state viewers (MD and WV) must be denied
            md_resp = await self.client.post(
                "/api/verify-viewer",
                json={"lat": 39.0840, "lng": -77.1528},
            )
            self.assertFalse((await md_resp.json())["allowed"])

            wv_resp = await self.client.post(
                "/api/verify-viewer",
                json={"lat": 39.4562, "lng": -77.9639},
            )
            self.assertFalse((await wv_resp.json())["allowed"])

            # Same-state viewer in Reston, VA must be allowed
            va_resp = await self.client.post(
                "/api/verify-viewer",
                json={"lat": 38.9586, "lng": -77.3570},
            )
            va_data = await va_resp.json()
            self.assertTrue(va_data["allowed"])
            self.assertEqual(va_data["region"], "Reston, VA")

            # Connect viewer WebSocket
            async with self.client.ws_connect(
                f"/ws/viewer?token={va_data['viewer_token']}"
            ) as viewer_ws:
                loc_msg = await viewer_ws.receive_json()
                self.assertEqual(loc_msg["type"], "tur_location")
                self.assertEqual(loc_msg["speed_mph"], 47)
                self.assertEqual(loc_msg["heading"], 90.0)
                self.assertEqual(loc_msg["viewer_count"], 1)

                # Tur receives notification with city/state only, never coordinates
                joined_msg = await tur_ws.receive_json()
                self.assertEqual(joined_msg["type"], "viewer_joined")
                self.assertEqual(joined_msg["region"], "Reston, VA")
                self.assertEqual(joined_msg["viewer_count"], 1)
                self.assertNotIn("lat", joined_msg)
                self.assertNotIn("lng", joined_msg)

                # Verify no viewer coordinates are stored in server state
                self.assertEqual(state.viewer_count, 1)
                session = next(iter(state.active_viewers.values()))
                self.assertFalse(hasattr(session, "lat"))
                self.assertFalse(hasattr(session, "lng"))

            # Viewer left -> count decrements automatically
            count_msg = await tur_ws.receive_json()
            self.assertEqual(count_msg["type"], "viewer_count")
            self.assertEqual(count_msg["viewer_count"], 0)

    async def test_tracking_off_disconnects_viewers_and_clears_location(self) -> None:
        state: WhereIsTurState = self.app[STATE_KEY]

        async with self.client.ws_connect(f"/ws/tur?secret={self.secret}") as tur_ws:
            await tur_ws.receive_json()  # state_sync
            await tur_ws.send_json({"type": "set_tracking", "enabled": True})
            await tur_ws.receive_json()  # state_sync
            await tur_ws.send_json(
                {
                    "type": "location_update",
                    "lat": 39.1157,
                    "lng": -77.5636,
                    "speed_mph": 22,
                    "heading": 180,
                }
            )
            await tur_ws.receive_json()  # ack

            va_resp = await self.client.post(
                "/api/verify-viewer",
                json={"lat": 38.9586, "lng": -77.3570},
            )
            token = (await va_resp.json())["viewer_token"]

            async with self.client.ws_connect(f"/ws/viewer?token={token}") as viewer_ws:
                await viewer_ws.receive_json()  # initial tur_location
                await tur_ws.receive_json()  # viewer_joined

                # Turn tracking OFF
                await tur_ws.send_json({"type": "set_tracking", "enabled": False})
                off_msg = await viewer_ws.receive_json()
                self.assertEqual(off_msg["type"], "tracking_off")
                self.assertEqual(off_msg["message"], "Tur is currently offline.")

            self.assertIsNone(state.tur_location)
            self.assertEqual(state.viewer_count, 0)

    async def test_state_crossing_disconnects_out_of_state_viewer(self) -> None:
        async with self.client.ws_connect(f"/ws/tur?secret={self.secret}") as tur_ws:
            await tur_ws.receive_json()
            await tur_ws.send_json({"type": "set_tracking", "enabled": True})
            await tur_ws.receive_json()
            await tur_ws.send_json(
                {
                    "type": "location_update",
                    "lat": 39.1157,
                    "lng": -77.5636,
                    "speed_mph": 55,
                    "heading": 45,
                }
            )
            await tur_ws.receive_json()

            va_resp = await self.client.post(
                "/api/verify-viewer",
                json={"lat": 38.9586, "lng": -77.3570},
            )
            token = (await va_resp.json())["viewer_token"]

            async with self.client.ws_connect(f"/ws/viewer?token={token}") as viewer_ws:
                await viewer_ws.receive_json()  # initial tur_location
                await tur_ws.receive_json()  # viewer_joined

                # Tur drives into Maryland (Rockville, MD)
                await tur_ws.send_json(
                    {
                        "type": "location_update",
                        "lat": 39.0840,
                        "lng": -77.1528,
                        "speed_mph": 55,
                        "heading": 45,
                    }
                )
                mismatch = await viewer_ws.receive_json()
                self.assertEqual(mismatch["type"], "state_mismatch")

    async def test_http_background_push_endpoints_and_decimal_speed(self) -> None:
        # Reject invalid secret
        bad = await self.client.post(
            "/api/tur/tracking",
            json={"secret": "wrong", "enabled": True},
        )
        self.assertEqual(bad.status, 401)

        # Reject location push while tracking is disabled
        disabled_push = await self.client.post(
            "/api/tur/location",
            json={"secret": self.secret, "lat": 39.1157, "lng": -77.5636, "speed_mph": 12.4},
        )
        self.assertEqual(disabled_push.status, 409)

        # Enable tracking via HTTP
        on_resp = await self.client.post(
            "/api/tur/tracking",
            json={"secret": self.secret, "enabled": True},
        )
        self.assertEqual(on_resp.status, 200)
        self.assertTrue((await on_resp.json())["tracking_enabled"])

        # Push decimal speed location via HTTP
        push_resp = await self.client.post(
            "/api/tur/location",
            json={
                "secret": self.secret,
                "lat": 39.1157,
                "lng": -77.5636,
                "speed_mph": 23.74,
                "heading": 180.5,
            },
        )
        self.assertEqual(push_resp.status, 200)
        push_data = await push_resp.json()
        self.assertTrue(push_data["ok"])
        self.assertEqual(push_data["state_code"], "VA")

        # State snapshot reflects tracking and Tur's state
        state_resp = await self.client.post(
            "/api/tur/state",
            json={"secret": self.secret},
        )
        state_data = await state_resp.json()
        self.assertTrue(state_data["tracking_enabled"])
        self.assertEqual(state_data["tur_state"], "VA")

        # Online status includes coarse 0.1-deg preview center without exact GPS
        online_status = await (await self.client.get("/api/status")).json()
        self.assertTrue(online_status["online"])
        self.assertEqual(online_status["preview_center"], {"lat": 39.1, "lng": -77.6})

        # Verify viewer receives 1-decimal speed
        va_resp = await self.client.post(
            "/api/verify-viewer",
            json={"lat": 38.9586, "lng": -77.3570},
        )
        token = (await va_resp.json())["viewer_token"]
        async with self.client.ws_connect(f"/ws/viewer?token={token}") as viewer_ws:
            loc_msg = await viewer_ws.receive_json()
            self.assertEqual(loc_msg["speed_mph"], 23.7)

        # Turn tracking OFF via HTTP
        off_resp = await self.client.post(
            "/api/tur/tracking",
            json={"secret": self.secret, "enabled": False},
        )
        self.assertFalse((await off_resp.json())["tracking_enabled"])

    async def test_owntracks_webhook_and_config(self) -> None:
        # Invalid secret rejected
        bad = await self.client.post(
            "/api/owntracks?secret=wrong",
            json={"_type": "location", "lat": 39.1157, "lon": -77.5636},
        )
        self.assertEqual(bad.status, 401)

        # Random passive ping ("p") while offline must NOT enable tracking
        ping = await self.client.post(
            f"/api/owntracks?secret={self.secret}",
            json={"_type": "location", "lat": 39.1157, "lon": -77.5636, "t": "p"},
        )
        self.assertEqual(ping.status, 200)
        self.assertEqual(await ping.json(), [])
        self.assertFalse((await (await self.client.get("/api/status")).json())["online"])

        # Active OwnTracks update automatically enables tracking, converts km/h -> mph
        # 50 km/h == 31.1 mph
        move = await self.client.post(
            f"/api/owntracks?secret={self.secret}",
            json={
                "_type": "location",
                "lat": 39.1157,
                "lon": -77.5636,
                "vel": 50,
                "cog": 142,
                "t": "t",
            },
        )
        self.assertEqual(move.status, 200)
        self.assertEqual(await move.json(), [])
        self.assertTrue((await (await self.client.get("/api/status")).json())["online"])

        # Same-state viewer sees OwnTracks position and converted mph
        va_resp = await self.client.post(
            "/api/verify-viewer",
            json={"lat": 38.9586, "lng": -77.3570},
        )
        token = (await va_resp.json())["viewer_token"]
        async with self.client.ws_connect(f"/ws/viewer?token={token}") as viewer_ws:
            loc = await viewer_ws.receive_json()
            self.assertEqual(loc["speed_mph"], 31.1)
            self.assertEqual(loc["heading"], 142.0)

        # Manual [OFF] puts Tur offline and ignores passive move timer for cooldown
        await self.client.post(
            "/api/tur/tracking",
            json={"secret": self.secret, "enabled": False},
        )
        passive_after_off = await self.client.post(
            f"/api/owntracks?secret={self.secret}",
            json={"_type": "location", "lat": 39.1157, "lon": -77.5636, "t": "t"},
        )
        self.assertEqual(passive_after_off.status, 200)
        self.assertFalse((await (await self.client.get("/api/status")).json())["online"])

        # Manual Publish ("u") with Basic Auth re-enables immediately even right after [OFF]
        basic_token = base64.b64encode(f"tur:{self.secret}".encode()).decode()
        manual_pub = await self.client.post(
            "/api/owntracks",
            headers={"Authorization": f"Basic {basic_token}"},
            json={"_type": "location", "lat": 39.1157, "lon": -77.5636, "t": "u"},
        )
        self.assertEqual(manual_pub.status, 200)
        self.assertTrue((await (await self.client.get("/api/status")).json())["online"])

        # Downloadable .otrc configuration works
        otrc = await self.client.get(f"/api/owntracks/config.otrc?secret={self.secret}")
        self.assertEqual(otrc.status, 200)
        otrc_json = await otrc.json()
        self.assertEqual(otrc_json["_type"], "configuration")
        self.assertEqual(otrc_json["mode"], 3)
        self.assertEqual(otrc_json["monitoring"], 2)
        self.assertEqual(otrc_json["locatorInterval"], 1)
        self.assertEqual(otrc_json["ignoreInaccurateLocations"], 0)

        # Bearing fallback computes heading when OwnTracks omits cog between moving fixes
        await self.client.post(
            f"/api/owntracks?secret={self.secret}",
            json={"_type": "location", "lat": 39.1167, "lon": -77.5636, "t": "t"},
        )
        snap = await (await self.client.post("/api/tur/state", json={"secret": self.secret})).json()
        # Moved straight North -> bearing near 0 deg (359..1)
        self.assertLessEqual(min(snap["last_heading"], 360.0 - snap["last_heading"]), 2.0)

        # Config API returns canonical deep link + otrc
        cfg_resp = await self.client.get(f"/api/owntracks/config?secret={self.secret}")
        cfg_json = await cfg_resp.json()
        self.assertTrue(cfg_json["ok"])
        self.assertTrue(cfg_json["deep_link"].startswith("owntracks:///config?inline="))

    async def test_spotify_pkce_oauth_polling_and_viewer_delivery(self) -> None:
        self.assertIsNone(format_currently_playing({"is_playing": False, "item": {"name": "X"}}))
        self.assertEqual(
            format_currently_playing(
                {
                    "is_playing": True,
                    "item": {
                        "name": "Blinding Lights",
                        "artists": [{"name": "The Weeknd"}],
                    },
                }
            ),
            "Blinding Lights — The Weeknd",
        )

        class _FakeResponse:
            def __init__(self, status: int, payload: dict) -> None:
                self.status = status
                self._payload = payload

            async def json(self) -> dict:
                return self._payload

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb) -> None:
                return None

        class _FakeSpotifyClient:
            def __init__(self) -> None:
                self.player_responses: list[_FakeResponse] = [
                    _FakeResponse(
                        200,
                        {
                            "is_playing": True,
                            "item": {
                                "name": "Nights",
                                "artists": [{"name": "Frank Ocean"}],
                            },
                        },
                    ),
                    # Simulate 401 -> refresh_token -> retry success with new song
                    _FakeResponse(401, {"error": {"status": 401}}),
                    _FakeResponse(
                        200,
                        {
                            "is_playing": True,
                            "item": {
                                "name": "Starboy",
                                "artists": [{"name": "The Weeknd"}, {"name": "Daft Punk"}],
                            },
                        },
                    ),
                    # Paused / nothing playing
                    _FakeResponse(204, {}),
                ]

            def post(self, url: str, data=None, timeout=None):
                if data and data.get("grant_type") == "authorization_code":
                    return _FakeResponse(
                        200,
                        {
                            "access_token": "acc-1",
                            "refresh_token": "ref-1",
                            "expires_in": 3600,
                        },
                    )
                if data and data.get("grant_type") == "refresh_token":
                    return _FakeResponse(
                        200,
                        {
                            "access_token": "acc-2",
                            "refresh_token": "ref-2",
                            "expires_in": 3600,
                        },
                    )
                return _FakeResponse(400, {"error": "invalid_request"})

            def get(self, url: str, headers=None, timeout=None):
                return self.player_responses.pop(0)

            async def close(self) -> None:
                return None

        fake_client = _FakeSpotifyClient()
        spotify_app = create_app(
            tur_secret=self.secret,
            mapkit_token="",
            use_network_geocoder=False,
            http_client=fake_client,
        )
        spotify_client = TestClient(TestServer(spotify_app))
        await spotify_client.start_server()
        try:
            # Requires Client ID when none configured
            missing_cid = await spotify_client.post(
                "/api/spotify/auth-url",
                json={"secret": self.secret},
            )
            self.assertEqual(missing_cid.status, 400)

            # Generates valid Spotify PKCE auth URL
            auth_resp = await spotify_client.post(
                "/api/spotify/auth-url",
                json={"secret": self.secret, "client_id": "test-spotify-client"},
            )
            self.assertEqual(auth_resp.status, 200)
            auth_data = await auth_resp.json()
            self.assertTrue(auth_data["ok"])
            parsed = urlparse(auth_data["auth_url"])
            qs = parse_qs(parsed.query)
            self.assertEqual(qs["client_id"][0], "test-spotify-client")
            self.assertEqual(qs["code_challenge_method"][0], "S256")
            self.assertEqual(qs["scope"][0], "user-read-currently-playing")
            oauth_state = qs["state"][0]

            # Turn tracking on and publish VA location before callback completes
            await spotify_client.post(
                "/api/tur/tracking",
                json={"secret": self.secret, "enabled": True},
            )
            await spotify_client.post(
                "/api/tur/location",
                json={"secret": self.secret, "lat": 39.1157, "lng": -77.5636, "speed_mph": 35, "heading": 90},
            )

            async with spotify_client.ws_connect(f"/ws/tur?secret={self.secret}") as tur_ws:
                init_sync = await tur_ws.receive_json()
                self.assertFalse(init_sync["spotify_connected"])

                cb_resp = await spotify_client.get(
                    f"/api/spotify/callback?code=auth-code-123&state={oauth_state}"
                )
                self.assertEqual(cb_resp.status, 200)
                cb_html = await cb_resp.text()
                self.assertIn("Spotify connected!", cb_html)

                # Should have received now_playing on Tur WS
                msg = await tur_ws.receive_json()
                while msg["type"] != "now_playing":
                    msg = await tur_ws.receive_json()
                self.assertEqual(msg["now_playing"], "Nights — Frank Ocean")

                # Same-state viewer receives current now_playing inside initial tur_location and live updates
                va_resp = await spotify_client.post(
                    "/api/verify-viewer",
                    json={"lat": 38.9586, "lng": -77.3570},
                )
                viewer_token = (await va_resp.json())["viewer_token"]
                async with spotify_client.ws_connect(f"/ws/viewer?token={viewer_token}") as viewer_ws:
                    initial_loc = await viewer_ws.receive_json()
                    self.assertEqual(initial_loc["now_playing"], "Nights — Frank Ocean")

                    # Trigger next poll -> hits 401, refreshes token, fetches new multi-artist track
                    await sync_spotify_now_playing(spotify_app)
                    track_update = await viewer_ws.receive_json()
                    self.assertEqual(track_update["type"], "now_playing")
                    self.assertEqual(track_update["now_playing"], "Starboy — The Weeknd, Daft Punk")

                    # Trigger pause (204) -> clears track cleanly
                    await sync_spotify_now_playing(spotify_app)
                    pause_update = await viewer_ws.receive_json()
                    self.assertEqual(pause_update["type"], "now_playing")
                    self.assertIsNone(pause_update["now_playing"])

                # Status shows updated refresh token after refresh_token rotation
                status_resp = await spotify_client.post(
                    "/api/spotify/status",
                    json={"secret": self.secret},
                )
                status_json = await status_resp.json()
                self.assertTrue(status_json["connected"])
                self.assertEqual(status_json["refresh_token"], "ref-2")

                # Disconnect clears credentials
                disc_resp = await spotify_client.post(
                    "/api/spotify/disconnect",
                    json={"secret": self.secret},
                )
                disc_json = await disc_resp.json()
                self.assertFalse(disc_json["connected"])
                self.assertEqual(disc_json["refresh_token"], "")
        finally:
            await spotify_client.close()


if __name__ == "__main__":
    unittest.main()
