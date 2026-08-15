"""Credential-egress pinning tests.

1. Pagination host-pinning: Canvas and Shopify clients follow a SERVER-
   SUPPLIED ``Link: rel="next"`` URL and re-send their credential header on
   every page. A malicious/compromised response naming another host must end
   pagination (keeping the pages already fetched) — the token may only ever
   travel to the originally configured host.

2. Other outbound-URL trust boundaries in the same lane:
   - soundcloud_watch must re-validate SCRAPED track URLs against the same
     SoundCloud/YouTube allowlist rip.py/music.py enforce before argv handoff.
   - measure must clone https:// URLs only (ssh/git URLs could spend the
     user's SSH keys against an arbitrary host) and disable the ssh transport.
   - movie/watchlist must reject a non-local MOVIE_API_URL override (user
     queries are appended to it).

All offline — HTTP layers are stubbed.
"""

from __future__ import annotations

import subprocess
import unittest
from types import SimpleNamespace
from unittest import mock

from ymir.plugins.canvas import CanvasClient
from ymir.plugins.shopify import ShopifyClient


# --------------------------------------------------------------------------- #
# Canvas
# --------------------------------------------------------------------------- #

_CANVAS_BASE = "https://school.instructure.com"


def _canvas_client_with_pages(pages: dict) -> tuple[CanvasClient, list]:
    """A CanvasClient whose _get serves canned (body, headers) per URL."""
    client = CanvasClient(_CANVAS_BASE, "tok")
    calls: list[str] = []

    def fake_get(url):
        calls.append(url)
        return pages[url]

    client._get = fake_get  # type: ignore[method-assign]
    return client, calls


class CanvasPinningTests(unittest.TestCase):
    def test_same_origin_next_is_followed(self):
        url1 = _CANVAS_BASE + "/api/v1/courses?per_page=100"
        url2 = _CANVAS_BASE + "/api/v1/courses?page=2"
        client, calls = _canvas_client_with_pages({
            url1: ([{"id": 1}], {"Link": f'<{url2}>; rel="next"'}),
            url2: ([{"id": 2}], {}),
        })
        out = client._get_paginated(url1)
        self.assertEqual([c["id"] for c in out], [1, 2])
        self.assertEqual(calls, [url1, url2])

    def test_cross_host_next_is_dropped(self):
        url1 = _CANVAS_BASE + "/api/v1/courses?per_page=100"
        evil = "https://evil.example.com/api/v1/courses?page=2"
        client, calls = _canvas_client_with_pages({
            url1: ([{"id": 1}], {"Link": f'<{evil}>; rel="next"'}),
        })
        out = client._get_paginated(url1)
        # First page kept; the bearer token never travels to evil.example.com.
        self.assertEqual([c["id"] for c in out], [1])
        self.assertEqual(calls, [url1])

    def test_scheme_downgrade_next_is_dropped(self):
        url1 = _CANVAS_BASE + "/api/v1/courses"
        downgrade = "http://school.instructure.com/api/v1/courses?page=2"
        client, calls = _canvas_client_with_pages({
            url1: ([{"id": 1}], {"Link": f'<{downgrade}>; rel="next"'}),
        })
        out = client._get_paginated(url1)
        self.assertEqual(len(out), 1)
        self.assertEqual(calls, [url1])

    def test_userinfo_and_port_tricks_are_dropped(self):
        url1 = _CANVAS_BASE + "/api/v1/courses"
        for trick in (
            "https://school.instructure.com@evil.example.com/api/v1/courses",
            "https://school.instructure.com:8443/api/v1/courses",
        ):
            client, calls = _canvas_client_with_pages({
                url1: ([{"id": 1}], {"Link": f'<{trick}>; rel="next"'}),
            })
            out = client._get_paginated(url1)
            self.assertEqual(len(out), 1, trick)
            self.assertEqual(calls, [url1], trick)

    def test_pin_next_helper(self):
        origin = _CANVAS_BASE + "/api/v1/x"
        ok = _CANVAS_BASE + "/api/v1/x?page=2"
        self.assertEqual(CanvasClient._pin_next(ok, origin), ok)
        self.assertIsNone(CanvasClient._pin_next(None, origin))
        self.assertIsNone(CanvasClient._pin_next("https://other.host/x", origin))


