"""Single source of truth for the CORS origin policy.

Used by both Starlette's CORSMiddleware and the exception handlers that add
CORS headers to error responses. The staging-channel pattern MUST be matched
with ``fullmatch``: ``re.match`` only anchors the start, so
``https://taxasge-dev--x.web.app.attacker.example`` would be accepted and
reflected with ``Access-Control-Allow-Credentials: true``.
"""
import re
from typing import Dict, List, Pattern

PROD_ORIGINS: List[str] = [
    "https://taxasge.emacsah.com",           # Custom domain (Cloud Run frontend)
    "https://taxasge-frontend-staging-xrlbgdr5eq-uc.a.run.app",  # Cloud Run direct URL
    "https://taxasge-dev.web.app",
    "https://taxasge-pro.web.app",
    "https://taxasge-dev.firebaseapp.com",
    "https://taxasge-pro.firebaseapp.com",
]
DEV_ORIGINS: List[str] = [
    "http://localhost:3000",
    "http://localhost:3001",
]

# Firebase Hosting / Cloud Run preview channels: https://PROJECT--CHANNEL-ID.web.app
STAGING_ORIGIN_REGEX = r"https://taxasge-(dev|frontend-staging)--[\w-]+\.(web\.app|run\.app)"
_STAGING_ORIGIN_RE: Pattern[str] = re.compile(STAGING_ORIGIN_REGEX)


def allowed_origins(debug: bool) -> List[str]:
    return (DEV_ORIGINS + PROD_ORIGINS) if debug else list(PROD_ORIGINS)


def is_allowed_origin(origin: str, debug: bool) -> bool:
    if not origin:
        return False
    return origin in allowed_origins(debug) or _STAGING_ORIGIN_RE.fullmatch(origin) is not None


def cors_headers_for(origin: str, debug: bool) -> Dict[str, str]:
    """CORS headers for an error response, or {} when the origin is not allowed."""
    if not is_allowed_origin(origin, debug):
        return {}
    return {
        "Access-Control-Allow-Origin": origin,
        "Access-Control-Allow-Credentials": "true",
        "Access-Control-Allow-Methods": "GET, POST, PUT, DELETE, OPTIONS, PATCH",
        "Access-Control-Allow-Headers": "*",
        "Vary": "Origin",
    }
