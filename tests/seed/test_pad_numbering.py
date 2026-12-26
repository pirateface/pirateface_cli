"""How v1.1 numbers its pad files, checked against the frozen cases (tests/packing/v1.1.json) with a packer written
from docs/PACKING_ERRATA.md alone, independent of pf's own code. The frozen cases are what pf produced when v1.1 was
published; the spec's offline example (section 6) numbers pads by the file's position instead, which agrees only
until a file needs no pad."""

import base64
import hashlib
import json
import unittest
from pathlib import Path

CASES = json.loads(Path(__file__).parents[2].joinpath("tests/packing/v1.1.json").read_text(encoding="utf-8"))["cases"]
BLOCK = 16384
ZERO = bytes(32)


def content(file):
    """The bytes of one case file, by the case file's own content rule."""
    if file["content"] == "zeros":
        return bytes(file["size"])
    out, n = b"", 0
    while len(out) < file["size"]:
        out += hashlib.sha256(f"{file['path']}\n{n}".encode()).digest()
        n += 1
    return out[: file["size"]]


def merkle(leaves, pad):
    n = 1
    while n < len(leaves):
        n *= 2
    layer = leaves + [pad] * (n - len(leaves))
    while len(layer) > 1:
        layer = [hashlib.sha256(layer[i] + layer[i + 1]).digest() for i in range(0, len(layer), 2)]
    return layer[0]


def bencode(x):
    if isinstance(x, int):
        return b"i%de" % x
    if isinstance(x, str):
        x = x.encode()
    if isinstance(x, bytes):
        return b"%d:%s" % (len(x), x)
    if isinstance(x, list):
        return b"l" + b"".join(map(bencode, x)) + b"e"
    return b"d" + b"".join(bencode(k) + bencode(x[k]) for k in sorted(x)) + b"e"


def pack(case, number):
    """The info dictionary of a case, with pads named by number(file_position, pads_so_far)."""
    torrent, by_path = case["torrent"], {f["path"]: f for f in case["files"]}
    plen, packed = torrent["piece_length"], torrent["packed"]
    padded = len(packed) > 1
    stream, files, tree, pads = b"", [], {}, 0
    for position, path in enumerate(packed, start=1):
        data = content(by_path[path])
        parts = path.split("/")
        entry = {"length": len(data)}
        if data:
            entry["pieces root"] = merkle(
                [hashlib.sha256(data[i : i + BLOCK]).digest() for i in range(0, len(data), BLOCK)], ZERO
            )
        node = tree
        for p in parts:
            node = node.setdefault(p, {})
        node[""] = entry
        files.append({"length": len(data), "path": parts})
        pad = -len(data) % plen if padded else 0
        stream += data + bytes(pad)
        if pad:
            pads += 1
            files.append({"attr": "p", "length": pad, "path": [".pad", f"{number(position, pads)}-{pad}"]})
    pieces = b"".join(hashlib.sha1(stream[i : i + plen]).digest() for i in range(0, len(stream), plen))
    return {
        "file tree": tree,
        "files": files,
        "meta version": 2,
        "name": torrent["name"],
        "piece length": plen,
        "pieces": pieces,
    }


def counted_pads(_position, pads):
    return pads


def file_position(position, _pads):
    return position


class PadNumbering(unittest.TestCase):
    def test_counting_pads_reproduces_every_frozen_case(self):
        for case in CASES:
            with self.subTest(case=case["id"]):
                enc = bencode(pack(case, counted_pads))
                self.assertEqual(base64.b64encode(enc).decode(), case["torrent"]["info"])
                self.assertEqual(hashlib.sha1(enc).hexdigest(), case["torrent"]["v1"])
                self.assertEqual(hashlib.sha256(enc).hexdigest(), case["torrent"]["v2"])

    def test_numbering_by_file_position_breaks_cases_with_a_file_that_needs_no_pad(self):
        broken = {
            c["id"] for c in CASES if hashlib.sha1(bencode(pack(c, file_position))).hexdigest() != c["torrent"]["v1"]
        }
        self.assertEqual(broken, {"empty-files", "sizes-and-padding"})


if __name__ == "__main__":
    unittest.main()
