"""Unit tests for security primitives."""

from __future__ import annotations

import unittest

from app.security import (
    LoginRateLimiter,
    SecretBox,
    constant_time_equals,
    hash_password,
    hash_token,
    mask_secret,
    verify_password,
)


class SecurityTests(unittest.TestCase):
    def test_scrypt_password_hash_and_verify(self) -> None:
        h1 = hash_password("MyStrongPass123!")
        h2 = hash_password("MyStrongPass123!")
        self.assertNotEqual(h1, h2)  # unique random salt
        self.assertTrue(verify_password("MyStrongPass123!", h1))
        self.assertTrue(verify_password("MyStrongPass123!", h2))
        self.assertFalse(verify_password("WrongPass123!", h1))
        self.assertFalse(verify_password("", h1))
        self.assertFalse(verify_password("MyStrongPass123!", "invalid-format"))

    def test_password_min_length_enforced(self) -> None:
        with self.assertRaises(ValueError):
            hash_password("short")

    def test_secret_box_roundtrip(self) -> None:
        box = SecretBox("super-secret-master-key-for-testing-123456")
        encrypted = box.encrypt("abcdef0123456789")
        self.assertTrue(encrypted.startswith("enc:"))
        self.assertNotIn("abcdef", encrypted)
        self.assertEqual(box.decrypt(encrypted), "abcdef0123456789")

        # Wrong key fails safely without throwing
        other_box = SecretBox("different-master-key")
        self.assertEqual(other_box.decrypt(encrypted), "")

    def test_mask_secret_and_tokens(self) -> None:
        self.assertEqual(mask_secret("0123456789abcdef"), "0123••••cdef")
        self.assertEqual(mask_secret("short"), "••••••")
        self.assertEqual(mask_secret(""), "")
        self.assertTrue(constant_time_equals(hash_token("abc"), hash_token("abc")))
        self.assertFalse(constant_time_equals(hash_token("abc"), hash_token("abd")))

    def test_login_rate_limiter_lockout_and_reset(self) -> None:
        limiter = LoginRateLimiter(max_attempts=3, window_seconds=60, lockout_seconds=30)
        self.assertEqual(limiter.check("1.2.3.4")[0], True)
        self.assertEqual(limiter.record_failure("1.2.3.4"), 0)
        self.assertEqual(limiter.record_failure("1.2.3.4"), 0)
        lockout = limiter.record_failure("1.2.3.4")
        self.assertEqual(lockout, 30)

        allowed, retry_after = limiter.check("1.2.3.4")
        self.assertFalse(allowed)
        self.assertGreater(retry_after, 0)

        # Different IP unaffected
        self.assertTrue(limiter.check("5.6.7.8")[0])

        limiter.record_success("1.2.3.4")
        self.assertTrue(limiter.check("1.2.3.4")[0])


if __name__ == "__main__":
    unittest.main()
