# Model Packing Standard: errata

Corrections to the text of a published version. They change no infohash: what a version produces is fixed by its
frozen cases (`tests/packing/v1.1.json` for v1.1), and an erratum only brings the prose in line with them. The
published text (`docs/PACKING_SPEC.md`) is frozen and stays as it was published.

## v1.1, E1: how pad files are numbered

**Where:** section 5, "Pad path conventions" (`n` starts at 1), and the offline example in section 6.

**What the text says:** section 5 says only that `n` starts at 1. The example in section 6 numbers each pad by the
position of the file it follows:

```python
for idx, (parts, data) in enumerate(FILES, start=1):
    ...
    if pad:
        files.append({"attr": "p", "length": pad, "path": [".pad", f"{idx}-{pad}"]})
```

**What v1.1 is:** `n` counts the pad files written so far: the first pad is `.pad/1-<len>`, the next `.pad/2-<len>`,
and so on, with no gaps. A file that needs no pad (an empty file, or one whose size is a whole number of pieces)
does not use up a number.

```python
pads = 0
for parts, data in FILES:
    ...
    if pad:
        pads += 1
        files.append({"attr": "p", "length": pad, "path": [".pad", f"{pads}-{pad}"]})
```

Both give the same torrent until some file needs no pad, so the 477-byte example in section 6 (`74315edc…` /
`d0ec013e…`) does not tell them apart. Two frozen cases do:

| case | files in order | pads |
|---|---|---|
| `empty-files` | `a-empty.txt` (0 B), `b.bin`, `c-empty.txt` (0 B), `sub/__init__.py` (0 B), `z.bin` (1 piece), `zz-empty` (0 B) | `.pad/1-257144` after `b.bin` |
| `sizes-and-padding` | `01.bin` … `12.bin`, where `07.bin` (1 piece) and `09.bin` (2 pieces) need no pad | 10 pads, `.pad/1-…` to `.pad/10-…`, no gaps |

Numbering by file position would name the pad in `empty-files` `.pad/2-257144`, and its infohashes would differ.
`tests/seed/test_pad_numbering.py` packs every frozen v1.1 case from this erratum alone, without pf's code, and gets
the frozen `info` bytes for all of them; numbering by position breaks exactly these two cases.

`src/pirateface/seed/hybrid.py` (`_file_entries`) already numbers pads this way.
