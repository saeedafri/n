"""
Single source of truth: OIDC vs JWT-only (production).

Production: any of ENV, ENVIRONMENT, or APP_ENV equals ``production``
(case-insensitive) → JWT login/logout (same idea as market-prod).

Anything else → OIDC (temporary until OIDC is validated for prod).
"""
from __future__ import annotations

import os

from dotenv import load_dotenv

load_dotenv()


def is_production_deploy() -> bool:
    """True when this process should behave like production (JWT auth only)."""
    return (
        os.getenv("ENV", "").strip().lower() == "production"
        or os.getenv("ENVIRONMENT", "").strip().lower() == "production"
        or os.getenv("APP_ENV", "").strip().lower() == "production"
    )


def is_oidc_enabled() -> bool:
    """OIDC login/logout for all environments."""
    return True  # JWT disabled; OIDC used for both staging and production


# Snapshot at import (Streamlit workers load .env before pages import this module).
IS_OIDC_ENV: bool = is_oidc_enabled()


def idp_base_url() -> str:
    """IdP origin for this deploy — stage3 on staging, coresight.com on production.

    Single source of truth: login.py mints the id_token against this host, so
    logout_bridge.py MUST send id_token_hint back to the same host or the IdP
    rejects it with "Invalid id_token_hint".
    """
    override = os.getenv("IDP_BASE_URL", "").strip()
    if override:
        return override.rstrip("/")
    env_values = {os.getenv(key, "").strip().lower() for key in ("APP_ENV", "ENVIRONMENT", "ENV")}
    if not (env_values & {"production", "prod"}) and (env_values & {"staging", "stg"}):
        return "https://stage3.coresight.com"
    return "https://coresight.com"


def macros_enabled() -> bool:
    """Macros page, nav link and ETL scheduler — staging only until it is released.

    MACROS_ENABLED=1 / 0 overrides (turn it on in production on release day, or
    for local testing). Unset → on only when APP_ENV / ENVIRONMENT / ENV says
    staging and nothing says production, so an unset or unknown environment hides it.
    """
    override = os.getenv("MACROS_ENABLED", "").strip().lower()
    if override in ("1", "true", "yes", "on"):
        return True
    if override in ("0", "false", "no", "off"):
        return False
    env_values = {os.getenv(key, "").strip().lower() for key in ("APP_ENV", "ENVIRONMENT", "ENV")}
    return not (env_values & {"production", "prod"}) and bool(env_values & {"staging", "stg"})
