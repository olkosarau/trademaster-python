import os
import unittest
from unittest import mock

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app import rotate_key, security


class Clock:
    now = 1000.0

    def __call__(self):
        return self.now


class LimiterTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.limiter = security.Limiter(self.clock)

    def test_login_is_limited_per_ip_and_recovers(self):
        for _ in range(10):
            self.assertEqual(self.limiter.check("POST", "/api/v1/auth/telegram", "1.1.1.1"), 0)
        wait = self.limiter.check("POST", "/api/v1/auth/telegram", "1.1.1.1")
        self.assertTrue(1 <= wait <= 61)
        self.assertEqual(self.limiter.check("POST", "/api/v1/auth/telegram", "2.2.2.2"), 0)
        self.clock.now += 61
        self.assertEqual(self.limiter.check("POST", "/api/v1/auth/telegram", "1.1.1.1"), 0)

    def test_key_changes_are_strict_but_reads_are_not(self):
        for _ in range(10):
            self.limiter.check("PUT", "/api/v1/me/bybit/live", "ip")
        self.assertGreater(self.limiter.check("PUT", "/api/v1/me/bybit/live", "ip"), 0)
        self.assertEqual(self.limiter.check("GET", "/api/v1/me", "other"), 0)

    def test_general_cap_and_untracked_paths(self):
        for _ in range(security.GENERAL[0]):
            self.assertEqual(self.limiter.check("GET", "/api/v1/robot", "ip"), 0)
        self.assertGreater(self.limiter.check("GET", "/api/v1/robot", "ip"), 0)
        for path in ("/health", "/telegram/updates", "/cabinet.js"):
            self.assertEqual(self.limiter.check("POST", path, "ip"), 0)

    def test_client_ip_uses_last_forwarded_entry(self):
        scope = {"headers": [(b"x-forwarded-for", b"6.6.6.6, 9.9.9.9")], "client": ("127.0.0.1", 1)}
        self.assertEqual(security.client_ip(scope), "9.9.9.9")
        self.assertEqual(security.client_ip({"headers": [], "client": ("10.0.0.5", 1)}), "10.0.0.5")


class RotationTests(unittest.TestCase):
    def test_reseal_round_trip_and_context_binding(self):
        old, new = AESGCM(bytes(32)), AESGCM(bytes([1]) * 32)
        nonce = os.urandom(12)
        cipher = old.encrypt(nonce, b"secret", b"1:live:k:key")
        fresh, moved = rotate_key.reseal(old, new, nonce, cipher, "1:live:k:key")
        self.assertNotEqual(fresh, nonce)
        self.assertEqual(new.decrypt(fresh, moved, b"1:live:k:key"), b"secret")
        with self.assertRaises(Exception):
            rotate_key.reseal(old, new, nonce, cipher, "2:live:k:key")

    def test_rejects_bad_key_format(self):
        with self.assertRaises(SystemExit):
            rotate_key.aead("short")

    def test_rotate_updates_every_row_atomically_in_one_connection(self):
        old, new = AESGCM(bytes(32)), AESGCM(bytes([1]) * 32)

        def seal(ctx):
            n = os.urandom(12)
            return n, old.encrypt(n, b"x", ctx.encode())

        kn, ke = seal("7:live:abc:key")
        sn, se = seal("7:live:abc:secret")
        bn, bc = seal("7:bot:55")
        writes = []

        class Conn:
            def execute(self, sql, params=()):
                if "FROM api_keys" in sql:
                    return mock.Mock(fetchall=lambda: [("abc", 7, "live", kn, ke, sn, se)])
                if "FROM llm_keys" in sql:
                    return mock.Mock(fetchall=lambda: [])
                if "FROM personal_bots" in sql:
                    return mock.Mock(fetchall=lambda: [(7, 55, bn, bc)])
                writes.append(params)

        self.assertEqual(rotate_key.rotate(Conn(), old, new), (1, 1))
        self.assertEqual(len(writes), 2)
        self.assertEqual(new.decrypt(writes[0][0], writes[0][1], b"7:live:abc:key"), b"x")
        self.assertEqual(new.decrypt(writes[1][0], writes[1][1], b"7:bot:55"), b"x")


if __name__ == "__main__":
    unittest.main()
