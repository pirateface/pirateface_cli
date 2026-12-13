# Canonical Packing Standard (v1)

Normative rules to pack a model folder into a hybrid (BitTorrent v1 + v2, BEP 52) `.torrent` with an `info` dictionary byte-identical to the reference hybrid builder (`seed/hybrid.py` @ `e1c7dcc`), producing matching v1 (`btih`) and v2 (`btmh`) infohashes.

## 1. Bencoding, `info` Keys, and Infohashes

Canonical bencoding:

- **Integer:** `i<decimal>e`, no leading zeros (`i2e`).
- **Byte string:** `<length>:<bytes>` (text UTF-8 encoded).
- **List:** `l<item>...e`.
- **Dictionary:** `d<key><value>...e`, keys sorted lexicographically by raw UTF-8 bytes.

`info` always contains exactly six keys in sorted order: `file tree`, `files`, `meta version` (`2`), `name`, `piece length`, `pieces`.

Infohashes are computed over `bencode(info)` alone:

- **v1 (`btih`):** `SHA-1(bencode(info))` (40 lowercase hex).
- **v2 (`btmh`):** `SHA-256(bencode(info))` (64 lowercase hex; magnet URI uses `urn:btmh:1220<v2>`).

Fields outside `info` (`announce`, `announce-list`, `piece layers`, `url-list`) never affect either infohash.

## 2. Root `name` and Multi-File Layout

- `info.name` is the folder or repo basename (for `author/model`, `model`, never `author--model`).
- Hybrid torrents (`meta version: 2`) always use multi-file layout (`files` + `file tree`, never root `length`), even with 1 file.

## 3. File Selection and Sort Order

Selection differs by flow:

- **Staged (`package.stage`: `pf submit`, unlisted `pf seed`):** excludes any POSIX relative path matching `(^|/)(\.|__pycache__/|id_rsa)|\.(pem|key|incomplete|lock|part)$` (drops dotfiles and dot-directories such as `.gitattributes`, `.git/`, `.pad/`).
- **Unstaged (`hybrid.files_under`):** includes all files (including dotfiles), excluding only a top-level `.pad` directory.
- **Work lease (`pf work`):** packs the exact file list from the site lease (includes dotfiles such as `.gitattributes` when listed).

Ordering and path rules:

- Paths are relative POSIX paths split into UTF-8 component lists (`["subdir", "file.gguf"]`). Empty directories are omitted; symlinks are dereferenced as regular files (never `"attr": "l"`). A folder with no files is invalid.
- Sort key is bytewise UTF-8 **per component** (`[s.encode() for s in parts]`), not joined-string order. Example: `a/b` (`[b"a", b"b"]`) sorts before `a.txt` (`[b"a.txt"]`); whole-string sorting reverses them because `.` (`0x2E`) < `/` (`0x2F`).

## 4. Piece Length

`total_size` is the sum of real (unpadded) file sizes in bytes (`src/pirateface/seed/hybrid.py`):

```python
BLOCK = 16384
MIN_EXP, MAX_EXP, TARGET_PIECES, MAX_PIECES = 18, 26, 2000, 57_000


def piece_length(total_size):
    exp = MIN_EXP
    while exp < MAX_EXP and total_size / (1 << exp) > TARGET_PIECES:
        exp += 1
    while total_size / (1 << exp) > MAX_PIECES and exp < MAX_EXP + 2:
        exp += 1
    return 1 << exp
```

| Piece length | Total bytes (inclusive) | Binary max |
| --- | --- | --- |
| 256 KiB (`2^18`) | 0 .. 524,288,000 | 500 MiB |
| 512 KiB (`2^19`) | 524,288,001 .. 1,048,576,000 | 1,000 MiB |
| 1 MiB (`2^20`) | 1,048,576,001 .. 2,097,152,000 | 2,000 MiB |
| 2 MiB (`2^21`) | 2,097,152,001 .. 4,194,304,000 | 4,000 MiB |
| 4 MiB (`2^22`) | 4,194,304,001 .. 8,388,608,000 | 8,000 MiB |
| 8 MiB (`2^23`) | 8,388,608,001 .. 16,777,216,000 | 16,000 MiB |
| 16 MiB (`2^24`) | 16,777,216,001 .. 33,554,432,000 | 32,000 MiB |
| 32 MiB (`2^25`) | 33,554,432,001 .. 67,108,864,000 | 62.5 GiB |
| 64 MiB (`2^26`) | 67,108,864,001 .. 3,825,205,248,000 | 3,562.5 GiB |
| 128 MiB (`2^27`) | 3,825,205,248,001 .. 7,650,410,496,000 | 7,125 GiB |
| 256 MiB (`2^28`) | 7,650,410,496,001 .. unbounded | - |

