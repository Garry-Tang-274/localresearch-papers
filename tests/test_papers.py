"""Offline fixtures for provider parsing and record matching."""
import unittest
from urllib.parse import parse_qs, urlsplit

import httpx

from localresearch_papers.transport import APIError
from localresearch_papers.papers import search


PUBMED = b"""<?xml version="1.0"?>
<!DOCTYPE PubmedArticleSet PUBLIC "PubMed" "https://dtd.nlm.nih.gov/fake.dtd">
<PubmedArticleSet><PubmedArticle>
<MedlineCitation><PMID>1234</PMID><Article>
<Journal><Title>Journal</Title><JournalIssue><PubDate><Year>2024</Year><Month>Aug</Month>
<Day>2</Day></PubDate></JournalIssue></Journal>
<ArticleTitle>Test <i>article</i></ArticleTitle>
<Abstract><AbstractText Label="Methods">Measured p &lt; 0.05.</AbstractText>
<AbstractText Label="Results">A <sup>2</sup> result.</AbstractText></Abstract>
<AuthorList><Author><ForeName>Alex</ForeName><LastName>Row</LastName></Author>
<Author><CollectiveName>Group</CollectiveName></Author></AuthorList>
<PublicationTypeList><PublicationType>Retracted Publication</PublicationType></PublicationTypeList>
</Article></MedlineCitation><PubmedData><ArticleIdList><ArticleId IdType="doi">10.1010/Aa</ArticleId>
<ArticleId IdType="pmc">PMC123</ArticleId></ArticleIdList><ReferenceList><Reference>
<ArticleIdList><ArticleId IdType="doi">10.1010/DO-NOT-MERGE</ArticleId></ArticleIdList>
</Reference></ReferenceList></PubmedData></PubmedArticle></PubmedArticleSet>"""

EPMC = {"resultList": {"result": [{
    "source": "MED", "id": "1234", "doi": "10.1010/aa", "title": "Test article",
    "citedByCount": 0, "firstPublicationDate": "2024-08-01", "pubYear": "2024",
    "fullTextUrlList": {"fullTextUrl": [
        {"url": "https://example.org/paid", "availabilityCode": "S"},
        {"url": "http://127.0.0.1/unsafe", "availabilityCode": "OA"},
        {"url": "https://example.org/free.pdf", "availabilityCode": "OA", "documentStyle": "pdf"},
    ]},
}]}}


