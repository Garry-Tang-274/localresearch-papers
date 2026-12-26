"""Check the CLI, output shape and exit codes with synthetic records."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import unittest
from unittest.mock import patch

import httpx

from localresearch_papers.__main__ import main
from localresearch_papers.transport import APIError

ARTICLE = {"source": "MED", "id": "1234", "title": "Example", "doi": "10.1010/aa",
           "firstPublicationDate": "2024-08-01", "citedByCount": 0}


def run(args, fixture):
    out, err = StringIO(), StringIO()
    with patch("localresearch_papers.__main__.fetch", side_effect=fixture) as mocked:
        with redirect_stdout(out), redirect_stderr(err):
            try:
                status = main(args)
            except SystemExit as e:
                status = e.code
        return status, out.getvalue(), err.getvalue(), mocked.call_count


class CLITest(unittest.TestCase):
    def test_usage_errors_do_not_make_requests(self):
        for args in [[], ["--limit", "40", "theory"], ["--source", "missing", "test"],
                     ["--pmid", "123", "--doi", "10.1234/ab"],
                     ["--relation", "citations", "words"], ["https://example.org/private"]]:
            status, body, err, calls = run(args, AssertionError("Unexpected network"))
            with self.subTest(args=args):
                self.assertEqual(status, 2)
                self.assertTrue(err)
                self.assertEqual((body, calls), ("", 0))

    def test_separate_no_hits_from_total_failure(self):
        args = ["--doi", "10.1010/none", "--source", "crossref"]
        code, text, _, calls = run(args, APIError("http_error", "HTTP 404", status=404))
        self.assertEqual((code, calls), (0, 1))
        self.assertIn("No matching records", text)
        code, text, _, calls = run(args, APIError("network", "Connection failed"))
        self.assertEqual((code, calls), (1, 1))
        self.assertIn("Search failed", text)
        self.assertNotIn("No matching records", text)

    def test_partial_failure_leaves_usable_json(self):
        def fetch(url, **kwargs):
            if "europepmc" in url:
                return httpx.Response(200, json={"resultList": {"result": [ARTICLE]}})
            raise APIError("rate_limit", "HTTP 429", status=429, retry_after=60)
        code, output, err, calls = run(["PMID:1234", "--json"], fetch)
        self.assertEqual((code, err, calls), (3, "", 2))
        result = json.loads(output)
        self.assertTrue(result["partial"])
        self.assertEqual(result["attempts"][0]["retry_after_seconds"], 60)
        self.assertEqual(result["results"][0]["citation_counts"], {"europepmc": 0})
        self.assertFalse(result["full_text_fetched"])

    def test_control_characters_in_api_titles_cannot_operate_terminal(self):
        row = {**ARTICLE, "title": "A\x1b[31m term"}
        result = httpx.Response(200, json={"resultList": {"result": [row]}})
        code, output, _, calls = run(["--source", "europepmc", "term"], [result])
        self.assertEqual((code, calls), (0, 1))
        self.assertNotIn("\x1b", output)
        self.assertIn("cited by 0", output)
        self.assertIn("Full text not fetched", output)

    def test_pagination_keeps_relation_direction_and_source_order(self):
        def fetch(url, **kwargs):
            self.assertIn("/MED/1234/citations?", url)
            self.assertIn("page=2", url)
            self.assertIn("pageSize=1", url)
            return httpx.Response(200, json={"hitCount": 3, "citationList": {
                "citation": [{**ARTICLE, "id": "3001"}]}})
        code, out, _, calls = run(["--pmid", "1234", "--relation", "citations",
                                   "--limit", "1", "--page", "2"], fetch)
        self.assertEqual((code, calls), (0, 1))
        self.assertIn("Works citing", out)
        self.assertIn("PMID 3001", out)
        self.assertIn("--page 3", out)
        self.assertIn("3 indexed", out)

    def test_missing_doi_anchor_is_not_an_empty_bibliography(self):
        response = httpx.Response(200, json={"resultList": {"result": []}})
        code, out, _, calls = run(["--doi", "10.1010/missing", "--relation", "references",
                                   "--json"], [response])
        self.assertEqual((code, calls), (1, 1))
        report = json.loads(out)
        self.assertEqual(report["attempts"][0]["error"], "not_indexed")
        self.assertNotIn("total", report)


if __name__ == "__main__":
    unittest.main()