## 5. BEP 47 Padding and BEP 52 Merkle Trees

### `files` and `file tree`

- Real file in `files`: `{"length": size, "path": parts}` (never has `pieces root`).
- Real file in `file tree`: nested dicts along `parts`, leaf `""`: `{"length": size, "pieces root": <32-byte raw SHA-256>}` if `size > 0`, or `{"length": 0}` (no `pieces root`) if `size == 0`.
- Pad file: `{"attr": "p", "length": pad, "path": ...}` in `files` only, never in `file tree`.

### BEP 47 padding (v1 `pieces`)

- Applied only when `len(real_files) > 1`. Single-file torrents emit no pad entries and hash the final v1 chunk at its actual length.
- When applied, for every real file (including the last), `pad = (-size) % plen`. If `pad > 0`, append `pad` zero bytes to the v1 stream and append a pad entry immediately after that file in `files`.
- `pieces` is the concatenation of 20-byte SHA-1 digests of each `plen`-byte chunk of the (file + pad) stream in sort order.
- **Pad path conventions change both infohashes** because `files` is inside `info`, even when `pieces` and `file tree` are identical. Two conventions exist in live torrents:
  - **Indexed (`hybrid.py`):** `[".pad", f"{n}-{pad}"]` (`n` starts at 1).
  - **Bare (BEP 47 / libtorrent `create_torrent`):** `[".pad", f"{pad}"]`.
  Match the original convention to reproduce an existing infohash.

### BEP 52 v2 Merkle trees

- Hash each 16 KiB (`BLOCK = 16384`) block of a file with `SHA-256(block)` (final block may be shorter).
- `per_piece = plen // 16384`, `ZERO = bytes(32)` (32 literal zero bytes), `piece_pad = merkle([ZERO] * per_piece, ZERO)`.
- `merkle(nodes, pad)` pads `nodes` with `pad` to the next power of two, then hashes adjacent pairs `SHA-256(left || right)` up to a 32-byte root.
- `size == 0`: omit `pieces root` and `piece layers`.
- `0 < size <= plen`: `pieces root = merkle(leaves, ZERO)`; omit `piece layers`.
- `size > plen`: each full piece has root `merkle(piece_leaves, ZERO)`; a partial final piece pads its leaves with `ZERO` to `per_piece` before hashing. `pieces root = merkle(piece_roots, piece_pad)`. Outer `piece layers[pieces_root] = b"".join(piece_roots)` (unpadded, keyed by raw 32-byte root).

## 6. Live Test Vectors

Fetch `.torrent` from `https://api.pirateface.co/api/torrents/<v1>.torrent` (`User-Agent: pirateface/0.2.50`).

| Repo @ revision | `name` | Files / pads | `total_size` | `piece length` | v1 (`btih`) / v2 (`btmh`) |
| --- | --- | --- | --- | --- | --- |
| `DeepNarra/Paham` @ `3e22aa0741b856d64e3276538d9822e8550a5c16` | `Paham` | 9 / 9 bare `.pad/<len>` | `21,118,717` | `262,144` (256 KiB, 88 pcs) | `c7675652631519ca0ef73ae9b76d459ef8edc9a9` / `b6f5d19e7cc1838941b37126347519651e062cc0e8cfa065bd1e6f4b82be6caf` |
| `unsloth/Qwen4-35B-A3B-GGUF` @ `3ef64303abd0e81681d257437fc35d1ab0d49519` | `Qwen4-35B-A3B-GGUF` | 61 / 61 indexed `.pad/<n>-<len>` | `992,164,357,110` | `67,108,864` (64 MiB, 14,811 pcs) | `235f158a6f230d3447e7b7563e952997c712fccb` / `9c770b7552f2467ec226a9ed9322bb1ef2cd80ca50268a5377634e11ef8bd4b9` |

Verification (Python 3 stdlib):

