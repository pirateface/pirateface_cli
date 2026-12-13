"""The cached index: what a shard is allowed to say, and which build wins.

    uv run --frozen python -m unittest discover -s tests -t . -p "*.py" -v

A shard is untrusted input that arrives over the network and then decides where libtorrent connects. The
tests here hold the two boundaries that matter and the build order that decides what is listed.

No network and no cache: every case builds a temporary shards directory and patches the module at it.
"""

import pathlib
import tempfile
import unittest
import urllib.parse
from unittest import mock

from pirateface import config
from pirateface.index import shards

HASH = "fd55f4db710a8b485d1cbc9fdf251e3e66291c23b97c7215cd97f327687fa9c7"[:40]
HASH2 = "0123456789abcdef0123456789abcdef01234567"
V2 = "1220" + "ab" * 32


def query(magnet):
    return urllib.parse.parse_qs(urllib.parse.urlparse(magnet).query)


def line(repo, infohash=HASH, host="https://pirateface.co", extra="", commit=None):
    ws = f"{host}/api/ws/{repo}" + (f"/{commit}" if commit else "")
    return f"magnet:?xt=urn:btih:{infohash}&ws={urllib.parse.quote(ws, safe='')}{extra}"


class WebSeed(unittest.TestCase):
    """A shard's web seed is the only place the repo id appears, so it is validated rather than trusted."""

    def test_the_sites_own_host_is_accepted(self):
        seed = shards._web_seed_from(query(line("acme/model")))
        self.assertIsNotNone(seed)
        self.assertEqual(seed[:2], ("acme/model", None))

    def test_a_second_web_seed_is_refused(self):
        """libtorrent honours every ws= in a magnet, so a second one is an unchecked server."""
        one = line("acme/model").split("&ws=")[0]
        ws = urllib.parse.quote("https://pirateface.co/api/ws/acme/model", safe="")
        other = urllib.parse.quote("https://elsewhere.test/api/ws/acme/model", safe="")
        self.assertIsNone(shards._web_seed_from(query(f"{one}&ws={ws}&ws={other}")))

    def test_another_host_is_refused(self):
        self.assertIsNone(shards._web_seed_from(query(line("acme/model", host="https://elsewhere.test"))))

    def test_a_non_http_scheme_is_refused(self):
        self.assertIsNone(shards._web_seed_from(query(line("acme/model", host="ftp://pirateface.co"))))

    def test_a_traversal_segment_is_refused(self):
        self.assertIsNone(shards._web_seed_from(query(line("../model"))))

    def test_a_truncated_path_is_refused(self):
        """Four path parts are the minimum: api, ws, owner, name."""
        ws = urllib.parse.quote("https://pirateface.co/api/ws/acme", safe="")
        magnet = f"magnet:?xt=urn:btih:{HASH}&ws={ws}"
        self.assertIsNone(shards._web_seed_from(query(magnet)))

    def test_a_path_that_is_not_the_ws_endpoint_is_refused(self):
        ws = urllib.parse.quote("https://pirateface.co/api/x/acme/model", safe="")
        magnet = f"magnet:?xt=urn:btih:{HASH}&ws={ws}"
        self.assertIsNone(shards._web_seed_from(query(magnet)))

    def test_a_commit_is_kept_only_when_it_is_a_full_id(self):
        full = "c83096543dbc1f5d1a9f0e6b2b8f0f1c2d3e4f5a"
        self.assertEqual(shards._web_seed_from(query(line("acme/model", commit=full)))[1], full)
        self.assertIsNone(shards._web_seed_from(query(line("acme/model", commit="c830965")))[1])

    def test_the_configured_api_host_counts_as_the_site(self):
        """A mirror is configured by pointing PF_API at it; its shards must then be usable."""
        host = urllib.parse.urlsplit(config.API).hostname
        seed = shards._web_seed_from(query(line("acme/model", host=f"https://{host}")))
        self.assertIsNotNone(seed)


class Magnet(unittest.TestCase):
    """A magnet is rebuilt from the validated parts, so a shard cannot decorate a lookup."""

    def build(self, magnet, trackers=("udp://tracker.pirateface.co:6969/announce",)):
        with mock.patch.object(shards.api, "TRACKERS", list(trackers)):
            query_ = query(magnet)
            seed = shards._web_seed_from(query_)
            return shards._magnet_for(shards._infohash_from(query_), query_, seed[2]), seed

    def test_the_shards_own_tracker_is_never_carried(self):
        """A shard that names a tracker would announce the user's IP and infohash to a host it chose."""
        built, _seed = self.build(
            line("acme/model", extra="&tr=" + urllib.parse.quote("udp://evil.test:1337", safe=""))
        )
        self.assertNotIn("evil.test", built)
        self.assertIn("tr=udp%3A%2F%2Ftracker.pirateface.co%3A6969%2Fannounce", built)

    def test_the_sites_trackers_are_the_ones_written(self):
        built, _seed = self.build(line("acme/model"), trackers=("udp://a.test:1", "http://b.test:2"))
        self.assertEqual(built.count("tr="), 2)
        self.assertIn("tr=udp%3A%2F%2Fa.test%3A1", built)

    def test_the_infohash_is_written_unencoded(self):
        """Percent-encoding the xt breaks the standard magnet form, so the xt values are written literally."""
        built, _seed = self.build(line("acme/model"))
        self.assertTrue(built.startswith(f"magnet:?xt=urn:btih:{HASH}&"), built[:80])

    def test_a_v2_hash_is_carried_only_in_its_known_shape(self):
        good, _seed = self.build(line("acme/model", extra=f"&xt=urn:btmh:{V2}"))
        self.assertIn(f"xt=urn:btmh:{V2}", good)
        bad, _seed = self.build(line("acme/model", extra="&xt=urn:btmh:12ab"))
        self.assertNotIn("btmh", bad)


