import json
from concurrent.futures import ThreadPoolExecutor
from http.client import IncompleteRead
from pathlib import Path
import ssl
import tempfile
import time
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError

from scripts.collect import (
    REQUEST_ATTEMPTS,
    RequestPacer,
    collapse_channels,
    collect,
    collect_snap,
    discover_store_snaps,
    fetch_store_snap,
    merge_inventory,
    parse_upstream_payload,
    request_json,
    retry_after_seconds,
    tracking_for_entry,
    validate_collection,
)


class CollapseChannelsTest(unittest.TestCase):
    def test_collapses_architectures_and_preserves_variants(self):
        channel_map = [
            {"channel": {"track": "latest", "risk": "stable", "architecture": "amd64"}, "version": "1.2.0"},
            {"channel": {"track": "latest", "risk": "stable", "architecture": "arm64"}, "version": "1.2.0"},
            {"channel": {"track": "latest", "risk": "stable", "architecture": "armhf"}, "version": "1.1.9"},
            {"channel": {"track": "2", "risk": "stable", "architecture": "amd64"}, "version": "2.0.0"},
            {"channel": {"track": "latest", "risk": "edge", "architecture": "amd64"}, "version": "1.3.0"},
        ]

        channels = collapse_channels(channel_map)

        self.assertEqual(channels["stable"]["version"], "1.2.0")
        self.assertEqual(channels["stable"]["versions"], ["1.2.0", "1.1.9"])
        self.assertEqual(channels["edge"]["version"], "1.3.0")
        self.assertIsNone(channels["candidate"]["version"])


class MergeInventoryTest(unittest.TestCase):
    def test_keeps_configured_unpublished_snaps_and_discovers_store_snaps(self):
        configured = [{"name": "tessl"}, {"name": "azimuth"}]
        discovered = ["azimuth", "mindustry"]

        self.assertEqual(
            [entry["name"] for entry in merge_inventory(configured, discovered)],
            ["azimuth", "mindustry", "tessl"],
        )


class UpstreamPayloadTest(unittest.TestCase):
    def test_parses_github_and_codeberg_release_tags(self):
        self.assertEqual(
            parse_upstream_payload("github", {"tag_name": "v2.4.1"}), "v2.4.1"
        )
        self.assertEqual(
            parse_upstream_payload("codeberg", {"tag_name": "v11.0.0"}), "v11.0.0"
        )

    def test_parses_npm_latest_version(self):
        self.assertEqual(parse_upstream_payload("npm", {"version": "0.92.0"}), "0.92.0")


    def test_rejects_non_version_tags(self):
        with self.assertRaises(ValueError):
            parse_upstream_payload("github", {"tag_name": "public"})


class TrackingMetadataTest(unittest.TestCase):
    def test_defaults_to_automatic_tracking(self):
        self.assertEqual(tracking_for_entry({"name": "example"}), {"mode": "automatic"})

    def test_preserves_explicit_tracking_metadata(self):
        tracking = {
            "mode": "static",
            "url": "https://example.com/story",
            "note": "Intentionally unchanged",
        }
        self.assertEqual(tracking_for_entry({"name": "example", "tracking": tracking}), tracking)

    def test_rejects_non_string_tracking_metadata(self):
        for key, value in (("url", None), ("note", 42)):
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, key):
                tracking_for_entry({
                    "name": "example",
                    "tracking": {"mode": "manual", key: value},
                })
        with self.assertRaisesRegex(ValueError, "must be a string"):
            tracking_for_entry({
                "name": "example",
                "tracking": {"mode": "manual", 1: "unexpected key"},
            })

    def test_known_sources_and_null_are_explicitly_classified(self):
        config = json.loads(Path("config/snaps.json").read_text())
        entries = {entry["name"]: entry for entry in config["snaps"]}
        expected_manual = {
            "zx-pokemaster": "https://github.com/popey/zx-pokemaster-snap",
            "pwbm": "https://github.com/popey/pwbm",
            "add-flatpak": "https://github.com/popey/add-flatpak",
            "sfxr": "https://github.com/popey/sfxr-snap",
            "lapin": "https://github.com/popey/lapin-snap",
            "openboardview": "https://github.com/popey/openboardview-snap",
        }
        for name, url in expected_manual.items():
            self.assertEqual(entries[name]["tracking"]["mode"], "manual")
            self.assertEqual(entries[name]["tracking"]["url"], url)
        self.assertEqual(entries["null"]["tracking"]["mode"], "static")
        self.assertEqual(entries["null"]["tracking"]["url"], "https://popey.com/blog/2021/01/null/")