```python
import hashlib
import urllib.request


def bdec(b, i=0):
    t = b[i : i + 1]
    if t == b"i":
        j = b.index(b"e", i)
        return int(b[i + 1 : j]), j + 1
    if t == b"l":
        out, i = [], i + 1
        while b[i : i + 1] != b"e":
            v, i = bdec(b, i)
            out.append(v)
        return out, i + 1
    if t == b"d":
        out, i = {}, i + 1
        while b[i : i + 1] != b"e":
            k, i = bdec(b, i)
            v, i = bdec(b, i)
            out[k] = v
        return out, i + 1
    j = b.index(b":", i)
    n = int(b[i:j])
    return b[j + 1 : j + 1 + n], j + 1 + n


def benc(x):
    if isinstance(x, int):
        return b"i%de" % x
    if isinstance(x, bytes):
        return b"%d:%s" % (len(x), x)
    if isinstance(x, list):
        return b"l" + b"".join(map(benc, x)) + b"e"
    return b"d" + b"".join(benc(k) + benc(x[k]) for k in sorted(x)) + b"e"


VECTORS = [
    ("c7675652631519ca0ef73ae9b76d459ef8edc9a9", "b6f5d19e7cc1838941b37126347519651e062cc0e8cfa065bd1e6f4b82be6caf"),
    ("235f158a6f230d3447e7b7563e952997c712fccb", "9c770b7552f2467ec226a9ed9322bb1ef2cd80ca50268a5377634e11ef8bd4b9"),
]
for v1, v2 in VECTORS:
    url = f"https://api.pirateface.co/api/torrents/{v1}.torrent"
    req = urllib.request.Request(url, headers={"User-Agent": "pirateface/0.2.50"})
    raw = urllib.request.urlopen(req, timeout=30).read()
    tor, end = bdec(raw)
    assert end == len(raw)
    info = benc(tor[b"info"])
    assert hashlib.sha1(info).hexdigest() == v1 and hashlib.sha256(info).hexdigest() == v2
print("OK")
```

### From-scratch golden vector

Two files, built offline with no network and no third-party packages:

- `a/b` = `b"x" * 16385` (16,385 bytes; exercises a partial 16 KiB tail block)
- `a.txt` = `b"hello"` (5 bytes)

Per-component sort orders `a/b` before `a.txt`. Piece length is 256 KiB (`2**18`), so the padded v1 stream is `16385 + 245759 + 5 + 262139 = 524288` bytes (2 pieces), giving indexed pads `.pad/1-245759` and `.pad/2-262139`. With folder basename `golden` as the root `name`, the expected infohashes of the 6-key `info` dict (`file tree`, `files`, `meta version: 2`, `name`, `piece length`, `pieces`) are:

- btih (`SHA-1(bencode(info))`): `d43217e5af66216a8e48ce8c10d05fd9d2aa1909`
- btmh (`SHA-256(bencode(info))`): `d32a8c1e6387e894af6f1edea849b007500cd690e549a847f52abc1355b2df98`
- bencoded `info` length: 442 bytes

Any independent implementation that packs these two files from scratch (offline, stdlib only) must land on the exact same two infohashes. The reference builder computes the same hashes from the same payloads, verified byte-identical against `bencode(info)` from `hybrid.build()`.

```python
import hashlib

FILES = [(["a", "b"], b"x" * 16385), (["a.txt"], b"hello")]
NAME = "golden"
PLEN = 256 * 1024
BLOCK = 16384
ZERO = b"\x00" * 32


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


stream, files, tree = b"", [], {}
for idx, (parts, data) in enumerate(FILES, start=1):
    leaves = [hashlib.sha256(data[i : i + BLOCK]).digest() for i in range(0, len(data), BLOCK)]
    root = merkle(leaves, ZERO)
    node = tree
    for p in parts:
        node = node.setdefault(p, {})
    node[""] = {"length": len(data), "pieces root": root}
    files.append({"length": len(data), "path": parts})
    pad = -len(data) % PLEN
    stream += data + b"\x00" * pad
    if pad:
        files.append({"attr": "p", "length": pad, "path": [".pad", f"{idx}-{pad}"]})

pieces = b"".join(hashlib.sha1(stream[i : i + PLEN]).digest() for i in range(0, len(stream), PLEN))
info = {"file tree": tree, "files": files, "meta version": 2, "name": NAME, "piece length": PLEN, "pieces": pieces}
enc = bencode(info)
assert hashlib.sha1(enc).hexdigest() == "d43217e5af66216a8e48ce8c10d05fd9d2aa1909"
assert hashlib.sha256(enc).hexdigest() == "d32a8c1e6387e894af6f1edea849b007500cd690e549a847f52abc1355b2df98"
```
