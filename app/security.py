"""Security primitives: scrypt password hashing, token hashing, secret encryption, login rate limiting."""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import threading
import time
from collections import deque
from typing import Dict, Tuple

from cryptography.fernet import Fernet, InvalidToken

SCRYPT_N = 2**14
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_DKLEN = 32


def hash_password(password: str) -> str:
    """Hash a plaintext password using stdlib scrypt with a unique random salt."""
    if not password or len(password) < 8:
        raise ValueError("Password must be at least 8 characters long")
    salt = secrets.token_bytes(16)
    derived = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=SCRYPT_N,
        r=SCRYPT_R,
        p=SCRYPT_P,
        dklen=SCRYPT_DKLEN,
    )
    salt_b64 = base64.urlsafe_b64encode(salt).decode("ascii")
    hash_b64 = base64.urlsafe_b64encode(derived).decode("ascii")
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${salt_b64}${hash_b64}"


def verify_password(password: str, stored_hash: str) -> bool:
    """Verify a plaintext password against a stored scrypt hash in constant time."""
    if not password or not stored_hash:
        return False
    try:
        parts = stored_hash.split("$")
        if len(parts) != 6 or parts[0] != "scrypt":
            return False
        n = int(parts[1])
        r = int(parts[2])
        p = int(parts[3])
        salt = base64.urlsafe_b64decode(parts[4].encode("ascii"))
        expected = base64.urlsafe_b64decode(parts[5].encode("ascii"))
    except (ValueError, TypeError):
        return False

    derived = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=n,
        r=r,
        p=p,
        dklen=len(expected),
    )
    return hmac.compare_digest(derived, expected)


def generate_token(nbytes: int = 32) -> str:
    """Generate a URL-safe cryptographically random token."""
    return secrets.token_urlsafe(nbytes)


def hash_token(token: str) -> str:
    """Hash an opaque session token with SHA-256 for storage in SQLite."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def constant_time_equals(a: str, b: str) -> bool:
    """Compare two strings in constant time."""
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


def mask_secret(value: str, visible_edge: int = 4) -> str:
    """Return a masked display preview for a sensitive value without exposing it."""
    if not value:
        return ""
    if len(value) <= visible_edge * 2:
        return "•" * max(6, len(value))
    return f"{value[:visible_edge]}••••{value[-visible_edge:]}"


class SecretBox:
    """Authenticated symmetric encryption (Fernet) for sensitive DB settings."""

    def __init__(self, master_secret: str) -> None:
        digest = hashlib.sha256(f"tg-mirror-secret-box:{master_secret}".encode("utf-8")).digest()
        self._fernet = Fernet(base64.urlsafe_b64encode(digest))

    def encrypt(self, plaintext: str) -> str:
        if not plaintext:
            return ""
        token = self._fernet.encrypt(plaintext.encode("utf-8")).decode("ascii")
        return f"enc:{token}"

    def decrypt(self, stored: str) -> str:
        if not stored:
            return ""
        if not stored.startswith("enc:"):
            return stored
        try:
            return self._fernet.decrypt(stored[4:].encode("ascii")).decode("utf-8")
        except InvalidToken:
            return ""


class LoginRateLimiter:
    """In-memory sliding-window brute-force limiter keyed by client IP."""

    def __init__(
        self,
        max_attempts: int = 6,
        window_seconds: int = 300,
        lockout_seconds: int = 300,
    ) -> None:
        self._max_attempts = max_attempts
        self._window = window_seconds
        self._lockout = lockout_seconds
        self._failures: Dict[str, deque[float]] = {}
        self._locked_until: Dict[str, float] = {}
        self._lock = threading.Lock()

    def check(self, key: str) -> Tuple[bool, int]:
        """Return (allowed, retry_after_seconds)."""
        now = time.monotonic()
        with self._lock:
            locked_until = self._locked_until.get(key, 0.0)
            if locked_until > now:
                return False, max(1, int(locked_until - now))
            if key in self._locked_until:
                del self._locked_until[key]
            return True, 0

    def record_failure(self, key: str) -> int:
        """Record a failed login attempt; returns lockout seconds if now locked."""
        now = time.monotonic()
        with self._lock:
            bucket = self._failures.setdefault(key, deque())
            while bucket and now - bucket[0] > self._window:
                bucket.popleft()
            bucket.append(now)

            # Prevent unbounded memory growth from random client IPs
            if len(self._failures) > 4096:
                self._prune_locked(now)

            if len(bucket) >= self._max_attempts:
                self._locked_until[key] = now + self._lockout
                bucket.clear()
                return self._lockout
            return 0

    def record_success(self, key: str) -> None:
        """Clear failed attempts for a key after successful authentication."""
        with self._lock:
            self._failures.pop(key, None)
            self._locked_until.pop(key, None)

    def _prune_locked(self, now: float) -> None:
        stale_keys = [
            k
            for k, q in self._failures.items()
            if not q or (now - q[-1] > self._window)
        ]
        for k in stale_keys:
            self._failures.pop(k, None)
        expired_locks = [k for k, ts in self._locked_until.items() if ts <= now]
        for k in expired_locks:
            self._locked_until.pop(k, None)
