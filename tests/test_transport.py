"""Test transport boundaries without contacting any providers."""
from contextlib import contextmanager
import unittest
from unittest.mock import patch

import httpx

from localresearch_papers import transport as net


@contextmanager
def reply(code=200, body=b"{}", headers=None):
    response = httpx.Response(code, headers=headers, stream=httpx.ByteStream(body))
    try:
        yield response
    finally:
        response.close()


def request(url):
    return net.fetch(url, headers={"Accept": "application/json"}, timeout=15)


class TransportTest(unittest.TestCase):
    def setUp(self):
        self.start = patch.dict(net._NEXT, {s: 0.0 for s in net._NEXT})
        self.start.start()
        self.addCleanup(self.start.stop)

    def test_only_https_to_metadata_services(self):
        with patch.object(httpx, "stream") as stream:
            for url in [
                net.CROSSREF.replace("https://", "http://"), net.CROSSREF + "/../other",
                net.CROSSREF.replace(".org", ".org.example"), net.EPMC + "/%2e%2e/other",
                "https://example.org/paper.pdf", "https://example.org@api.crossref.org/works",
                "https://api.crossref.org/prefix/works", "https://www.ebi.ac.uk/other",
            ]:
                with self.subTest(url=url), self.assertRaises(net.APIError):
                    request(url)
            stream.assert_not_called()

    def test_redirect_is_reported_without_contacting_target(self):
        with patch.object(httpx, "stream", return_value=reply(302, headers={
            "Location": "https://example.org/must-not-follow",
        })) as stream:
            with self.assertRaises(net.APIError) as raised:
                request(net.OPENALEX)
            self.assertEqual(raised.exception.status, 302)
            stream.assert_called_once()
            args = stream.call_args.kwargs
            self.assertIs(args["follow_redirects"], False)
            self.assertIs(args["verify"], True)
            self.assertEqual(args["headers"]["Accept-Encoding"], "identity")

    def test_too_large_or_compressed_and_retry_after(self):
        cases = [
            (reply(body=b"12345"), "too_large"),
            (reply(headers={"Content-Encoding": "gzip"}), "unexpected_encoding"),
            (reply(429, headers={"Retry-After": "75"}), "rate_limit"),
        ]
        with patch.object(net, "_MAX_BYTES", 4):
            for endpoint, (response, error) in zip([net.OPENALEX, net.EUTILS, net.EPMC], cases):
                with self.subTest(error=error), patch.object(httpx, "stream", return_value=response):
                    with self.assertRaises(net.APIError) as raised:
                        request(endpoint)
                    self.assertEqual(raised.exception.code, error)
                    if error == "rate_limit":
                        self.assertEqual(raised.exception.as_dict()["retry_after_seconds"], 75)

    def test_timing_limits(self):
        with patch("time.monotonic", return_value=100.0), patch("time.sleep") as sleep:
            with patch.object(httpx, "stream", side_effect=[reply(), reply(), reply()]):
                self.assertEqual(request(net.ARXIV).json(), {})
                request(net.CROSSREF)
                sleep.assert_not_called()
                request(net.ARXIV)
                sleep.assert_called_once_with(3.0)
        with self.assertRaisesRegex(net.APIError, "deadline"):
            with reply() as r:
                net._read(r, -1)

    def test_display_links_are_filtered(self):
        self.assertEqual(net.clean_link("https://example.org/a?keep=1&utm_source=x#x"),
                         "https://example.org/a?keep=1")
        for candidate in ["javascript:alert(1)", "https://example.org/?token=x",
                          "http://127.0.0.1/file", "https://x.local/", "https://user@example.org/",
                          "http://[::1]/", "https://example.org:1443/"]:
            with self.subTest(candidate=candidate), self.assertRaises(net.APIError):
                net.clean_link(candidate)


if __name__ == "__main__":
    unittest.main()
