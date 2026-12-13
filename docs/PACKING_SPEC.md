# PirateFace Canonical Packing Standard (v1)

This document specifies the exact rules PirateFace uses to turn a model folder into a hybrid (BitTorrent v1 + v2, BEP 52) `.torrent` file. Any tool that follows these rules produces a byte-identical `info` dictionary and therefore the same v1 infohash (`btih`) and v2 infohash (`btmh`).

Every rule below is verified against the reference implementation in `pirateface_cli` at commit `e1c7dcc` and against live `.torrent` files published on Pirate Face. Line numbers refer to that commit.

## 1. Canonical Bencoding and Infohashes

All dictionaries in the torrent file use canonical bencoding (`src/pirateface/seed/hybrid.py:31`):

- **Integers:** `i<decimal>e` with no leading zeros (for example, `i2e`).
- **Byte strings:** `<length>:<bytes>`. Python `str` values are encoded as UTF-8 first.
- **Lists:** `l<item>...e`.
- **Dictionaries:** `d<key><value>...e` with keys sorted lexicographically by their raw UTF-8 bytes (`_key`, `hybrid.py:43`).

The root `info` dictionary always has these six keys, in this exact sorted order:

1. `file tree`
2. `files`
3. `meta version`
4. `name`
5. `piece length`
6. `pieces`

The two infohashes are computed over the canonical bencoding of `info` alone (`hybrid.py:341`):

- **v1 infohash:** `SHA-1(bencode(info))`, 40 lowercase hex characters.
- **v2 infohash:** `SHA-256(bencode(info))`, 64 lowercase hex characters.

A hybrid magnet URI carries both (`src/pirateface/seed/package.py:204`):

```text
magnet:?xt=urn:btih:<v1>&xt=urn:btmh:1220<v2>&dn=<url-encoded-name>&tr=<url-encoded-tracker>
```

`1220` is the multihash prefix for SHA-256 (`0x12` algorithm code, `0x20` 32-byte digest length).

## 2. Root `info.name` and Single-File vs Multi-File Torrents

`info.name` is always the root folder name of the torrent, never `author--model`:

| Entry point | Source of `info.name` |
| --- | --- |
| `hybrid.build(root, ...)` (`hybrid.py:132`) | `root.absolute().name` (folder basename) |
| `hybrid.build_from(name, ...)` (`hybrid.py:247`) | Explicit `name` argument |
| `pf submit --repo author/model ./Folder` (`seed/submit/command.py:109`) | `--name` if given, else `./Folder` basename |
| `pf seed author/model` on an unlisted repo (`seed/submit/command.py:51`) | `model` (`repo.split("/")[1]`) |
| `pf work` (`work/build.py:74`) | `model` (`repo.split("/")[1]`) |
| `pf seed --upgrade` (`seed/upgrade/execute.py:17`) | Existing listed torrent's `name` |

`author--model` (`src/pirateface/_internal/folders.py:5`) is only the on-disk seed folder convention (`~/pirateface-seeds/<author>--<model>/files/<name>`), shared with the Hugging Face cache layout (`models--<author>--<model>`). Live torrents use names such as `Paham` and `Qwen4-35B-A3B-GGUF`.

**Layout for one file vs many files:** BEP 52 hybrid torrents (`"meta version": 2`) always use the multi-file layout, even when the folder contains only one file. `info` always has `files` and `file tree`; there is never a root-level `length` key. A one-file torrent simply has one entry in `files` and no pad file. Only legacy v1-only single-file torrents put `length` at the root of `info` and use `info.name` as the file name.

## 3. File Inclusion, Exclusions, Symlinks, and Portability

### 3.1 File selection differs by entry point

| Flow | How the file list is built | Dotfiles / `.gitattributes` |
| --- | --- | --- |
| `pf submit` and unlisted `pf seed` (`submit/helpers.py:65` -> `package.stage`) | `package.stage` walks the folder, applies `SKIP`, checks symlinks and `unportable`, then passes the staged path list to `hybrid.build(..., paths=paths)` | **Excluded** (`SKIP` drops any component starting with `.`) |
| `hybrid.build(root)` with `paths=None` (`hybrid.py:119`) | `hybrid.files_under(root)` walks everything following symlinks; only a top-level `.pad` folder is excluded | **Included** |
| `pf work` (`work/build.py:74`) | Uses `job["files"]` from the site lease, sorted with `hybrid.torrent_order` (`work/checkpoint.py:35`) | **Included** when listed by the site (verified live) |
| Hugging Face comparison map (`seed/hub.py:26`) | `hidden(path)` drops any path with a component starting with `.` | Excluded from the comparison map |