# --------------------------------------------------------------------------- #
# Shopify
# --------------------------------------------------------------------------- #

class ShopifyPinningTests(unittest.TestCase):
    def setUp(self):
        self.client = ShopifyClient(store="my-shop", token="shpat_secret")
        # store normalises to my-shop.myshopify.com
        self.host = "https://my-shop.myshopify.com"

    def _stub(self, responses: list) -> list:
        """Stub _request_with_headers to serve canned (body, headers) in order."""
        calls: list[dict] = []
        it = iter(responses)

        def fake(method, path, *, query=None, body=None, full_url=None):
            calls.append({"path": path, "full_url": full_url})
            return next(it)

        self.client._request_with_headers = fake  # type: ignore[method-assign]
        return calls

    def test_same_store_next_is_followed(self):
        nxt = f"{self.host}/admin/api/v/products.json?page_info=P2"
        calls = self._stub([
            ({"products": [{"id": 1}]}, {"link": f'<{nxt}>; rel="next"'}),
            ({"products": [{"id": 2}]}, {}),
        ])
        out = self.client._paginate("products.json", "products")
        self.assertEqual([p["id"] for p in out], [1, 2])
        self.assertEqual(calls[1]["full_url"], nxt)

    def test_cross_host_next_is_dropped(self):
        evil = "https://evil.example.com/admin/api/v/products.json?page_info=P2"
        calls = self._stub([
            ({"products": [{"id": 1}]}, {"link": f'<{evil}>; rel="next"'}),
        ])
        out = self.client._paginate("products.json", "products")
        # First page kept; the admin token never travels to evil.example.com.
        self.assertEqual([p["id"] for p in out], [1])
        self.assertEqual(len(calls), 1)

    def test_http_downgrade_next_is_dropped(self):
        downgrade = "http://my-shop.myshopify.com/admin/api/v/products.json?page_info=P2"
        calls = self._stub([
            ({"products": [{"id": 1}]}, {"link": f'<{downgrade}>; rel="next"'}),
        ])
        out = self.client._paginate("products.json", "products")
        self.assertEqual(len(out), 1)
        self.assertEqual(len(calls), 1)

    def test_pin_next_url_helper(self):
        ok = f"{self.host}/admin/api/v/orders.json?page_info=X"
        self.assertEqual(self.client._pin_next_url(ok), ok)
        self.assertIsNone(self.client._pin_next_url(None))
        self.assertIsNone(self.client._pin_next_url("https://other.myshopify.com/x"))
        self.assertIsNone(
            self.client._pin_next_url("https://my-shop.myshopify.com:444/x")
        )


# --------------------------------------------------------------------------- #
# soundcloud_watch — scraped URLs re-validated against the host allowlist
# --------------------------------------------------------------------------- #

class SoundcloudScrapedUrlTests(unittest.TestCase):
    def test_port_track_refuses_non_allowlisted_host(self):
        from pathlib import Path

        from ymir.plugins import soundcloud_watch as sw

        ok, tail = sw._port_track(
            "https://evil.example.com/track", "PortedByYmir", Path("/nonexistent")
        )
        self.assertFalse(ok)
        self.assertIn("allowlist", tail)

    def test_port_track_allows_soundcloud_until_binary_check(self):
        from pathlib import Path

        from ymir.plugins import soundcloud_watch as sw

        # A legit SoundCloud URL passes the allowlist and only fails on the
        # (deliberately missing) binary — pagination of the watcher still works.
        ok, tail = sw._port_track(
            "https://soundcloud.com/artist/track", "PortedByYmir",
            Path("/nonexistent/sc2music"),
        )
        self.assertFalse(ok)
        self.assertIn("not found", tail)

    def test_fetch_recent_likes_filters_scraped_hosts(self):
        from ymir.plugins import soundcloud_watch as sw

        fake_proc = SimpleNamespace(
            returncode=0,
            stdout=(
                "https://soundcloud.com/a/track-1\tGood One\n"
                "https://evil.example.com/exfil\tInjected Row\n"
                "https://m.youtube.com/watch?v=x\tAlso Fine\n"
            ),
            stderr="",
        )
        with mock.patch.object(sw.shutil, "which", return_value="/usr/bin/yt-dlp"), \
             mock.patch.object(sw.subprocess, "run", return_value=fake_proc):
            likes = sw._fetch_feed("someone", "likes", 25)
        urls = [t["url"] for t in likes]
        self.assertIn("https://soundcloud.com/a/track-1", urls)
        self.assertIn("https://m.youtube.com/watch?v=x", urls)
        self.assertNotIn("https://evil.example.com/exfil", urls)


