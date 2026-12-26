"""Command line for the public metadata search."""
from __future__ import annotations

import argparse
import json
import sys

from . import __version__
from .papers import search
from .transport import fetch


def parser():
    p = argparse.ArgumentParser(
        prog="lr-papers", allow_abbrev=False,
        description="Find papers and check their source records. No PDFs or full text are downloaded.",
        epilog="Example: lr-papers --doi 10.1098/rsta.2015.0202 --relation references --limit 3",
    )
    p.add_argument("query", nargs="?", default="", help="quoted keywords, a DOI or PMID:1234")
    ids = p.add_mutually_exclusive_group()
    ids.add_argument("--doi", help="look up one DOI or doi.org URL")
    ids.add_argument("--pmid", help="look up one PubMed ID")
    p.add_argument("--author", help="search author names")
    p.add_argument("--institution", help="search affiliations on the paper")
    p.add_argument("--year-from", type=int, help="first publication year, inclusive")
    p.add_argument("--year-to", type=int, help="last publication year, inclusive")
    p.add_argument("--source", action="append", dest="sources",
                   help="repeat to combine indexes: pubmed, europepmc, crossref, openalex, semantic_scholar, arxiv")
    p.add_argument("--relation", choices=["references", "citations"], default="search",
                   help="use Europe PMC to retrieve works cited by or citing one DOI/PMID")
    p.add_argument("--page", type=int, dest="relation_page", default=1,
                   help="page of references or citations, starting at 1")
    p.add_argument("--limit", type=int, default=3, help="records per page, 1–30 (default: 3)")
    p.add_argument("--abstract-chars", type=int, default=0, help="abstract length, 0–12000 (default: 0)")
    p.add_argument("--json", action="store_true", help="emit structured output instead of plain text")
    p.add_argument("--version", action="version", version="%(prog)s " + __version__)
    return p


def _summary(attempt):
    text = f"{attempt['source']}: {attempt['status']}"
    if attempt["status"] == "ok":
        text += f" ({attempt['count']})"
    if "message" in attempt:
        text += f" — {attempt['message']}"
    if "retry_after_seconds" in attempt:
        text += f"; retry after {attempt['retry_after_seconds']} s"
    return text


def _record_lines(index, row):
    title = row["title"] or "(untitled record)"
    yield f"{index}. {title} [{row['kind']}]"
    authors = ", ".join(row["authors"][:3]) + (" et al." if row["authors_total"] > 3 else "")
    if authors or row["journal"]:
        yield "   " + " · ".join(x for x in (authors, row["journal"]) if x)
    ids = [f"{key.upper()} {row[key]}" for key in ("doi", "pmid", "pmcid") if row[key]]
    if "related_doi" in row:
        ids.append("Related journal DOI " + row["related_doi"])
    if ids:
        yield "   " + " · ".join(ids)
    for source, url in row["source_records"].items():
        bits = [source]
        if source in row["publication_dates"]:
            bits.append(str(row["publication_dates"][source]))
        if source in row["citation_counts"]:
            bits.append(f"cited by {row['citation_counts'][source]}")
        yield f"   {' · '.join(bits)}  {url}"
    for notice in row["notices"]:
        yield f"   Notice: {notice}"
    if row["abstract"]:
        suffix = "…" if row["abstract_truncated"] else ""
        yield f"   Abstract ({row['abstract_source']}): {row['abstract']}{suffix}"


def lines(report):
    if not report["ok"]:
        yield "Search failed. No selected index answered successfully."
    elif report["partial"]:
        yield "Partial results. Check the index statuses before interpreting missing records."
    elif not report["count"]:
        yield "No matching records on this page."
    yield " | ".join(_summary(a) for a in report["attempts"])
    if "anchor_url" in report:
        direction = "Works cited by" if report["relation"] == "references" else "Works citing"
        yield f"{direction} {report['anchor_url']}"
        yield f"Europe PMC: {report['total']} indexed; page {report['relation_page']}."
    for i, row in enumerate(report["results"], start=1):
        yield ""
        yield from _record_lines(row.get("reference_number", i), row)
    if report.get("next_relation_page"):
        yield f"Next: repeat with --page {report['next_relation_page']} and the same --limit."
    elif report["more_candidates"]:
        yield "More candidates were found. Increase --limit to see more."
    if report["ok"]:
        yield ""
        noun = "record" if report["count"] == 1 else "records"
        yield f"{report['count']} {noun} shown · {report['checked_at']} · Full text not fetched."


def main(argv=None):
    p = parser()
    options = vars(p.parse_args(argv))
    as_json = options.pop("json")
    try:
        report = search(fetch, **options)
    except ValueError as exc:
        p.error(str(exc))
    if as_json:
        print(json.dumps(report, indent=2))
    else:
        # Provider text may contain terminal control sequences.
        for line in lines(report):
            print("".join(c if c.isprintable() else " " for c in line))
    if not report["ok"]:
        return 1
    return 3 if report["partial"] else 0


def entry():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    try:
        return main()
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(entry())
