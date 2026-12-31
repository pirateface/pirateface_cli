"""The resume file stays compatible with the original single-buffer reader and writer."""

import contextlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import libtorrent as lt

from pirateface._internal import atomic
from pirateface.fleet import resume


class ResumeIO(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / "x").write_bytes(b"data")
        fs = lt.file_storage()
        lt.add_files(fs, str(self.root / "x"))
        torrent = lt.create_torrent(fs)
        lt.set_piece_hashes(torrent, str(self.root))
        ti = lt.torrent_info(torrent.generate())
        self.atp = lt.add_torrent_params()
        self.atp.ti = ti
        self.atp.info_hashes = ti.info_hashes()
        self.key = str(ti.info_hashes().get_best())
        self.path = resume._path(self.root, self.key)
        self.path.parent.mkdir()
        self.blob = lt.bencode(lt.write_resume_data(self.atp))
        self.handle = SimpleNamespace(
            lock=contextlib.nullcontext(),
            status=lambda: SimpleNamespace(state=lt.torrent_status.seeding),
            torrent_file=lambda: ti,
        )
        self.enterContext(mock.patch.object(resume.alerts, "resume_data", return_value=self.blob))
        self.addCleanup(resume.forget, self.root, self.key)
        self.files = resume._snapshot(self.root, self.key, ti)
        self.header = json.dumps(self.files).encode() + b"\n"
        resume.expect(self.root, self.key, ti)

    def save(self):
        return resume._save_one(self.root, self.key, self.handle)

    def load(self):
        return resume.attach_resume(self.atp, self.root, self.key)

    def test_old_record_and_new_record_are_interchangeable(self):
        original = self.header + self.blob
        self.path.write_bytes(original)
        self.assertEqual(str(self.load().info_hashes.get_best()), self.key)
        self.assertTrue(self.save())
        self.assertEqual(self.path.read_bytes(), original)
        head, _, blob = self.path.read_bytes().partition(b"\n")
        self.assertEqual(json.loads(head), self.files)
        self.assertEqual(str(lt.read_resume_data(blob).info_hashes.get_best()), self.key)

    def test_rejected_header_never_requests_the_payload(self):
        fdopen = os.fdopen

        @contextlib.contextmanager
        def observe(fd, mode):
            with fdopen(fd, mode) as stream:
                try:
                    yield mock.Mock(wraps=stream, read=read)
                finally:
                    positions.append(stream.tell())

        for head in (b"[]\n", b"bad\n", b"{", b"x" * (8 << 20), self.header):
            with self.subTest(prefix=head[:10]):
                self.path.write_bytes(head + b"x" * 32768)
                positions, read = [], mock.Mock()
                with (
                    mock.patch.object(resume, "_cap", return_value=16 << 20),
                    mock.patch.object(resume, "_opens", return_value=False) as opens,
                    mock.patch.object(os, "fdopen", observe),
                ):
                    self.assertIsNone(self.load())
                read.assert_not_called()
                self.assertEqual(opens.called, head == self.header)
                end = len(head) if head.endswith(b"\n") else min(self.path.stat().st_size, 8 << 20)
                self.assertEqual(positions, [end])

    def test_matching_headers_on_both_sides_of_eight_mib(self):
        for size in ((8 << 20) - 1, 8 << 20, (8 << 20) + 1):
            with self.subTest(size=size):
                files = {"x" * (size - len(b'{"": null}\n')): None}
                with (
                    mock.patch.object(resume, "_snapshot", return_value=files),
                    mock.patch.object(resume, "_cap", return_value=size + len(self.blob)),
                ):
                    resume.expect(self.root, self.key, self.atp.ti)
                    self.assertTrue(self.save())
                    self.assertEqual(self.path.stat().st_size, size + len(self.blob))
                    self.assertIsNotNone(self.load())

    def test_incomplete_or_changing_record_never_reaches_libtorrent(self):
        with mock.patch.object(lt, "read_resume_data") as parse:
            for data in (b"", self.header[:-1], self.header):
                self.path.write_bytes(data)
                self.assertIsNone(self.load())
            self.path.write_bytes(self.header + self.blob)
            st = self.path.stat()
            for delta in (-1, 1):
                changed = SimpleNamespace(st_size=st.st_size + delta, st_mode=st.st_mode)
                with mock.patch.object(os, "fstat", return_value=changed):
                    self.assertIsNone(self.load())
            parse.assert_not_called()

    def test_file_changed_while_reading_the_payload(self):
        self.path.write_bytes(self.header + self.blob)
        with (
            mock.patch.object(resume, "_snapshot", side_effect=[self.files, {"x": [4, 1]}]),
            mock.patch.object(lt, "read_resume_data") as parse,
        ):
            self.assertIsNone(self.load())
            parse.assert_not_called()

    def test_file_became_unreadable_while_reading_the_payload(self):
        self.path.write_bytes(self.header + self.blob)
        with (
            mock.patch.object(resume, "_opens", side_effect=[True, False]),
            mock.patch.object(lt, "read_resume_data") as parse,
        ):
            self.assertIsNone(self.load())
            parse.assert_not_called()

    def test_limit_counts_header_and_blob_before_replacement(self):
        self.path.write_bytes(b"old")
        limit = len(self.header) + len(self.blob) - 1
        with mock.patch.object(resume, "_cap", return_value=limit), self.assertRaises(resume._OverCapError):
            self.save()
        self.assertEqual(self.path.read_bytes(), b"old")

    def test_failed_replace_preserves_previous_record(self):
        self.path.write_bytes(self.header + self.blob)
        with mock.patch.object(atomic, "_replace", side_effect=OSError), self.assertRaises(OSError):
            self.save()
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])
        self.assertIsNotNone(self.load())
