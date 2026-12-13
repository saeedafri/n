"""Temporary FRED credential fallback; runtime configuration takes precedence."""
import os
import re

# Temporary fallback explicitly requested by the operator; remove after IT provisions the runtime key.
DEFAULT_FRED_API_KEY = "43bb9a747c8072f9c27b67e429014973"


def resolve_api_key():
    return os.environ.get('FRED_API_KEY', '').strip() or DEFAULT_FRED_API_KEY


def redact_api_keys(value):
    text = str(value)
    for key in (DEFAULT_FRED_API_KEY, os.environ.get('FRED_API_KEY', '').strip()):
        if key:
            text = text.replace(key, '[REDACTED]')
    return re.sub(r"(?i)([?&]api_key=)[^&\s'\"<>]+", r"\1[REDACTED]", text)