class CollectionFallbackTest(unittest.TestCase):
    @patch("scripts.collect.fetch_upstream", return_value={"version": "2.0", "url": "https://example.com", "error": None})
    @patch("scripts.collect.fetch_store_snap", side_effect=HTTPError("url", 429, "Too Many Requests", {}, None))
    def test_store_failure_does_not_erase_upstream_mapping(self, _store, _upstream):
        snap = collect_snap({
            "name": "example",
            "upstream": {"provider": "github", "repo": "owner/example"},
        })

        self.assertIn("429", snap["storeError"])
        self.assertEqual(snap["upstream"]["version"], "2.0")

    @patch("scripts.collect.discover_store_snaps", return_value=[])
    @patch("scripts.collect.collect_snap", side_effect=RuntimeError("store unavailable"))
    def test_preserves_manual_tracking_when_collection_fails(self, _collect_snap, _discover):
        with tempfile.TemporaryDirectory() as directory:
            config_path = Path(directory) / "snaps.json"
            config_path.write_text(json.dumps({
                "publisher": "example",
                "snaps": [{
                    "name": "manual-snap",
                    "tracking": {
                        "mode": "manual",
                        "url": "https://example.com/source",
                        "note": "Reviewed manually",
                    },
                }],
            }))

            snap = collect(config_path)["snaps"][0]

        self.assertEqual(snap["tracking"], {
            "mode": "manual",
            "url": "https://example.com/source",
            "note": "Reviewed manually",
        })
        self.assertEqual(snap["upstream"]["url"], "https://example.com/source")
        self.assertIsNone(snap["upstream"]["error"])


class StorePacingTest(unittest.TestCase):
    def setUp(self):
        self.now = 100.0
        self.enterContext(patch("scripts.collect.time.monotonic", side_effect=lambda: self.now))
        self.sleep = self.enterContext(patch("scripts.collect.time.sleep", side_effect=self.advance))
        self.enterContext(patch("scripts.collect.random.uniform", return_value=0))
        self.pacer = RequestPacer(1.0)
        self.enterContext(patch("scripts.collect.STORE_PACER", self.pacer))
        self.urlopen = self.enterContext(patch("scripts.collect.urlopen"))
        self.response = self.urlopen.return_value
        self.response.__enter__.return_value.read.return_value = b'{}'

    def advance(self, seconds):
        self.now += seconds

    def test_discovery_and_snap_requests_share_spacing_but_upstreams_do_not(self):
        discover_store_snaps("example")
        request_json("https://api.github.com/repos/example/example/releases/latest")
        self.sleep.assert_not_called()
        fetch_store_snap("one")
        fetch_store_snap("two")
        self.assertEqual(self.now, 102)
        self.assertEqual([call.args[0] for call in self.sleep.call_args_list], [1, 1])

    def test_cooldown_is_rechecked_and_cannot_be_shortened(self):
        self.pacer.wait()

        def extend_while_sleeping(seconds):
            self.advance(seconds)
            if self.now == 101:
                self.pacer.defer(30)
                self.pacer.defer(1)

        self.sleep.side_effect = extend_while_sleeping
        self.pacer.wait()
        self.assertEqual(self.now, 131)
        self.pacer.wait()
        self.assertEqual(self.now, 132)

    def test_discovery_429_uses_longer_bounded_backoff(self):
        error = HTTPError("url", 429, "Too Many Requests", {}, None)
        self.urlopen.side_effect = error
        with self.assertRaises(HTTPError):
            discover_store_snaps("example")
        self.assertEqual(self.urlopen.call_count, REQUEST_ATTEMPTS)
        self.assertEqual([call.args[0] for call in self.sleep.call_args_list], [30, 60, 120, 120])

        # Even an exhausted request leaves a cooldown for other workers.
        self.urlopen.side_effect = None
        fetch_store_snap("next")
        self.assertEqual(self.sleep.call_args.args[0], 120)

    def test_store_retries_honor_long_retry_after(self):
        error = HTTPError("url", 429, "Too Many Requests", {"Retry-After": "180"}, None)
        self.urlopen.side_effect = [error, self.response]
        discover_store_snaps("example")
        self.sleep.assert_called_once_with(180)

    def test_transport_retries_also_use_store_pacing(self):
        self.urlopen.side_effect = [TimeoutError("timeout"), self.response, self.response]
        discover_store_snaps("example")
        fetch_store_snap("one")
        self.assertEqual(self.now, 102)


class ConcurrentPacingTest(unittest.TestCase):
    def test_workers_share_one_request_budget(self):
        pacer = RequestPacer(0.01)
        start = time.monotonic()
        with ThreadPoolExecutor(max_workers=3) as pool:
            list(pool.map(lambda _: pacer.wait(), range(9)))
        self.assertGreaterEqual(time.monotonic() - start, 0.08)


class RetryAfterTest(unittest.TestCase):
    @patch("scripts.collect.time.time", return_value=1445412480)
    def test_seconds_and_http_dates(self, _time):
        self.assertEqual(retry_after_seconds("180"), 180)
        self.assertEqual(retry_after_seconds("Wed, 21 Oct 2015 07:31:00 GMT"), 180)
        self.assertEqual(retry_after_seconds("Wed, 21 Oct 2015 07:27:00 GMT"), 0)

    def test_invalid_values_use_fallback(self):
        for value in (None, "", "invalid", "-1", "nan", "inf"):
            with self.subTest(value=value):
                self.assertEqual(retry_after_seconds(value), 0)


