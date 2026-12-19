"""The resumable SHA-256 wrapper at 64-byte boundaries: hashes match hashlib, checkpoints restore, bad states raise."""

import hashlib
import unittest
from unittest.mock import patch

from pirateface.work import resumable_hash
from pirateface.work.resumable_hash import ResumableSHA256


def payload(length):
    return bytes((i * 37 + 11) % 251 for i in range(length))


class ResumableHash(unittest.TestCase):
    def setUp(self):
        try:
            self.sha = ResumableSHA256()
        except RuntimeError as error:
            self.skipTest(f"resumable SHA-256 unavailable: {error}")

    def test_hexdigest_matches_hashlib_for_irregular_chunks(self):
        for length in (0, 1, 63, 64, 65):
            with self.subTest(length=length):
                data = payload(length)
                sha = ResumableSHA256()
                sha.update(data)
                self.assertEqual(sha.hexdigest(), hashlib.sha256(data).hexdigest())
        whole = payload(7000)
        sha = ResumableSHA256()
        offset = 0
        for size in (1, 63, 64, 65, 127, 2, 255, 17, 1024, 3, 4096):
            sha.update(whole[offset : offset + size])
            offset += size
        sha.update(whole[offset:])
        self.assertEqual(sha.hexdigest(), hashlib.sha256(whole).hexdigest())

    def test_checkpoint_restores_at_a_64_byte_boundary(self):
        whole = payload(200)
        sha = ResumableSHA256()
        sha.update(whole[:64])
        state = sha.checkpoint()
        self.assertEqual(len(state), 40)
        restored = ResumableSHA256.restore(state, 64)
        restored.update(whole[64:])
        self.assertEqual(restored.hexdigest(), hashlib.sha256(whole).hexdigest())

    def test_repeated_checkpoint_and_restore_rounds_match_one_hash(self):
        whole = payload(500)
        first = ResumableSHA256()
        first.update(whole[:64])
        state = first.checkpoint()
        second = ResumableSHA256.restore(state, 64)
        second.update(whole[64:256])
        state = second.checkpoint()
        third = ResumableSHA256.restore(state, 256)
        third.update(whole[256:])
        self.assertEqual(third.hexdigest(), hashlib.sha256(whole).hexdigest())

    def test_checkpoint_refuses_lengths_off_the_64_byte_boundary(self):
        for length in (1, 63, 65):
            with self.subTest(length=length):
                sha = ResumableSHA256()
                sha.update(payload(length))
                with self.assertRaisesRegex(ValueError, "64-byte boundary"):
                    sha.checkpoint()
        sha = ResumableSHA256()
        sha.update(payload(64))
        self.assertEqual(len(sha.checkpoint()), 40)
        sha.update(payload(1))
        with self.assertRaisesRegex(ValueError, "64-byte boundary"):
            sha.checkpoint()

    def test_restore_refuses_invalid_state_and_expected_sizes(self):
        sha = ResumableSHA256()
        sha.update(payload(64))
        state = sha.checkpoint()
        cases = (
            ("short state", state[:39], 64),
            ("long state", state + b"\x00", 64),
            ("negative size", state, -64),
            ("unaligned size", state, 65),
            ("off boundary size", state, 63),
            ("recorded length mismatch", state, 128),
        )
        for name, bad_state, expected_size in cases:
            with self.subTest(case=name), self.assertRaises(ValueError):
                ResumableSHA256.restore(bad_state, expected_size)

    def test_constructor_raises_when_native_module_is_absent(self):
        with patch.object(resumable_hash, "resumablesha256", None), self.assertRaises(RuntimeError):
            ResumableSHA256()
