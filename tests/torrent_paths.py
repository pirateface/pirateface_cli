"""File lookup must agree with the listing for both torrent layouts."""

import hashlib
import unittest

import libtorrent as lt

from pirateface.client.files import _file_index, _relative, files_in


class TorrentPaths(unittest.TestCase):
    def torrent(self, **layout):
        info = {
            "name": "model",
            "piece length": 262144,
            "pieces": hashlib.sha1(b"x").digest(),
            **layout,
        }
        return lt.torrent_info(lt.bencode({"info": info})), lt.bdecode(lt.bencode(info))

    def test_one_file_in_multifile_layout(self):
        ti, info = self.torrent(files=[{"length": 1, "path": ["model.gguf"]}])
        self.assertEqual(files_in(info)[0][0], "model.gguf")
        self.assertEqual(_relative(ti, 0), "model.gguf")
        self.assertEqual(_file_index(ti, "model.gguf"), 0)

    def test_one_nested_file_in_multifile_layout(self):
        ti, _ = self.torrent(files=[{"length": 1, "path": ["weights", "model.gguf"]}])
        self.assertEqual(_relative(ti, 0), "weights/model.gguf")
        self.assertEqual(_file_index(ti, "weights/model.gguf"), 0)

    def test_single_file_layout_keeps_the_name(self):
        ti, _ = self.torrent(name="model.gguf", length=1)
        self.assertEqual(_relative(ti, 0), "model.gguf")
        self.assertEqual(_file_index(ti, "model.gguf"), 0)

    def test_multiple_files_keep_relative_paths(self):
        ti, _ = self.torrent(files=[{"length": 1, "path": ["a"]}, {"length": 0, "path": ["b"]}])
        self.assertEqual([_relative(ti, i) for i in range(ti.num_files())], ["a", "b"])
        self.assertEqual(_file_index(ti, "b"), 1)