class Infohash(unittest.TestCase):
    def test_hex_is_lowercased(self):
        self.assertEqual(shards.infohash_of(f"magnet:?xt=urn:btih:{HASH.upper()}"), HASH)

    def test_base32_decodes_to_the_same_hash(self):
        import base64

        b32 = base64.b32encode(bytes.fromhex(HASH)).decode()
        self.assertEqual(shards.infohash_of(f"magnet:?xt=urn:btih:{b32}"), HASH)

    def test_a_hash_that_is_not_hex_is_refused(self):
        """40 characters that are not hex would make a libtorrent call with a hash naming nothing."""
        self.assertIsNone(shards.infohash_of("magnet:?xt=urn:btih:" + "z" * 40))

    def test_a_v2_only_magnet_has_no_v1_infohash(self):
        self.assertIsNone(shards.infohash_of(f"magnet:?xt=urn:btmh:{V2}"))

    def test_an_unparseable_line_is_refused_rather_than_raised(self):
        self.assertIsNone(shards.infohash_of("magnet:?xt=urn:btih:[bad"))
        self.assertIsNone(shards.infohash_of(""))


class Builds(unittest.TestCase):
    """Which build wins, and what an unreadable file is allowed to mean."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = pathlib.Path(self.tmp.name)
        self.patch = mock.patch.object(shards, "SHARDS", self.dir)
        self.patch.start()
        shards._parsed.cache_clear()

    def tearDown(self):
        shards._parsed.cache_clear()
        self.patch.stop()
        self.tmp.cleanup()

    def write(self, name, *lines):
        (self.dir / name).write_text("\n".join(lines) + "\n", encoding="utf-8")

    def test_the_newest_build_is_the_index_this_copy_has(self):
        self.write("2026-12-01.txt", line("a/one"))
        self.write("2026-12-05.txt", line("b/two"))
        self.assertEqual(shards.build(), "2026-12-05")

    def test_a_removals_only_build_still_counts_as_a_build(self):
        self.write("2026-12-01.txt", line("a/one"))
        self.write("removed-2026-12-02.txt", HASH)
        self.assertEqual(shards.dates(), ["2026-12-01", "2026-12-02"])

    def test_a_later_build_wins(self):
        self.write("2026-12-01.txt", line("a/one", HASH))
        self.write("2026-12-02.txt", line("a/one", HASH2))
        self.assertEqual(shards.resolve("a/one").infohash, HASH2)

    def test_a_removal_retires_the_model(self):
        self.write("2026-12-01.txt", line("a/one"))
        self.write("removed-2026-12-02.txt", HASH)
        self.assertIsNone(shards.resolve("a/one"))
        self.assertEqual(shards.count(), 0)

    def test_a_model_removed_then_readded_is_listed_again(self):
        """Removals apply in date order, so a re-add after a removal must survive."""
        self.write("2026-12-01.txt", line("a/one", HASH))
        self.write("removed-2026-12-02.txt", HASH)
        self.write("2026-12-03.txt", line("a/one", HASH2))
        self.assertEqual(shards.resolve("a/one").infohash, HASH2)

    def test_an_unreadable_removals_file_answers_nothing(self):
        """Resurrecting a removed model is worse than falling back to Hugging Face, so this fails closed."""
        self.write("2026-12-01.txt", line("a/one"))
        (self.dir / "removed-2026-12-02.txt").mkdir()  # a read raises OSError, as an unreadable file does
        self.assertTrue(shards.broken())
        self.assertEqual(shards.count(), 0)
        self.assertEqual(shards.magnets(), [])

    def test_a_missing_removals_file_is_not_an_error(self):
        self.write("2026-12-01.txt", line("a/one"))
        self.assertFalse(shards.broken())
        self.assertEqual(shards.count(), 1)

    def test_one_stray_character_makes_a_removals_file_untrusted(self):
        """Searching each line for a hex run would shift the window and quietly miss the removal."""
        self.write("2026-12-01.txt", line("a/one"))
        self.write("removed-2026-12-02.txt", "9" + HASH)
        self.assertTrue(shards.broken())
        self.assertEqual(shards.count(), 0)

    def test_a_line_without_a_web_seed_is_skipped(self):
        self.write("2026-12-01.txt", f"magnet:?xt=urn:btih:{HASH}", line("a/two"))
        self.assertIsNone(shards.resolve("a/one"))
        self.assertIsNotNone(shards.resolve("a/two"))

    def test_a_blank_shard_is_an_empty_build_not_a_crash(self):
        self.write("2026-12-01.txt", "")
        self.assertEqual(shards.count(), 0)
        self.assertFalse(shards.broken())

    def test_no_cache_at_all_lists_nothing(self):
        self.assertEqual(shards.dates(), [])
        self.assertIsNone(shards.build())
        self.assertEqual(shards.count(), 0)


if __name__ == "__main__":
    unittest.main()