class RequestRetryTest(unittest.TestCase):
    @patch("scripts.collect.time.sleep")
    @patch("scripts.collect.urlopen")
    def test_retries_interrupted_response_reads(self, urlopen, _sleep):
        for error in (TimeoutError("read timed out"), ssl.SSLEOFError("unexpected EOF"),
                      IncompleteRead(b'{"ok":', 5)):
            with self.subTest(error=error):
                urlopen.reset_mock()
                response = urlopen.return_value.__enter__.return_value
                response.read.side_effect = [error, b'{"ok": true}']

                self.assertEqual(request_json("https://example.com"), {"ok": True})
                self.assertEqual(urlopen.call_count, 2)

    @patch("scripts.collect.time.sleep")
    @patch("scripts.collect.random.uniform", return_value=0)
    @patch("scripts.collect.urlopen")
    def test_retries_transport_failures(self, urlopen, _random, sleep):
        errors = [
            URLError(ssl.SSLEOFError("EOF occurred in violation of protocol")),
            URLError("Temporary failure in name resolution"),
            TimeoutError("read timed out"),
            ConnectionResetError("connection reset"),
            IncompleteRead(b'{"ok":', 5),
        ]
        for error in errors:
            with self.subTest(error=error):
                sleep.reset_mock()
                urlopen.reset_mock()
                response = Mock()
                response.__enter__ = Mock(return_value=response)
                response.__exit__ = Mock(return_value=False)
                response.read.return_value = b'{"ok": true}'
                urlopen.side_effect = [error, error, response]

                self.assertEqual(request_json("https://example.com"), {"ok": True})
                self.assertEqual(urlopen.call_count, 3)
                self.assertEqual([call.args[0] for call in sleep.call_args_list], [1, 2])

    @patch("scripts.collect.time.sleep")
    @patch("scripts.collect.urlopen")
    def test_transport_retries_are_bounded(self, urlopen, sleep):
        error = URLError(ssl.SSLEOFError("unexpected EOF"))
        urlopen.side_effect = error

        with self.assertRaises(URLError) as raised:
            request_json("https://example.com")

        self.assertIs(raised.exception, error)
        self.assertEqual(urlopen.call_count, REQUEST_ATTEMPTS)
        self.assertEqual(sleep.call_count, REQUEST_ATTEMPTS - 1)

    @patch("scripts.collect.time.sleep")
    @patch("scripts.collect.urlopen")
    def test_does_not_retry_permanent_http_errors(self, urlopen, sleep):
        for code in (401, 403, 404):
            with self.subTest(code=code):
                urlopen.reset_mock()
                error = HTTPError("url", code, "Permanent error", {}, None)
                urlopen.side_effect = error

                with self.assertRaises(HTTPError):
                    request_json("https://example.com")

                self.assertEqual(urlopen.call_count, 1)
                sleep.assert_not_called()

    @patch("scripts.collect.time.sleep")
    @patch("scripts.collect.random.uniform", return_value=0)
    @patch("scripts.collect.urlopen")
    def test_retries_429_using_retry_after(self, urlopen, _random, sleep):
        error = HTTPError("url", 429, "Too Many Requests", {"Retry-After": "3"}, None)
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.read.return_value = b'{"ok": true}'
        urlopen.side_effect = [error, response]

        self.assertEqual(request_json("https://example.com"), {"ok": True})
        sleep.assert_called_once_with(3.0)


class CollectionQualityGateTest(unittest.TestCase):
    def test_rejects_broad_store_failure(self):
        payload = {
            "snaps": [
                {"name": f"snap-{index}", "storeError": "HTTP 429" if index < 3 else None}
                for index in range(10)
            ]
        }
        with self.assertRaisesRegex(RuntimeError, "3/10.*snap-0: HTTP 429"):
            validate_collection(payload)

    def test_tolerates_small_number_of_isolated_failures(self):
        payload = {
            "snaps": [
                {"name": f"snap-{index}", "storeError": "timeout" if index == 0 else None}
                for index in range(10)
            ]
        }
        validate_collection(payload)

    @patch("scripts.collect.discover_store_snaps", return_value=[])
    @patch("scripts.collect.collect_snap", side_effect=RuntimeError("store unavailable"))
    def test_preserves_static_tracking_when_collection_fails(self, _collect_snap, _discover):
        with tempfile.TemporaryDirectory() as directory:
            config_path = Path(directory) / "snaps.json"
            config_path.write_text(json.dumps({
                "publisher": "example",
                "snaps": [{
                    "name": "static-snap",
                    "tracking": {
                        "mode": "static",
                        "url": "https://example.com/story",
                        "note": "Intentionally unchanged",
                    },
                }],
            }))

            snap = collect(config_path)["snaps"][0]

        self.assertEqual(snap["tracking"]["mode"], "static")
        self.assertEqual(snap["upstream"]["url"], "https://example.com/story")
        self.assertIsNone(snap["upstream"]["error"])


if __name__ == "__main__":
    unittest.main()
