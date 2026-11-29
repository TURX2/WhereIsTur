"""Configuration loader for WhereIsTur."""

import os
from pathlib import Path
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")

HOST: str = os.getenv("HOST", "0.0.0.0")
PORT: int = int(os.getenv("PORT", "8080"))
TUR_SECRET: str = os.getenv("TUR_SECRET", "tur-live-2026")
APPLE_MAPKIT_TOKEN: str = os.getenv("APPLE_MAPKIT_TOKEN", "").strip()
SPOTIFY_CLIENT_ID: str = os.getenv("SPOTIFY_CLIENT_ID", "").strip()
SPOTIFY_CLIENT_SECRET: str = os.getenv("SPOTIFY_CLIENT_SECRET", "").strip()
SPOTIFY_REFRESH_TOKEN: str = os.getenv("SPOTIFY_REFRESH_TOKEN", "").strip()
STATIC_DIR: Path = BASE_DIR / "static"
