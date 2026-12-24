"""Password login, sessions, and encryption of stored credentials."""

import hashlib
import hmac
import os
import secrets
import time

from cryptography.fernet import Fernet, InvalidToken

from . import db

SESSION_DAYS = 30
_failures: dict[str, list[float]] = {}


def _write_private(name: str, content: bytes) -> bytes:
    path = db.DATA_DIR / name
    if path.exists():
        return path.read_bytes().strip()
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(content)
    return content


def _fernet() -> Fernet:
    return Fernet(_write_private("secret.key", Fernet.generate_key()))


def encrypt(text: str) -> str:
    return _fernet().encrypt(text.encode()).decode()


def decrypt(token: str) -> str:
    if not token:
        return ""
    try:
        return _fernet().decrypt(token.encode()).decode()
    except InvalidToken:
        # secret.key was replaced: the credential has to be entered again.
        return ""


def setup_code() -> str:
    """Needed once, to set the password, so nobody else on the network can."""
    return _write_private("setup-code", secrets.token_hex(4).encode()).decode()


def _hash(password: str, salt: bytes) -> str:
    return hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1).hex()


def set_password(password: str) -> None:
    salt = secrets.token_bytes(16)
    db.put("password", salt.hex() + ":" + _hash(password, salt))
    db.run("DELETE FROM sessions")


def has_password() -> bool:
    return bool(db.get("password"))


def check_password(password: str) -> bool:
    stored = db.get("password")
    if not stored:
        return False
    salt, digest = stored.split(":")
    return hmac.compare_digest(_hash(password, bytes.fromhex(salt)), digest)


def throttled(ip: str) -> bool:
    cutoff = time.time() - 900
    _failures[ip] = [t for t in _failures.get(ip, []) if t > cutoff]
    return len(_failures[ip]) >= 10


def record_failure(ip: str) -> None:
    _failures.setdefault(ip, []).append(time.time())


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def new_session() -> str:
    token = secrets.token_urlsafe(32)
    db.run("DELETE FROM sessions WHERE expires<?", time.time())
    db.run("INSERT INTO sessions VALUES(?,?)", _digest(token), time.time() + SESSION_DAYS * 86400)
    return token


def valid_session(token: str | None) -> bool:
    return bool(token) and bool(
        db.val("SELECT 1 FROM sessions WHERE token=? AND expires>?", _digest(token), time.time())
    )


def end_session(token: str | None) -> None:
    if token:
        db.run("DELETE FROM sessions WHERE token=?", _digest(token))
