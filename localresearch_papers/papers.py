"""Free, anonymous bibliographic APIs. The caller supplies the guarded GET transport.

All external strings, including titles and abstracts, are data. Never follow an API's
next-page link, run embedded markup, or retrieve a paper's body in this module.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
import html
import json
import re
import time
import unicodedata
from urllib.parse import quote, unquote, urlencode

from defusedxml import ElementTree as XML

from .transport import ARXIV, CROSSREF, EPMC, EUTILS, OPENALEX, SEMANTIC, APIError, clean_link


class Unsupported(ValueError):
    """A provider cannot apply the requested filters reliably."""


class InvalidResponse(ValueError):
    """Transport succeeded but the payload does not represent a valid API result."""


def _text(value):
    if value is None:
        return ""
    value = html.unescape(str(value))
    # Abstracts include JATS tags. Preserve comparisons like 'p < 0.05' and exponents.
    value = re.sub(r"</?(?:jats:)?(?:p|sec|title|h[1-6]|br|li)\b[^>]*>", " ", value, flags=re.I)
    value = re.sub(r"</?[a-zA-Z][\w:.-]*(?:\s[^>]*)?/?>", "", value)
    return " ".join(value.split())


def _identifier(value, pattern):
    s = str(value or "").strip()
    prefix = re.match(pattern, s, flags=re.I)
    if not prefix:
        return s
    value = s[prefix.end():]
    # A shared resolver URL can contain a query or fragment unrelated to the identifier.
    return re.split(r"[?#]", value, maxsplit=1)[0] if "://" in prefix[0] else value


def _doi(value):
    s = _identifier(value, r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)")
    s = unquote(s).casefold()
    if (re.fullmatch(r"10\.\d{4,9}/[^\s\\\x00-\x1f]{1,360}", s)
            and not any(p in {".", ".."} for p in s.split("/"))):
        return s
    return ""


def _pmid(value):
    s = _identifier(value, r"^(?:https?://pubmed\.ncbi\.nlm\.nih\.gov/|pmid:\s*)").rstrip("/")
    return s if re.fullmatch(r"[1-9][0-9]{0,9}", s) else ""


def _path(part):
    return quote(part, safe="/")


def _year(value):
    m = re.match(r"([12]\d{3})(?:\D|$)", str(value or ""))
    return int(m[1]) if m else None


def _date(year, month=None, day=None):
    if not _year(year):
        return ""
    out = str(year)[:4]
    if month:
        months = "jan feb mar apr may jun jul aug sep oct nov dec".split()
        m = str(month).lower()[:3]
        if m in months:
            m = str(months.index(m) + 1)
        if m.isdigit() and 1 <= int(m) <= 12:
            out += f"-{int(m):02}"
            if str(day).isdigit() and 1 <= int(day) <= 31:
                out += f"-{int(day):02}"
    return out


@dataclass(frozen=True)
class Query:
    query: str
    author: str
    institution: str
    doi: str
    pmid: str
    year_from: int | None
    year_to: int | None
    limit: int

    @property
    def has_year(self):
        return self.year_from is not None or self.year_to is not None

    @property
    def exact(self):
        return bool(self.doi or self.pmid)

    def matches(self, row):
        if self.doi and self.doi != row.get("doi"):
            return False
        if self.pmid and self.pmid != row.get("pmid"):
            return False
        y = row.get("year")
        if self.has_year and (not y or not (self.year_from or 1000) <= y <= (self.year_to or 2999)):
            return False
        return bool(row["title"] or row["doi"] or row["pmid"])


def _get(fetch, url, params=None, *, xml=False):
    if params:
        url += "?" + urlencode(params)
    accept = "application/xml, application/atom+xml, text/xml" if xml else "application/json"
    response = fetch(url, headers={"Accept": accept}, timeout=15)
    if xml:
        return XML.fromstring(response.content)
    data = response.json()
    if not isinstance(data, dict) or data.get("error") or data.get("status") == "error":
        raise InvalidResponse("API returned an error payload")
    return data


def _link(source, url, access, kind="landing"):
    """A candidate supplied by a database, not proof that the URL serves a full text."""
    if not isinstance(url, str) or not url or len(url) > 1200:
        return None
    try:
        url = clean_link(url)
    except APIError:
        return None
    return {"url": url, "access": access, "format": kind, "source": source}


def _record(source, url, title, *, doi=None, pmid=None, pmcid=None, authors=(),
            abstract="", journal="", date="", year=None, citations=None, links=(),
            notices=(), kind="publication"):
    pmcid = re.sub(r"^PMC", "", str(pmcid or "").rstrip("/").rsplit("/", 1)[-1], flags=re.I)
    pmcid = "PMC" + pmcid if re.fullmatch("[1-9][0-9]{0,10}", pmcid) else ""
    links = [x for x in links if x]
    if pmcid:
        links.append(_link(source, f"https://pmc.ncbi.nlm.nih.gov/articles/{pmcid}/", "repository_record"))
    return {
        "title": _text(title), "url": url, "kind": kind, "doi": _doi(doi), "pmid": _pmid(pmid),
        "pmcid": pmcid, "authors": [_text(x) for x in authors if x], "journal": _text(journal),
        "year": _year(year) or _year(date), "publication_date": date,
        "publication_dates": {source: date} if date else {},
        "source_records": {source: url},
        "citation_counts": {source: citations} if isinstance(citations, int) and citations >= 0 else {},
        "abstract": _text(abstract), "abstract_source": source if abstract else "",
        "full_text_links": links, "notices": list(notices),
    }


def _xml_text(node):
    return "".join(node.itertext()) if node is not None else ""


def _pubmed_row(item):
    # Nested references also have ArticleId elements, so only read the article's own IDs.
    med = item.find("MedlineCitation")
    if med is None:
        med = item.find("BookDocument")
    if med is None:
        raise InvalidResponse("Expected PubMed article or book")
    article = med.find("Article")
    if article is None:
        article = med
    pmid = _pmid(med.findtext("PMID"))
    if not pmid:
        raise InvalidResponse("Missing PubMed identifier")
    ids = {e.get("IdType"): e.text for e in item.findall("./*/ArticleIdList/ArticleId")}
    ids.update({e.get("EIdType"): e.text for e in article.findall("ELocationID")
                if e.get("ValidYN", "Y") == "Y" and e.get("EIdType") not in ids})
    authors = []
    for person in article.findall("AuthorList/Author"):
        name = person.findtext("CollectiveName") or " ".join(filter(None, [
            person.findtext("ForeName") or person.findtext("Initials"), person.findtext("LastName"),
            person.findtext("Suffix"),
        ]))
        authors.append(name)
    abstract = " ".join((e.get("Label", "") + ": " if e.get("Label") else "") + _xml_text(e)
                        for e in article.findall("Abstract/AbstractText"))
    pub = article.find("Journal/JournalIssue/PubDate")
    if pub is None:
        pub = article.find("Book/PubDate")
    if pub is None:
        pub = article.find("ArticleDate")
    date = ""
    if pub is not None:
        date = _date(pub.findtext("Year") or pub.findtext("MedlineDate"),
                     pub.findtext("Month"), pub.findtext("Day"))
    types = [x.text for x in article.findall("PublicationTypeList/PublicationType") if x.text]
    notices = [x for x in types if "retract" in x.casefold() or "concern" in x.casefold()]
    return _record("pubmed", f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/",
                   _xml_text(article.find("ArticleTitle")) or _xml_text(article.find("Book/BookTitle")),
                   doi=ids.get("doi"), pmid=pmid, pmcid=ids.get("pmc"), abstract=abstract,
                   journal=article.findtext("Journal/Title") or article.findtext("Book/BookTitle"),
                   date=date, authors=authors, notices=notices,
                   kind="preprint" if "Preprint" in types else "publication")


def _pubmed(fetch, q):
    if q.pmid and not (q.query or q.author or q.institution or q.has_year):
        ids = [q.pmid]
    else:
        terms = [f"({q.query})"] if q.query else []
        if q.pmid:
            terms.append(f"{q.pmid}[PMID]")
        if q.doi:
            terms.append(f'"{q.doi}"[AID]')
        if q.author:
            terms.append(f'"{q.author}"[Author]')
        if q.institution:
            terms.append(f'"{q.institution}"[Affiliation]')
        if q.has_year:
            terms.append(f"{q.year_from or 1000}:{q.year_to or 2999}[dp]")
        data = _get(fetch, EUTILS + "/esearch.fcgi", {
            "db": "pubmed", "retmode": "json", "retmax": q.limit,
            "sort": "relevance", "term": " AND ".join(terms), "tool": "localresearch-papers",
        })["esearchresult"]
        if data.get("ERROR") or data.get("errorlist", {}).get("fieldsnotfound"):
            raise InvalidResponse("PubMed reported invalid or missing search terms")
        if data.get("errorlist") and data.get("idlist"):
            raise InvalidResponse("PubMed dropped one or more terms")
        ids = [s for s in data["idlist"] if _pmid(s) == s][:q.limit]
    if not ids:
        return []
    doc = _get(fetch, EUTILS + "/efetch.fcgi", {
        "db": "pubmed", "id": ",".join(ids), "retmode": "xml", "tool": "localresearch-papers",
    }, xml=True)
    if doc.tag != "PubmedArticleSet" or doc.find("ERROR") is not None:
        raise InvalidResponse("Expected PubMed XML, received another response")
    rows = [_pubmed_row(e) for e in doc if e.tag in {"PubmedArticle", "PubmedBookArticle"}]
    return sorted((r for r in rows if r["pmid"] in ids), key=lambda r: ids.index(r["pmid"]))


def _epmc_row(d, fallback_url=None):
    src, uid = d.get("source"), d.get("id")
    url = (f"https://europepmc.org/article/{quote(str(src), safe='')}/{quote(str(uid), safe='')}"
           if uid and src else fallback_url)
    if not url:
        raise InvalidResponse("Europe PMC record missing source or ID")
    names = [" ".join(filter(None, [x.get("firstName"), x.get("lastName")]))
             if x.get("firstName") and x.get("lastName") else x.get("fullName") or x.get("collectiveName")
             for x in d.get("authorList", {}).get("author", [])]
    if not names and d.get("authorString"):
        names = d["authorString"].rstrip(".").split(", ")
    journal = d.get("journalInfo", {}).get("journal", {}).get("title") or d.get("journalAbbreviation")
    links = []
    for link in d.get("fullTextUrlList", {}).get("fullTextUrl", []):
        code = link.get("availabilityCode")
        if code in {"OA", "F"}:
            links.append(_link("europepmc", link.get("url"), "open_access" if code == "OA" else "free_to_read",
                               link.get("documentStyle", "landing")))
    types = d.get("pubTypeList", {}).get("pubType", [])
    notices = [x for x in types if "retract" in x.casefold() or "concern" in x.casefold()]
    return _record("europepmc", url, d.get("title"), doi=d.get("doi"), pmcid=d.get("pmcid"),
                   pmid=d.get("pmid") or (uid if src == "MED" else None),
                   authors=names, abstract=d.get("abstractText"), journal=journal,
                   date=d.get("firstPublicationDate") or str(d.get("pubYear") or ""),
                   year=d.get("pubYear"), citations=d.get("citedByCount"), links=links, notices=notices,
                   kind="preprint" if src == "PPR" else "publication")


def _epmc_data(fetch, q):
    terms = [f"({q.query})"] if q.query else []
    if q.pmid:
        terms.extend([f"EXT_ID:{q.pmid}", "SRC:MED"])
    for key, value in (("DOI", q.doi), ("AUTH", q.author), ("AFF", q.institution)):
        if value:
            terms.append(f'{key}:"{value}"')
    if q.has_year:
        terms.append(f"PUB_YEAR:[{q.year_from or 1000} TO {q.year_to or 2999}]")
    data = _get(fetch, EPMC + "/search", {"query": " AND ".join(terms), "format": "json",
                                        "resultType": "core", "pageSize": q.limit})
    return data["resultList"]["result"]


def _epmc(fetch, q):
    return [_epmc_row(d) for d in _epmc_data(fetch, q)]


def _relations(fetch, q, relation, page=1):
    source, uid = "MED", q.pmid
    if q.doi:
        anchors = [x for x in _epmc_data(fetch, q) if _doi(x.get("doi")) == q.doi]
        if not anchors:
            raise APIError("not_indexed", "Europe PMC has no matching DOI to use as an anchor")
        anchor = next((x for x in anchors if x.get("source") == "MED"), anchors[0])
        source, uid = anchor.get("source"), anchor.get("id")
    if not (re.fullmatch("[A-Z]{2,10}", str(source)) and re.fullmatch(r"[\w.-]{1,80}", str(uid))
            and uid and uid not in {".", ".."}):
        raise InvalidResponse("Invalid Europe PMC record identifier")
    endpoint = f"{EPMC}/{source}/{uid}/{relation}"
    data = _get(fetch, endpoint, {"format": "json", "pageSize": q.limit, "page": page})
    key = relation[:-1]
    total = int(data["hitCount"])
    items = (data.get(key + "List") or {}).get(key, [])
    if total > (page-1)*q.limit and not items:
        raise InvalidResponse("Europe PMC reported hits without records")
    rows = []
    for item in items:
        row = _epmc_row(item, endpoint)
        if item.get("citedOrder"):
            row["reference_number"] = item["citedOrder"]
        if not item.get("id"):
            row["notices"].append("Unmatched reference, link points to the source's reference list")
        rows.append(row)
    more = total > page * q.limit
    return rows, {"anchor_url": f"https://europepmc.org/article/{source}/{uid}",
                  "relation_endpoint": endpoint, "total": total, "more_available": more,
                  "relation_page": page, "next_relation_page": page + 1 if more else None,
                  "total_definition": "Europe PMC indexed records. The article bibliography can differ."}


def _tokens(s):
    s = unicodedata.normalize("NFKD", s.casefold())
    return re.findall(r"\w+", "".join(c for c in s if not unicodedata.combining(c)))


def _byline_match(needle, names):
    # Crossref query.author is a relevance boost, not an exact filter.
    terms = _tokens(needle)
    for name in names:
        words = _tokens(name)
        if all(any(w == t or (len(t) == 1 and w.startswith(t)) for w in words) for t in terms):
            return True
    return False


def _crossref(fetch, q):
    if q.pmid:
        raise Unsupported("Crossref does not index PMID as a lookup field")
    if q.doi:
        items = [_get(fetch, CROSSREF + "/" + _path(q.doi))["message"]]
    else:
        params = {
            "rows": q.limit, "select": "title,DOI,author,abstract,container-title,published,"
                                      "is-referenced-by-count,type",
        }
        for k, v in (("query.bibliographic", q.query), ("query.author", q.author),
                     ("query.affiliation", q.institution)):
            if v:
                params[k] = v
        # Without work-type filtering, Crossref can rank grants and concepts above papers.
        filters = ["type:journal-article", "type:posted-content", "type:proceedings-article"]
        filters.extend(f"{k}-pub-date:{v}" for k, v in
                       [("from", q.year_from), ("until", q.year_to)] if v)
        params["filter"] = ",".join(filters)
        items = _get(fetch, CROSSREF, params)["message"]["items"]
    rows = []
    for d in items:
        doi = _doi(d.get("DOI"))
        if not doi or not (q.exact or d.get("title")):
            continue
        authors = d.get("author", [])
        names = [a.get("name") or " ".join(filter(None, [a.get("given"), a.get("family")]))
                 for a in authors]
        affiliations = [aff.get("name", "") for a in authors for aff in a.get("affiliation", [])]
        if q.author and not _byline_match(q.author, names):
            continue
        if q.institution and not any(set(_tokens(q.institution)) <= set(_tokens(aff)) for aff in affiliations):
            continue
        date = (d.get("published") or d.get("issued") or {}).get("date-parts", [[]])[0]
        # Crossref links for text mining/syndication need not be public or licensed for reading.
        rows.append(_record("crossref", CROSSREF + "/" + _path(doi), (d.get("title") or [""])[0],
                            doi=doi, authors=names, abstract=d.get("abstract"),
                            journal=(d.get("container-title") or [""])[0],
                            date=_date(*date[:3]) if date else "", citations=d.get("is-referenced-by-count"),
                            kind="preprint" if d.get("subtype") == "preprint" else
                            "posted_content" if d.get("type") == "posted-content" else "publication"))
    return rows


def _openalex(fetch, q):
    params = {"select": "id,doi,ids,title,authorships,publication_date,publication_year,primary_location,"
                        "abstract_inverted_index,cited_by_count,open_access,best_oa_location,is_retracted,type"}
    if q.exact:
        key = "doi:" + _path(q.doi) if q.doi else "pmid:" + q.pmid
        items = [_get(fetch, OPENALEX + "/" + key, params)]
    else:
        params["per_page"] = q.limit
        if q.query:
            params["search"] = q.query
        filters = []
        if q.has_year:
            filters.append(f"publication_year:{q.year_from or 1000}-{q.year_to or 2999}")
        for field, terms in [("raw_author_name.search", q.author),
                             ("raw_affiliation_strings.search.exact", q.institution)]:
            if terms:
                if re.search(r"[,|:!]", terms):
                    raise Unsupported("Use a simple author or institution phrase for OpenAlex")
                filters.append(f'{field}:"{terms}"')
        if filters:
            params["filter"] = ",".join(filters)
        data = _get(fetch, OPENALEX, params)
        if data.get("meta", {}).get("timed_out"):
            raise InvalidResponse("OpenAlex marked the result incomplete")
        items = data["results"]
    rows = []
    for d in items:
        ids = d.get("ids") or {}
        loc = d.get("primary_location") or {}
        oa = d.get("best_oa_location") or {}
        words = sorted((p, word) for word, places in (d.get("abstract_inverted_index") or {}).items()
                       for p in places if isinstance(p, int))
        links = []
        if oa.get("is_oa"):
            for key, kind in (("pdf_url", "pdf"), ("landing_page_url", "landing")):
                links.append(_link("openalex", oa.get(key), "open_access", kind))
        access = d.get("open_access") or {}
        if access.get("is_oa"):
            links.append(_link("openalex", access.get("oa_url"), "open_access"))
        wid = d["id"].rstrip("/").rsplit("/", 1)[-1]
        if not re.fullmatch(r"W[0-9]+", wid):
            raise InvalidResponse("Invalid OpenAlex work ID")
        rows.append(_record("openalex", "https://openalex.org/" + wid, d.get("title"),
                            doi=d.get("doi"), pmid=ids.get("pmid"), pmcid=ids.get("pmcid"),
                            authors=[(a.get("author") or {}).get("display_name") or a.get("raw_author_name")
                                     for a in d.get("authorships", [])],
                            abstract=" ".join(word for _, word in words),
                            journal=(loc.get("source") or {}).get("display_name") or loc.get("raw_source_name"),
                            date=d.get("publication_date") or "", year=d.get("publication_year"),
                            citations=d.get("cited_by_count"), links=links,
                            kind="preprint" if d.get("type") == "preprint" else "publication",
                            notices=["Retracted"] if d.get("is_retracted") else []))
    return rows


def _semantic(fetch, q):
    if q.institution or not (q.query or q.exact):
        raise Unsupported("Semantic Scholar needs keywords or an ID and lacks an affiliation filter")
    params = {"fields": "title,abstract,year,externalIds,authors,venue,citationCount,"
                        "publicationDate,openAccessPdf,url"}
    if q.exact:
        key = "DOI:" + _path(q.doi) if q.doi else "PMID:" + q.pmid
        items = [_get(fetch, SEMANTIC + "/" + key, params)]
    else:
        params.update(query=q.query.replace("-", " "), limit=q.limit)
        if q.has_year:
            params["year"] = f"{q.year_from or ''}-{q.year_to or ''}"
        data = _get(fetch, SEMANTIC + "/search", params)
        items = [] if data.get("total") == 0 else data["data"]
    rows = []
    for d in items:
        ids, oa = d.get("externalIds") or {}, d.get("openAccessPdf") or {}
        names = [a.get("name", "") for a in d.get("authors") or []]
        if q.author and not _byline_match(q.author, names):
            continue
        if not re.fullmatch("[a-fA-F0-9]{40}", d.get("paperId") or ""):
            raise InvalidResponse("Invalid Semantic Scholar ID")
        url = "https://www.semanticscholar.org/paper/" + d["paperId"]
        # openAccessPdf sometimes points to a DOI landing page, not a PDF.
        link = _link("semantic_scholar", oa.get("url"), "open_access")
        rows.append(_record("semantic_scholar", url, d.get("title"), doi=ids.get("DOI"),
                            pmid=ids.get("PubMed"), pmcid=ids.get("PubMedCentral"),
                            authors=names, abstract=d.get("abstract"), journal=d.get("venue"),
                            date=d.get("publicationDate") or "", year=d.get("year"),
                            citations=d.get("citationCount"), links=[link]))
    return rows


def _arxiv(fetch, q):
    if q.institution or q.exact:
        raise Unsupported("arXiv search supports keywords, author and submission year, not affiliation, DOI or PMID")
    parts = re.findall(r'"[^"]+"|[^\s"]+', q.query)
    terms = ["all:" + s for s in parts]
    if q.author:
        terms.append(f'au:"{q.author}"')
    if q.has_year:
        terms.append(f"submittedDate:[{q.year_from or 1991}01010000 TO {q.year_to or 2999}12312359]")
    doc = _get(fetch, ARXIV, {"search_query": " AND ".join(terms), "max_results": q.limit}, xml=True)
    atom, arxiv = "{http://www.w3.org/2005/Atom}", "{http://arxiv.org/schemas/atom}"
    if doc.tag != atom + "feed":
        raise InvalidResponse("Expected an arXiv Atom feed")
    rows = []
    for e in doc.findall(atom + "entry"):
        uid = e.findtext(atom + "id", "").split("/abs/")[-1]
        if not re.fullmatch(r"(?:\d{4}\.\d{4,5}|[a-zA-Z.-]+/\d{7})(?:v\d+)?", uid):
            raise InvalidResponse("arXiv returned an error entry or unknown ID format")
        date = e.findtext(atom + "published", "")[:10]
        pdf = _link("arxiv", "https://arxiv.org/pdf/" + uid, "free_to_read", "pdf")
        record = _record("arxiv", "https://arxiv.org/abs/" + uid, e.findtext(atom + "title"),
                         authors=[a.findtext(atom + "name") for a in e.findall(atom + "author")],
                         abstract=e.findtext(atom + "summary"), journal="arXiv", date=date,
                         kind="preprint", links=[pdf])
        # An arXiv journal DOI points to a related version, not necessarily identical text.
        journal_doi = _doi(e.findtext(arxiv + "doi"))
        if journal_doi:
            record["related_doi"] = journal_doi
        rows.append(record)
    return rows


_PROVIDERS = {
    "pubmed": _pubmed, "europepmc": _epmc, "crossref": _crossref,
    "openalex": _openalex, "semantic_scholar": _semantic, "arxiv": _arxiv,
}


def _same(a, b):
    if a["kind"] != b["kind"]:
        return False
    matches = [a[k] == b[k] for k in ("doi", "pmid", "pmcid") if a[k] and b[k]]
    if matches:
        return all(matches)
    return a["url"] == b["url"]


def _merge(primary, duplicate):
    for k in ("doi", "pmid", "pmcid", "authors", "journal", "publication_date", "year", "title"):
        if not primary[k]:
            primary[k] = duplicate[k]
    if not primary["abstract"] and duplicate["abstract"]:
        primary["abstract"], primary["abstract_source"] = duplicate["abstract"], duplicate["abstract_source"]
    for key in ("source_records", "publication_dates", "citation_counts"):
        primary[key].update(duplicate[key])
    for key in ("full_text_links", "notices"):
        primary[key].extend(duplicate[key])


def _fuse(groups):
    # Label every source; never equate two studies just because their titles look alike.
    # Interleave provider ranks deterministically even when HTTP completes out of order.
    rows = []
    for i in range(max(map(len, groups), default=0)):
        for group in groups:
            if i >= len(group):
                continue
            r = group[i]
            primary = next((x for x in rows if _same(x, r)), None)
            if primary is None:
                rows.append(r)
            else:
                _merge(primary, r)
                # A later record can supply both IDs and connect two existing entries.
                for x in list(rows):
                    if x is not primary and _same(x, primary):
                        _merge(primary, x)
                        rows.remove(x)
    return rows


def _rank_topic(rows, query):
    """Stable term coverage for mixed indexes. Preserve native order for structured searches."""
    if not re.fullmatch(r"[\w\s-]+", query) or re.search(r"\b(?:AND|OR|NOT)\b", query):
        return "source_order"

    def words(s):
        # Normalize common scientific notation such as αβ and 'alpha beta' equivalently.
        s = re.sub("[Α-Ωα-ω]", lambda m: " " + unicodedata.name(m[0], "").split(" ")[-1] + " ", s)
        return set(_tokens(s))

    terms = words(query) - {"a", "an", "the", "of", "and", "in", "on", "for", "or", "to"}
    if len(terms) < 2:
        return "source_order"

    def score(row):
        title = words(row["title"])
        found = terms & (title | words(row["abstract"]))
        return len(found), len(terms & title)

    rows.sort(key=score, reverse=True)
    return "term_coverage_then_title_then_source_order"


def _compact(rows, abstract_chars):
    cap = min(abstract_chars, 24000 // max(len(rows), 1))
    for row in rows:
        text = row["abstract"]
        row["abstract_chars_total"] = len(text)
        row["abstract_truncated"] = len(text) > cap
        row["abstract"] = text[:cap]
        row["content_type"] = "metadata+abstract" if row["abstract"] else "metadata"
        row["authors_total"] = len(row["authors"])
        row["authors"] = row["authors"][:16]
        row["authors_truncated"] = len(row["authors"]) < row["authors_total"]
        row["notices"] = list(dict.fromkeys(row["notices"]))
        links = {}
        for link in row["full_text_links"]:
            links.setdefault(link["url"], link)
        row["full_text_links"] = list(links.values())[:8]
        if row["pmcid"]:
            row["open_article_candidate"] = row["pmcid"]
        row["source"] = next(iter(row["source_records"]))
    return rows


def _source_name(s):
    key = re.sub(r"[\s_-]", "", str(s).lower())
    key = {"semantic": "semantic_scholar", "semanticscholar": "semantic_scholar",
           "epmc": "europepmc", "ncbi": "pubmed"}.get(key, key)
    if key not in _PROVIDERS:
        raise ValueError("sources must be chosen from " + ", ".join(_PROVIDERS))
    return key


def search(fetch, *, query="", author="", institution="", doi="", pmid="", year_from=None,
           year_to=None, limit=8, sources=None, relation="search", abstract_chars=1600, relation_page=1):
    """Search public records or list Europe PMC references/citations anchored by one DOI/PMID."""
    query, author, institution, doi, pmid = (str(v or "").strip() for v in
                                             (query, author, institution, doi, pmid))
    if not (1 <= limit <= 30 and 0 <= abstract_chars <= 12000):
        raise ValueError("limit must be 1–30 and abstract_chars 0–12000")
    if not (1000 <= (year_from if year_from is not None else 1000)
            <= (year_to if year_to is not None else 2999) <= 2999):
        raise ValueError("Invalid or reversed publication year range")
    if len(query) > 600 or max(len(author), len(institution)) > 180:
        raise ValueError("Query must be ≤600 characters, author and institution ≤180")
    if any('"' in s or any(ord(c) < 32 for c in s) for s in (author, institution)):
        raise ValueError("Use plain author and institution names without quotes or control characters")
    if not doi and not pmid:
        if _doi(query):
            doi, query = query, ""
        elif query.lower().startswith(("pmid:", "https://pubmed.ncbi.nlm.nih.gov/")) and _pmid(query):
            pmid, query = query, ""
    if re.search(r"(?i)\b(?:https?|file)://", query) or query.casefold().startswith(("pmid:", "doi:")):
        raise ValueError("Use a valid DOI or PMID, not a general URL")
    if doi and pmid:
        raise ValueError("Supply only one identifier")
    if not any([query, author, institution, doi, pmid]):
        raise ValueError("Supply keywords, author, institution, DOI or PMID")
    if (doi and not _doi(doi)) or (pmid and not _pmid(pmid)):
        raise ValueError("Invalid DOI or PMID")
    if (doi or pmid) and (query or author or institution):
        raise ValueError("Look up a DOI/PMID separately from keyword, author or institution searches")
    if relation not in {"search", "references", "citations"}:
        raise ValueError("relation must be search, references or citations")
    if not 1 <= relation_page <= 10000 or (relation == "search" and relation_page != 1):
        raise ValueError("Use relation_page 1–10000 for references or citations only")
    if isinstance(sources, str):
        sources = [sources]
    names = list(dict.fromkeys(_source_name(s) for s in sources or ()))
    automatic = not names
    candidates = max(8, limit) if automatic and query else limit
    q = Query(query, author, institution, _doi(doi), _pmid(pmid), year_from, year_to, candidates)
    if relation != "search":
        if not q.exact or (doi and pmid) or q.has_year or names not in ([], ["europepmc"]):
            raise ValueError("For citations/references supply one DOI or PMID, no year filter, and Europe PMC")
        names = ["europepmc"]
    elif automatic:
        names = ["pubmed", "europepmc"]
        if q.doi and not q.pmid:
            names.append("crossref")

    def run(name):
        start = time.monotonic()
        info = {"source": name, "status": "error", "count": 0}
        extra = {}
        rows = []
        try:
            if relation == "search":
                candidates = _PROVIDERS[name](fetch, q)
                rows = [x for x in candidates if q.matches(x)]
            else:
                rows, extra = _relations(fetch, q, relation, relation_page)
            info.update(status="ok" if rows else "no_results", count=len(rows))
        except Unsupported as exc:
            info.update(status="unsupported", message=str(exc))
        except APIError as exc:
            if exc.status == 404 and q.exact and relation == "search" and name in {
                    "crossref", "openalex", "semantic_scholar"}:
                info.update(status="no_results", http_status=404)
            else:
                info.update(exc.as_dict())
        except InvalidResponse as exc:
            info.update(error="invalid_response", message=str(exc))
        except (json.JSONDecodeError, XML.ParseError, KeyError, IndexError, TypeError, ValueError) as exc:
            info.update(error="invalid_response", message=f"Malformed or incomplete API payload ({type(exc).__name__})")
        except Exception as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            info.update(error=type(exc).__name__, message=f"HTTP {status}" if status else "API call failed")
        info["elapsed_ms"] = round((time.monotonic() - start) * 1000)
        return rows, info, extra

    with ThreadPoolExecutor(max_workers=min(3, len(names))) as pool:
        batches = list(pool.map(run, names))
    if automatic and relation == "search" and not q.exact and not any(batch[0] for batch in batches):
        batches.append(run("crossref"))
        if not batches[-1][0] and not q.institution:
            batches.append(run("arxiv"))
    attempts = [info for _, info, _ in batches]
    groups = [group for group, _, _ in batches]
    results = _fuse(groups) if relation == "search" else groups[0]
    ranking = _rank_topic(results, q.query) if automatic and q.query else "source_order"
    completed = sum(a["status"] in {"ok", "no_results"} for a in attempts)
    return {
        "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "ok": completed > 0, "partial": 0 < completed < len(attempts),
        "relation": relation, "full_text_fetched": False, "ranking": ranking,
        "attempts": attempts, "results": _compact(results[:limit], abstract_chars),
        "count": min(len(results), limit), "more_candidates": len(results) > limit,
        **batches[0][2],
    }