`package.stage` returns the exact `included` list, and `build_torrent` passes it to `hybrid.build(..., paths=paths)`. Files present on disk that were refused or skipped during staging are never hashed or published. A top-level `.pad` directory is also excluded by `files_under` so that rebuilding a folder that a client has already seeded does not pack downloaded pad bytes into the torrent.

### 3.2 Exact `SKIP` regex (`seed/package.py:16`)

```python
SKIP = re.compile(r"(^|/)(\.|__pycache__/|id_rsa)|\.(pem|key|incomplete|lock|part)$")
```

It is matched against the POSIX relative path from the source root:

- `(^|/)\.`: any file or directory component starting with `.` (`.gitattributes`, `.git/`, `.cache/`, `.env`, `.github/`, `.pad/`).
- `(^|/)__pycache__/`: any `__pycache__` directory.
- `(^|/)id_rsa`: any file or directory named `id_rsa`.
- `\.(pem|key|incomplete|lock|part)$`: any path ending in `.pem`, `.key`, `.incomplete`, `.lock`, or `.part`.

Skipped files are reported and left out. A skipped symlinked directory is also left out rather than raising an error.

### 3.3 Symlinks and Windows junctions (`seed/package.py:21-45, 131`)

- The staging walk uses `os.walk(src, topdown=True, followlinks=True)` because the Hugging Face cache stores snapshot files as symlinks into `blobs/`.
- Resolved directory paths are tracked in a `seen` set. A directory reached a second time through a link back up the tree is pruned so cycles and aliases never pack the same model twice.
- A symlink or junction (file or directory) may be followed only when `_allowed_link(target, src_root)` is true:
  1. The resolved target stays inside `src_root`, or
  2. The target is a Hugging Face hub cache blob: `<cache>/<models--|datasets--|spaces--><author>--<name>/blobs/<hash>` and `src_root` lies under that same model directory's `snapshots/<revision>`. The blob must exist or itself be a symlink.
- Any other link raises `LinkError` and refuses the submission. Windows directory junctions (`os.path.isjunction`) follow the same rule.

### 3.4 Portability checks (`package.py:95`, `listing.py`)

`package.stage` runs `unportable(included)` on all platforms with Windows rules enabled, refusing names rather than renaming them:

