"""Settings you change in the board (model choice, home city) and encrypted marketplace logins.

Plain settings live in the `settings` table. Passwords are encrypted with Fernet; the key is a file outside the
database (FLIPBOARD_SECRET_KEY_FILE, default /etc/flipboard/secret.key), so a copy of the database alone does not
reveal them. Passwords are never sent back to the browser.
"""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
from typing import Any

from cryptography.fernet import Fernet, InvalidToken

from .db import now

DEFAULTS: dict[str, str] = {
    "codex_model": "gpt-6-luna",
    "codex_effort": "max",
    "codex_fallback_model": "gpt-6.1-sol",
    "codex_fallback_effort": "low",
    "home_city": "Vilnius",
    "auto_negotiate_default": "off",  # new approvals start with the AI negotiating (on) or with you (off)
    "max_auto_messages": "6",  # per card; after that the card waits for you
    "delivery_address": "",
    "deal_alert_markup": "25",  # Discord ping when target resale ≥ this % above the price; empty or 0 = off
    "stale_deal_hours": "48",  # found/candidate cards nobody acted on are discarded after this; 0 = keep forever
    "scam_margin_pct": "150",  # profit at least this % of the buy price is too good to be true; 0 = off
    "discord_ping_user_id": "",  # your Discord user ID, mentioned in deal pings so your phone buzzes
    "vinted_autologin": "on",  # sign in again with the saved Vinted login after a confirmed logout (guarded)  # for Skelbiu sellers who ship; Vinted handles delivery itself
}
PLATFORMS = ("skelbiu", "vinted")


NUMERIC = {"max_auto_messages": (int, 1, 20), "deal_alert_markup": (float, 0, 500), "scam_margin_pct": (float, 0, 1000),
           "stale_deal_hours": (int, 0, 720)}


def validate(key: str, value: str | None) -> None:
    """Raise ValueError if `value` cannot be saved for `key` (empty means "use the default")."""
    spec = NUMERIC.get(key)
    if value is None or spec is None:
        return
    kind, low, high = spec
    try:
        n = kind(value)
        ok = low <= n <= high and math.isfinite(n)
    except (ValueError, OverflowError):
        ok = False
    if not ok:
        raise ValueError(f"{key} must be a {'whole number' if kind is int else 'number'} between {low} and {high}")


def get(db: Any, key: str) -> str | None:
    row = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    for value in (row["value"] if row else None, os.environ.get(f"FLIPBOARD_{key.upper()}")):
        if value not in (None, ""):
            try:
                validate(key, value)
                return value
            except ValueError:  # old stored values or bad environment overrides must not break readers
                pass
    return DEFAULTS.get(key)


def put(db: Any, key: str, value: str | None) -> None:
    db.execute(
        "INSERT INTO settings (key, value, updated_at) VALUES (?,?,?)"
        " ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
        (key, value, now()),
    )


def _key_file() -> Path:
    return Path(os.environ.get("FLIPBOARD_SECRET_KEY_FILE", "/etc/flipboard/secret.key"))


def _fernet(create: bool = False) -> Fernet:
    path = _key_file()
    if not path.exists():
        if not create:
            raise RuntimeError(f"secret key file {path} is missing")
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(Fernet.generate_key())
    return Fernet(path.read_bytes().strip())


def save_login(db: Any, platform: str, username: str, password: str | None) -> None:
    """Store a login. An empty password keeps the saved one (the form never shows it)."""
    if platform not in PLATFORMS:
        raise ValueError(f"unknown platform {platform!r}")
    old = load_login(db, platform)
    if not password and old:
        password = old["password"]
    if not username and not password:
        put(db, f"login:{platform}", None)
        return
    token = _fernet(create=True).encrypt(json.dumps({"username": username, "password": password or ""}).encode())
    put(db, f"login:{platform}", token.decode())


def delete_login(db: Any, platform: str) -> None:
    put(db, f"login:{platform}", None)


def load_login(db: Any, platform: str) -> dict[str, str] | None:
    """Decrypted {username, password}, or None if not saved (or the key is gone)."""
    row = db.execute("SELECT value FROM settings WHERE key=?", (f"login:{platform}",)).fetchone()
    if not row or not row["value"]:
        return None
    try:
        return json.loads(_fernet().decrypt(row["value"].encode()))
    except (InvalidToken, RuntimeError, ValueError):
        return None


def login_updated_at(db: Any, platform: str) -> str | None:
    row = db.execute("SELECT updated_at FROM settings WHERE key=?", (f"login:{platform}",)).fetchone()
    return row["updated_at"] if row else None


def login_summary(db: Any) -> dict[str, dict[str, Any]]:
    """What the settings page may show: username and whether a password is saved."""
    out = {}
    for p in PLATFORMS:
        login = load_login(db, p)
        out[p] = {"username": login["username"] if login else "", "has_password": bool(login and login["password"])}
    return out
