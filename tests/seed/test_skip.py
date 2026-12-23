"""The staged-path filter: the key and credential names it must keep out, and the model files it must keep."""

import unittest

from pirateface._internal.skip import is_skipped_dir, is_skipped_path


class SkipPaths(unittest.TestCase):
    def test_ssh_keys_of_every_type_are_left_out(self):
        for name in (
            "id_rsa",
            "id_dsa",
            "id_ecdsa",
            "id_ed25519",
            "id_ed25519_sk",
            "id_ecdsa_sk",
            "ID_RSA",
            "config/id_rsa",
            ".ssh/id_ed25519",
            "id_rsa.pub",
        ):
            with self.subTest(name=name):
                self.assertTrue(is_skipped_path(name), name)

    def test_credential_and_certificate_files_are_left_out(self):
        for name in ("server.key", "cert.pem", "vault.ppk", "bundle.p12", "bundle.pfx", "passwords.kdbx", "CERT.PEM"):
            with self.subTest(name=name):
                self.assertTrue(is_skipped_path(name), name)

    def test_model_files_stay(self):
        for name in (
            "model.safetensors",
            "part-00001.gguf",
            "config.json",
            "tokenizer.json",
            "model-00001-of-00002.safetensors",
        ):
            with self.subTest(name=name):
                self.assertFalse(is_skipped_path(name), name)

    def test_directories(self):
        self.assertTrue(is_skipped_dir(".git"))
        self.assertTrue(is_skipped_dir("__pycache__"))
        self.assertTrue(is_skipped_dir("normal/.hidden"))
        self.assertFalse(is_skipped_dir("normal"))