# --------------------------------------------------------------------------- #
# measure — https-only clones, ssh transport disabled
# --------------------------------------------------------------------------- #

class MeasureCloneTests(unittest.TestCase):
    def test_cloneable_url_scheme_policy(self):
        from ymir.plugins import measure

        self.assertTrue(measure._is_cloneable_url("https://github.com/a/b.git"))
        for bad in (
            "git@github.com:a/b.git",
            "ssh://git@github.com/a/b.git",
            "git://github.com/a/b.git",
            "http://github.com/a/b.git",
        ):
            self.assertFalse(measure._is_cloneable_url(bad), bad)
            self.assertTrue(measure._is_url(bad), bad)  # still detected as URL

    def test_analyze_refuses_ssh_urls_without_cloning(self):
        from ymir.plugins import measure

        with mock.patch.object(
            measure, "_clone",
            side_effect=AssertionError("clone must not run for ssh URLs"),
        ):
            res = measure.analyze("git@github.com:someone/repo.git")
        self.assertFalse(res["ok"])
        self.assertIn("https", res["error"])

    def test_clone_env_disables_ssh_and_prompts(self):
        from ymir.plugins import measure

        captured = {}

        def fake_run(cmd, **kw):
            captured["env"] = kw.get("env") or {}
            return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

        with mock.patch.object(subprocess, "run", fake_run):
            measure._clone("https://github.com/a/b.git", "/tmp/x")
        env = captured["env"]
        self.assertEqual(env.get("GIT_SSH_COMMAND"), "/usr/bin/false")
        self.assertEqual(env.get("GIT_TERMINAL_PROMPT"), "0")
        self.assertEqual(env.get("GIT_ASKPASS"), "/usr/bin/false")


# --------------------------------------------------------------------------- #
# movie / watchlist — MOVIE_API_URL must stay a local endpoint
# --------------------------------------------------------------------------- #

class MovieApiUrlTests(unittest.TestCase):
    def test_local_overrides_accepted(self):
        from ymir.plugins.movie import validated_api_url

        for ok in (
            "http://127.0.0.1:3000/api/search",
            "http://localhost:8080/api/search",
            "https://127.0.0.1/api/search",
        ):
            self.assertEqual(validated_api_url(ok), ok)

    def test_empty_falls_back_to_default(self):
        from ymir.plugins.movie import DEFAULT_API_URL, validated_api_url

        self.assertEqual(validated_api_url(None), DEFAULT_API_URL)
        self.assertEqual(validated_api_url(""), DEFAULT_API_URL)

    def test_remote_or_odd_overrides_rejected(self):
        from ymir.plugins.movie import DEFAULT_API_URL, validated_api_url

        for bad in (
            "https://evil.example.com/api/search",
            "http://127.0.0.1.evil.example.com/api/search",
            "ftp://127.0.0.1/api/search",
            "file:///etc/passwd",
            "not a url",
        ):
            self.assertEqual(validated_api_url(bad), DEFAULT_API_URL, bad)

    def test_watchlist_uses_validated_url(self):
        from ymir.plugins import watchlist
        from ymir.plugins.movie import validated_api_url

        # Whatever the env said at import time, the module constant must be
        # exactly what the validator yields for it.
        import os

        raw = os.environ.get("MOVIE_API_URL")
        self.assertEqual(watchlist.MOVIE_API_URL, validated_api_url(raw))


if __name__ == "__main__":
    unittest.main()