- No empty, `.`, or `..` path components, and no backslashes (`\`).
- Windows reserved device names in any component, case-insensitive, with or without an extension: `CON`, `PRN`, `AUX`, `NUL`, `CONIN$`, `CONOUT$`, `COM0`-`COM9`, `LPT0`-`LPT9`, and superscript `1`-`3` forms.
- No Windows-invalid characters (`< > : " \ | ? *` or control characters U+0000-U+001F) and no trailing dot or space.
- No case-fold collisions on any path prefix (`str.casefold()`): `Model/Config.json` and `model/config.json` cannot coexist.
- `listing.collisions` additionally rejects a path that is both a file and a folder, and `listing.info_problems` rejects torrent entries carrying the symlink attribute (`"l"` in `attr`).

## 4. Path Normalization and Sort Order

- Paths are relative to the root folder, use `/` separators, and are split into component lists (`["subdir", "file.gguf"]`). UTF-8 encoding is used for every component.
- Sort key (`hybrid.torrent_order`, `hybrid.py:109`):

  ```python
  def torrent_order(parts):
      return [s.encode() for s in parts]
  ```

  This is a bytewise UTF-8 comparison **per path component**, not a whole-string sort of `"a/b"`.
- Example: `a/b` (`["a", "b"]`) vs `a.txt` (`["a.txt"]`). The first components are `b"a"` and `b"a.txt"`, so `a/b` sorts before `a.txt`. Sorting the joined strings `"a/b"` and `"a.txt"` gives the opposite order because `.` (`0x2E`) sorts before `/` (`0x2F`). Another example is `a/b` vs `a-b/c`: component sort puts `a/b` first (`b"a" < b"a-b"`), while whole-string sort puts `a-b/c` first (`-` `0x2D` < `/` `0x2F`).
- Empty directories are omitted because `file tree` only has leaves for files. A folder with no packable files is refused (`ValueError: no files to put in the torrent`).

## 5. Piece Length Formula and Thresholds

Constants (`hybrid.py:24-28`):

- `BLOCK = 16384` (16 KiB v2 leaf size)
- `MIN_EXP = 18` (256 KiB minimum piece length)
- `MAX_EXP = 26` (64 MiB target-pieces cap)
- `TARGET_PIECES = 2000`
- `MAX_PIECES = 57_000`
- Overflow cap: `MAX_EXP + 2 = 28` (256 MiB maximum piece length)

Exact algorithm (`hybrid.py:47`):

```python
def piece_length(total_size):
    exp = MIN_EXP
    while exp < MAX_EXP and total_size / (1 << exp) > TARGET_PIECES:
        exp += 1
    while total_size / (1 << exp) > MAX_PIECES and exp < MAX_EXP + 2:
        exp += 1
    return 1 << exp
```

`total_size` is the sum of the real (unpadded) file sizes in bytes.

| Piece length | Minimum total bytes | Maximum total bytes | Minimum total (binary) | Maximum total (binary) |
| --- | --- | --- | --- | --- |
| 256 KiB (`2^18`) | 0 | 524,288,000 | 0 | 500 MiB |
| 512 KiB (`2^19`) | 524,288,001 | 1,048,576,000 | 500 MiB + 1 B | 1,000 MiB |
| 1 MiB (`2^20`) | 1,048,576,001 | 2,097,152,000 | 1,000 MiB + 1 B | 2,000 MiB (1.953125 GiB) |
| 2 MiB (`2^21`) | 2,097,152,001 | 4,194,304,000 | 2,000 MiB + 1 B | 4,000 MiB (3.90625 GiB) |
| 4 MiB (`2^22`) | 4,194,304,001 | 8,388,608,000 | 4,000 MiB + 1 B | 8,000 MiB (7.8125 GiB) |
| 8 MiB (`2^23`) | 8,388,608,001 | 16,777,216,000 | 8,000 MiB + 1 B | 16,000 MiB (15.625 GiB) |
| 16 MiB (`2^24`) | 16,777,216,001 | 33,554,432,000 | 16,000 MiB + 1 B | 32,000 MiB (31.25 GiB) |
| 32 MiB (`2^25`) | 33,554,432,001 | 67,108,864,000 | 32,000 MiB + 1 B | 64,000 MiB (62.5 GiB) |
| 64 MiB (`2^26`) | 67,108,864,001 | 3,825,205,248,000 | 62.5 GiB + 1 B | 3,562.5 GiB (3.47900390625 TiB) |
| 128 MiB (`2^27`) | 3,825,205,248,001 | 7,650,410,496,000 | 3,562.5 GiB + 1 B | 7,125 GiB (6.9580078125 TiB) |
| 256 MiB (`2^28`) | 7,650,410,496,001 | Unbounded (see below) | 7,125 GiB + 1 B | Unbounded |

Two details matter for byte-identical implementations:

1. The first loop stops at `MAX_EXP = 26` (64 MiB). Totals above 62.5 GiB stay at 64 MiB until the piece count at 64 MiB exceeds 57,000 (3,825,205,248,000 bytes = 3.8252 TB = 3.47900390625 TiB), not at `2000 * 64 MiB` (128 GiB).
2. The second loop caps at `MAX_EXP + 2 = 28` (256 MiB). Above `57,000 * 256 MiB = 15,300,820,992,000` bytes (13.916015625 TiB), the piece count still exceeds 57,000; the formula remains at 256 MiB, and the resulting `.torrent` exceeds the site's 3 MB upload limit.

## 6. Hybrid `info` Layout, BEP 52 Merkle Trees, and BEP 47 Padding

### 6.1 `files` and `file tree`

For each real file at path components `parts` with `size` bytes (`hybrid.py:321`):

- `files` entry: `{"length": size, "path": parts}`. Pad entries add `"attr": "p"`. `files` entries never contain `pieces root`.
- `file tree` leaf: walk `parts` creating nested dictionaries, then set `node[""] = {"length": size}`. If the file is non-empty, add `"pieces root": <32-byte binary SHA-256>`.
- Pad files appear only in `files`, never in `file tree`.
- Empty files (`size == 0`) have `{"length": 0}` with no `pieces root` key and no `piece layers` entry.

### 6.2 BEP 47 padding (v1 piece stream)

Padding applies when `len(sources) > 1` (`padded = True`). For every file, including the last, `pad = (-size) % plen`. If `pad > 0`, a zero-filled pad entry is appended to `files` immediately after that file:

- PirateFace CLI (`hybrid.py:335`): path `[".pad", f"{pad_index}-{pad}"]` where `pad_index` starts at 1 and increments for each pad in the torrent.
- The v1 piece stream is the concatenation of every file's bytes followed by its pad zeros, in `torrent_order`. `pieces` is the concatenation of 20-byte SHA-1 digests of each `plen`-byte chunk of that stream. The final chunk is hashed at its actual length with no trailing zeros.

### 6.3 BEP 52 v2 Merkle trees

- Leaf hash: `SHA-256(block)` for each 16 KiB (`BLOCK = 16384`) read of the file; the last block of a file may be shorter.
- `per_piece = plen // 16384` (always a power of two).
- `ZERO = bytes(32)` is 32 literal zero bytes, not the SHA-256 of zero bytes.
- `merkle(leaves, ZERO)` pads `leaves` with `ZERO` digests to the next power-of-two width, then repeatedly hashes `SHA-256(left || right)` up to one 32-byte root.
- Every full piece of a file produces a piece root over its `per_piece` leaves.
- Last partial piece of a file with `size > plen`: pad its remaining leaf slots with `ZERO` up to `per_piece` leaves, then compute its piece root.
- File `pieces root` and outer `piece layers` (`_file_v2`, `hybrid.py:191`):
  - `size == 0`: no `pieces root`, no layer.
  - `0 < size <= plen`: `pieces root` is the root of the file's own leaves; no `piece layers` entry.
  - `size > plen`: `pieces root` is the root of the list of all per-piece roots; `piece layers[root]` is the concatenation of those 32-byte per-piece roots (without power-of-two padding). The `piece layers` dictionary key is the raw 32-byte binary root, not hex.

### 6.4 Both pad filename conventions in live torrents

Two pad naming conventions exist in published Pirate Face torrents, and both produce valid swarms:

| Convention | Example `files` paths | Producer |
| --- | --- | --- |
| Indexed `.pad/<n>-<length>` | `.pad/1-67099625`, `.pad/2-57973280` | `pirateface_cli` `hybrid.py` (verified in `unsloth/Qwen4-35B-A3B-GGUF`) |
| Bare `.pad/<length>` | `.pad/254020`, `.pad/261611` | BEP 47 / libtorrent `create_torrent` form (verified in `DeepNarra/Paham`) |

The bare form can collide when two files need the same pad length: Transmission rejects a torrent with duplicate `files` paths, while libtorrent 2.1.1 accepts and seeds it. `hybrid.py` prefixes a 1-based counter so pad paths are unique.

**Pad names change the infohash.** `files` and `file tree` are both inside `info`. Rebuilding `DeepNarra/Paham` from its published bytes with `hybrid.build_from` produces the exact same v1 `pieces` stream and the exact same `file tree`, but indexed pad names change the v1 infohash from `c7675652...` to `47bc7bd7...` and the v2 infohash from `b6f5d19e...` to `6d2f0956...`. To match an existing infohash, you must reproduce the original pad naming convention exactly.

## 7. Fields Outside `info`

The outer `.torrent` dictionary written by `hybrid.py:341` is:

```python
{
    "announce": trackers[0],
    "announce-list": [[t] for t in trackers],
    "info": info,
    "piece layers": layers,
}
```

- **`announce` / `announce-list`:** public trackers (`api.TRACKERS`) for unauthenticated runs, or per-account keyed tracker URLs when a key is present. `package.with_trackers(data, trackers)` (`package.py:189`) rewrites only these two keys.
- **`piece layers`:** omitted from `.torrent` files served by the Pirate Face site (clients fetch layers on demand from `/api/files/<pieces-root>`). Because it sits outside `info`, stripping or adding `piece layers` never changes either infohash.
- **`url-list`:** BEP 19 web seed list added by the site at download time, pointing to the commit-pinned web seed (`https://pirateface.co/api/ws/<owner>/<repo>/<40-char-revision>/`).

`sha1(bencode(info))` and `sha256(bencode(info))` are invariant to tracker URLs, account keys, `piece layers`, and `url-list`. This is verified in the test vectors below.

## 8. Live Test Vectors

Fetch `.torrent` bytes from `https://api.pirateface.co/api/torrents/<v1-infohash>.torrent` with header `User-Agent: pirateface/0.2.50`.

### Vector 1: `DeepNarra/Paham` (bare `.pad/<length>` pads)

- **Revision:** `3e22aa0741b856d64e3276538d9822e8550a5c16`
- **Root `name`:** `Paham`
- **Real files:** 9 (`total_size = 21,118,717` bytes); **pad files:** 9 (bare `.pad/<length>`)
- **Piece length:** `262,144` (256 KiB); **v1 pieces:** 88
- **v1 infohash:** `c7675652631519ca0ef73ae9b76d459ef8edc9a9`
- **v2 infohash:** `b6f5d19e7cc1838941b37126347519651e062cc0e8cfa065bd1e6f4b82be6caf`
- **Magnet `xt`:** `urn:btih:c7675652631519ca0ef73ae9b76d459ef8edc9a9` and `urn:btmh:1220b6f5d19e7cc1838941b37126347519651e062cc0e8cfa065bd1e6f4b82be6caf`
- **`.torrent` SHA-256 (as served):** `bf1a672b15a7d7f78a5ceb0636e9de0adf8ae69f3c49251d9a06edb87d918344` (3,681 bytes)

### Vector 2: `unsloth/Qwen4-35B-A3B-GGUF` (indexed `.pad/<n>-<length>` pads)

- **Revision:** `3ef64303abd0e81681d257437fc35d1ab0d49519`
- **Root `name`:** `Qwen4-35B-A3B-GGUF`
- **Real files:** 61 (`total_size = 992,164,357,110` bytes); **pad files:** 61 (indexed `.pad/<n>-<length>`)
- **Piece length:** `67,108,864` (64 MiB); **v1 pieces:** 14,811
- **v1 infohash:** `235f158a6f230d3447e7b7563e952997c712fccb`
- **v2 infohash:** `9c770b7552f2467ec226a9ed9322bb1ef2cd80ca50268a5377634e11ef8bd4b9`
- **Magnet `xt`:** `urn:btih:235f158a6f230d3447e7b7563e952997c712fccb` and `urn:btmh:12209c770b7552f2467ec226a9ed9322bb1ef2cd80ca50268a5377634e11ef8bd4b9`
- **`.torrent` SHA-256 (as served):** `b363bd57612398a1343b1c5ad94e20cd7419fdd3cc5cfaa014891e2f60e17a09` (312,316 bytes)

### Reference verification script (Python standard library only)

```python
import hashlib
import urllib.request


def bdecode(data, pos=0):
    tag = data[pos : pos + 1]
    if tag == b"i":
        end = data.index(b"e", pos)
        return int(data[pos + 1 : end]), end + 1
    if tag == b"l":
        items, pos = [], pos + 1
        while data[pos : pos + 1] != b"e":
            item, pos = bdecode(data, pos)
            items.append(item)
        return items, pos + 1
    if tag == b"d":
        items, pos = {}, pos + 1
        while data[pos : pos + 1] != b"e":
            key, pos = bdecode(data, pos)
            val, pos = bdecode(data, pos)
            items[key] = val
        return items, pos + 1
    end = data.index(b":", pos)
    n = int(data[pos:end])
    return data[end + 1 : end + 1 + n], end + 1 + n


def bencode(x):
    if isinstance(x, int):
        return b"i%de" % x
    if isinstance(x, str):
        x = x.encode("utf-8")
    if isinstance(x, bytes):
        return b"%d:%s" % (len(x), x)
    if isinstance(x, list):
        return b"l" + b"".join(bencode(i) for i in x) + b"e"
    return (
        b"d"
        + b"".join(bencode(k) + bencode(x[k]) for k in sorted(x, key=lambda k: k.encode() if isinstance(k, str) else k))
        + b"e"
    )


VECTORS = [
    (
        "DeepNarra/Paham",
        "c7675652631519ca0ef73ae9b76d459ef8edc9a9",
        "b6f5d19e7cc1838941b37126347519651e062cc0e8cfa065bd1e6f4b82be6caf",
    ),
    (
        "unsloth/Qwen4-35B-A3B-GGUF",
        "235f158a6f230d3447e7b7563e952997c712fccb",
        "9c770b7552f2467ec226a9ed9322bb1ef2cd80ca50268a5377634e11ef8bd4b9",
    ),
]

for repo, want_v1, want_v2 in VECTORS:
    url = f"https://api.pirateface.co/api/torrents/{want_v1}.torrent"
    req = urllib.request.Request(url, headers={"User-Agent": "pirateface/0.2.50"})
    raw = urllib.request.urlopen(req, timeout=30).read()
    torrent, end = bdecode(raw)
    assert end == len(raw)
    info_bytes = bencode(torrent[b"info"])
    v1 = hashlib.sha1(info_bytes).hexdigest()
    v2 = hashlib.sha256(info_bytes).hexdigest()
    assert v1 == want_v1, (repo, v1)
    assert v2 == want_v2, (repo, v2)
    print(f"{repo}: v1={v1} v2={v2} OK")
```

Expected output:

```text
DeepNarra/Paham: v1=c7675652631519ca0ef73ae9b76d459ef8edc9a9 v2=b6f5d19e7cc1838941b37126347519651e062cc0e8cfa065bd1e6f4b82be6caf OK
unsloth/Qwen4-35B-A3B-GGUF: v1=235f158a6f230d3447e7b7563e952997c712fccb v2=9c770b7552f2467ec226a9ed9322bb1ef2cd80ca50268a5377634e11ef8bd4b9 OK
```