class PapersTest(unittest.TestCase):
    def test_ids_dates_counts_and_original_abstract(self):
        def fetch(url, **kwargs):
            if "efetch" in url:
                return httpx.Response(200, content=PUBMED)
            if "esearch" in url:
                return httpx.Response(200, json={"esearchresult": {"idlist": ["1234"]}})
            if "crossref" in url:
                return httpx.Response(200, json={"message": {
                    "DOI": "10.1010/Aa", "title": ["Test article"], "is-referenced-by-count": 17,
                    "published": {"date-parts": [[2024, 8]]},
                    "link": [{"URL": "https://example.org/syndication.pdf"}],
                }})
            return httpx.Response(200, json=EPMC)

        result = search(fetch, doi="https://doi.org/10.1010/Aa", abstract_chars=18)
        self.assertTrue(result["ok"])
        self.assertFalse(result["partial"])
        self.assertFalse(result["full_text_fetched"])
        self.assertEqual(result["count"], 1)
        row = result["results"][0]
        self.assertEqual(row["pmid"], "1234")
        self.assertEqual(row["doi"], "10.1010/aa")
        self.assertEqual(row["title"], "Test article")
        self.assertEqual(row["authors"], ["Alex Row", "Group"])
        self.assertIn("Retracted Publication", row["notices"])
        self.assertEqual(row["abstract_source"], "pubmed")
        self.assertEqual(row["abstract"], "Methods: Measured ")
        self.assertTrue(row["abstract_truncated"])
        self.assertEqual(row["content_type"], "metadata+abstract")
        self.assertEqual(row["publication_dates"], {
            "pubmed": "2024-08-02", "europepmc": "2024-08-01", "crossref": "2024-08"})
        self.assertEqual(row["citation_counts"], {"europepmc": 0, "crossref": 17})
        self.assertEqual({x["url"] for x in row["full_text_links"]},
                         {"https://pmc.ncbi.nlm.nih.gov/articles/PMC123/", "https://example.org/free.pdf"})
        self.assertEqual(len(row["source_records"]), 3)
        self.assertEqual(row["full_text_links"][0]["access"], "repository_record")
        result = search(fetch, query="PMID:1234", abstract_chars=0)
        self.assertEqual(result["results"][0]["content_type"], "metadata")
        self.assertEqual(result["results"][0]["abstract"], "")
        self.assertTrue(result["results"][0]["abstract_truncated"])

    def test_author_affiliation_year_are_sent_and_explicit_sources_are_respected(self):
        sent = {}

        def fetch(url, headers, timeout):
            parts = urlsplit(url)
            params = parse_qs(parts.query)
            sent[parts.hostname] = (params, headers)
            if "ncbi" in parts.hostname:
                return httpx.Response(200, json={"esearchresult": {"idlist": []}})
            if "crossref" in parts.hostname:
                return httpx.Response(200, json={"message": {"items": [
                    {"DOI": "10.1010/aa", "title": ["Study"], "published": {"date-parts": [[2024]]},
                     "author": [{"given": "Alex", "family": "Row", "affiliation": [{"name": "MIT"}]}]},
                    {"DOI": "10.1010/bb", "title": ["Other"], "published": {"date-parts": [[2024]]},
                     "author": [{"given": "Someone", "family": "Else", "affiliation": [{"name": "MIT"}]}]},
                ]}})
            if "openalex" in parts.hostname:
                return httpx.Response(200, json={"results": []})
            return httpx.Response(200, json=EPMC)

        result = search(fetch, author="Row A", institution="MIT", year_from=2024, year_to=2024,
                        sources=["PubMed", "Europe PMC", "Crossref", "OpenAlex", "arXiv"])
        self.assertEqual(result["count"], 1)
        self.assertEqual(result["attempts"][-1]["status"], "unsupported")
        self.assertIn('"Row A"[Author] AND "MIT"[Affiliation] AND 2024:2024[dp]',
                      sent["eutils.ncbi.nlm.nih.gov"][0]["term"][0])
        self.assertIn('AUTH:"Row A" AND AFF:"MIT" AND PUB_YEAR:[2024 TO 2024]',
                      sent["www.ebi.ac.uk"][0]["query"][0])
        self.assertIn("query.affiliation", sent["api.crossref.org"][0])
        self.assertIn("raw_affiliation_strings.search.exact", sent["api.openalex.org"][0]["filter"][0])
        for params, headers in sent.values():
            self.assertFalse(set(params) & {"key", "api_key", "token", "mailto", "email"})
            self.assertEqual(set(headers), {"Accept"})

    def test_wrong_id_cannot_validate_a_different_paper(self):
        def fetch(url, **kwargs):
            return httpx.Response(200, json=EPMC)
        self.assertEqual(search(fetch, pmid="2211", sources=["europepmc"])["count"], 0)
        self.assertEqual(search(fetch, doi="10.1010/bb", sources=["europepmc"])["count"], 0)
        self.assertEqual(search(fetch, year_from=2025, query="test", sources=["europepmc"])["count"], 0)

    def test_provider_error_does_not_hide_other_sources_or_disclose_exception_data(self):
        def fetch(url, **kwargs):
            if "ncbi" in url:
                raise APIError("rate_limit", "HTTP 429", status=429, retry_after=120)
            if "crossref" in url:
                raise RuntimeError("exception details must not leak")
            return httpx.Response(200, json=EPMC)

        result = search(fetch, query="test", sources=["pubmed", "europepmc", "crossref"])
        self.assertTrue(result["partial"])
        self.assertTrue(result["ok"])
        self.assertEqual(result["count"], 1)
        self.assertEqual(result["attempts"][0]["retry_after_seconds"], 120)
        self.assertNotIn("exception details", str(result))
        failed = search(fetch, query="test", sources=["pubmed"])
        self.assertFalse(failed["ok"])
        self.assertFalse(failed["partial"])

    def test_malformed_xml_and_captcha_are_not_no_results(self):
        def fetch(url, **kwargs):
            if "arxiv" in url:
                return httpx.Response(200, content=b'<feed xmlns="http://www.w3.org/2005/Atom">'
                                      b'<entry><title>Error</title><id>error</id></entry></feed>')
            return httpx.Response(200, content=b"<html>Verify your identity</html>")
        result = search(fetch, query="test", sources=["arxiv", "europepmc", "pubmed"])
        self.assertFalse(result["ok"])
        self.assertTrue(all(x["error"] == "invalid_response" for x in result["attempts"]))

    def test_relations_follow_only_validated_europe_pmc_identifiers(self):
        sent = []

        def fetch(url, **kwargs):
            sent.append(url)
            if "/search?" in url:
                return httpx.Response(200, json=EPMC)
            return httpx.Response(200, json={
                "hitCount": 10, "referenceList": {"reference": [
                    {"id": "3000", "source": "MED", "title": "Cited", "pubYear": 2015, "citedOrder": 1}]},
            })
        r = search(fetch, doi="10.1010/aa", relation="references", limit=1)
        self.assertEqual(r["total"], 10)
        self.assertTrue(r["more_available"])
        self.assertIn("/MED/1234/references", sent[-1])
        self.assertEqual(r["results"][0]["pmid"], "3000")
        self.assertEqual(r["results"][0]["reference_number"], 1)
        self.assertEqual(r["results"][0]["content_type"], "metadata")

    def test_openalex_semantic_counts_and_abstract_word_positions(self):
        def fetch(url, **kwargs):
            if "openalex" in url:
                return httpx.Response(200, json={"id": "https://openalex.org/W234", "title": "Paper",
                    "ids": {"pmid": "https://pubmed.ncbi.nlm.nih.gov/1234", "pmcid": "123"},
                    "abstract_inverted_index": {"A": [0, 2], "B": [1]}, "cited_by_count": 6,
                    "primary_location": None, "best_oa_location": None, "open_access": None})
            return httpx.Response(200, json={"paperId": "f" * 40, "externalIds": {"PubMed": "1234"},
                "citationCount": 8, "openAccessPdf": {"url": "https://doi.org/10.1010/AA"}})
        r = search(fetch, pmid="1234", sources=["OpenAlex", "Semantic Scholar"])
        self.assertEqual(r["count"], 1)
        row = r["results"][0]
        self.assertEqual(row["abstract"], "A B A")
        self.assertEqual(row["citation_counts"], {"openalex": 6, "semantic_scholar": 8})
        self.assertEqual(row["full_text_links"][-1]["format"], "landing")

    def test_arxiv_preprint_is_separate_from_journal_version(self):
        def fetch(url, **kwargs):
            if "arxiv" not in url:
                return httpx.Response(200, json=EPMC)
            return httpx.Response(200, content=b"""
              <feed xmlns="http://www.w3.org/2005/Atom" xmlns:arxiv="http://arxiv.org/schemas/atom">
              <entry><title>Test article</title><id>http://arxiv.org/abs/2401.12345v2</id>
              <summary>Summary only</summary><published>2024-01-28T00:00:00Z</published>
              <arxiv:doi>10.1010/aa</arxiv:doi></entry></feed>""")
        result = search(fetch, query="test", sources=["arxiv", "europepmc"])
        self.assertEqual(result["count"], 2)
        row = result["results"][0]
        self.assertEqual(row["kind"], "preprint")
        self.assertEqual(row["related_doi"], "10.1010/aa")
        self.assertEqual(row["full_text_links"][0]["url"], "https://arxiv.org/pdf/2401.12345v2")

    def test_identifiers_bridge_records_but_conflicts_keep_them_apart(self):
        def fetch(url, **kwargs):
            if "openalex" in url:
                return httpx.Response(200, json={"results": [
                    {"id": "W11", "ids": {"pmid": "1234"}, "title": "A"},
                    {"id": "W12", "ids": {"pmid": "5678"}, "doi": "10.1010/aa", "title": "A"},
                ]})
            if "crossref" in url:
                return httpx.Response(200, json={"message": {"items": [
                    {"DOI": "10.1010/aa", "title": ["A"]},
                ]}})
            return httpx.Response(200, json=EPMC)

        r = search(fetch, query="A", sources=["openalex", "crossref", "europepmc"])
        self.assertEqual(r["count"], 2)
        first, second = r["results"]
        self.assertEqual(first["pmid"], "1234")
        self.assertEqual(set(first["source_records"]), {"openalex", "crossref", "europepmc"})
        self.assertEqual(second["pmid"], "5678")
        self.assertEqual(second["source_records"], {"openalex": "https://openalex.org/W12"})

    def test_resolver_query_and_fragment_are_not_shared_with_indexes(self):
        urls = []

        def fetch(url, **kwargs):
            urls.append(url)
            return httpx.Response(200, json=EPMC)

        for value in ["https://doi.org/10.1010/AA?ref=ignore#skip",
                      "https://pubmed.ncbi.nlm.nih.gov/1234/?ref=ignore#skip"]:
            report = search(fetch, query=value, sources=["europepmc"])
            self.assertEqual(report["count"], 1)
            self.assertNotIn("ignore", urls[-1])
            self.assertNotIn("skip", urls[-1])

    def test_invalid_parameters_do_not_touch_network(self):
        for bad in [
            {}, {"doi": "10.1000/../path"}, {"pmid": "01"}, {"doi": "10.1000/a", "query": "term"},
            {"query": "x", "year_from": 2024, "year_to": 2022}, {"query": "test", "limit": 31},
            {"query": "test", "sources": ["not-an-index"]}, {"query": "test", "relation": "references"},
            {"pmid": "123", "relation": "citations", "sources": ["pubmed"]},
        ]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                search(lambda *_a, **_k: self.fail("Network invoked"), **bad)


if __name__ == "__main__":
    unittest.main()
