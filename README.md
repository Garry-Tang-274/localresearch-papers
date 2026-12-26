# LocalResearch Papers

同一篇论文，出版日期为什么对不上？查 [Jolliffe 和 Cadima 的主成分分析综述](https://pubmed.ncbi.nlm.nih.gov/26953178/)时，PubMed 和 Crossref 返回了 2016 年 4 月 13 日，Europe PMC 的首次发表日期却是 4 月 1 日。`lr-papers` 按 DOI、PMID 或 PMCID 合并题录，保留各库给出的日期、被引次数和原始链接。

When was Jolliffe and Cadima’s review of principal component analysis published? PubMed and Crossref report 13 April 2016, while Europe PMC lists 1 April as its first publication date. `lr-papers` matches records by identifier and keeps each index’s dates, citation counts and links.

## 先查一篇 · Start with one paper

下载或克隆仓库，在根目录用 Python 3.10 或更高版本安装。无需 API 密钥。

Download or clone the repository. From its root, use Python 3.10 or later. No API key is needed.

### Windows · PowerShell

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install .
.\.venv\Scripts\lr-papers.exe --doi 10.1098/rsta.2015.0202
```

### macOS · Linux

```sh
python3 -m venv .venv
.venv/bin/python -m pip install .
.venv/bin/lr-papers --doi 10.1098/rsta.2015.0202
```

### 查询结果 · Output

下面用 `lr-papers` 代指上面的可执行文件。一次查询通常能把三个来源合成一条，PMID 是 `26953178`。

Use the executable above wherever you see `lr-papers` below. This lookup usually returns one record from three sources, with PMID `26953178`.

| 来源 · Index | 取自 · Field | 日期 · Date |
| --- | --- | --- |
| [PubMed](https://pubmed.ncbi.nlm.nih.gov/26953178/) | Journal issue | 2016-04-13 |
| [Europe PMC](https://europepmc.org/article/MED/26953178) | firstPublicationDate | 2016-04-01 |
| [Crossref](https://api.crossref.org/works/10.1098/rsta.2015.0202) | published | 2016-04-13 |

## 顺着引用找 · Follow the citations

```sh
lr-papers --pmid 26953178 --relation references --limit 2
lr-papers --pmid 26953178 --relation references --limit 2 --page 2
lr-papers --pmid 26953178 --relation citations --limit 3 --json
```

`references` 查它引用了谁，`citations` 查谁引用了它。翻页时保持 `--limit` 不变。这里的 `total` 是 Europe PMC 收录的记录数，和论文末尾的参考文献条数可能不同。

`references` lists works the paper cites; `citations` lists works citing it. Keep the same `--limit` between pages. The `total` is Europe PMC’s indexed count, which may differ from the paper’s bibliography.

## 按主题查 · Search by topic

```sh
lr-papers "principal component analysis" --author Jolliffe --year-from 2016 --year-to 2016
lr-papers "principal component analysis" --source crossref --source arxiv --limit 4
lr-papers --pmid 26953178 --abstract-chars 500 --json
```

- 默认先查 `pubmed` 和 `europepmc`。按 DOI 查时加 `crossref`；普通检索未取得记录时再试 `crossref` 和适用的 `arxiv`。重复 `--source` 可指定只查哪些库，另可选 `openalex` 和 `semantic_scholar`。查询词会发给这些公开服务，请勿输入非公开信息。

  Searches start with `pubmed` and `europepmc`. DOI lookups add `crossref`. If a topic search returns no records, the tool tries `crossref`, then `arxiv` where supported. Repeat `--source` to use only named indexes. `openalex` and `semantic_scholar` are also available. Search terms go to the providers; use public queries only.
- 默认显示 3 条，最多 30 条。年份含首尾；机构条件 `--institution` 可能匹配的是合作者。标题相同不足以合并。arXiv 预印本单列，`related_doi` 指向关联的期刊版本。

  The default is 3 records, up to 30. Years are inclusive; an `--institution` match may belong to a coauthor. Identical titles alone never merge records. arXiv preprints stay separate, with any journal DOI in `related_doi`.
- 默认只显示题录。用 `--abstract-chars` 指定摘要长度，每篇至多 12,000 字符，合计至多 24,000。JSON 中的 `full_text_links` 是候选链接，程序不会打开。

  Set `--abstract-chars` to include abstracts, up to 12,000 characters per record and 24,000 in total. The program does not open the candidate links in `full_text_links` or download full text.

## 看懂返回值 · Read the result

`--json` 保留 `source_records`、`publication_dates`、`citation_counts` 和每个来源的 `attempts`。被引数缺失不代表零，各库数字不能相加。

Use `--json` for source records, dates, citation counts and per-index attempts. A missing count is not zero. Do not add counts across indexes.

即使在同一个库里，数字也可能不同。2026-12-26（UTC）核对上面的综述时，Europe PMC 题录中的 `citedByCount` 是 3,287，引用列表的 `hitCount` 是 3,075。要逐条翻查，按列表的 `next_relation_page` 继续。

Even one provider may return different counts. On 26 December 2026 (UTC), Europe PMC reported 3,287 citations on this review’s record but 3,075 hits in its citations list. To page through the list, follow `next_relation_page`.

| 退出码 · Exit | 含义 · Meaning |
| --- | --- |
| 0 | 查询完成，可能没有匹配项。Completed, possibly with no matches. |
| 1 | 所选来源均未成功。No selected index completed the request. |
| 2 | 参数有误。Invalid arguments. |
| 3 | 部分来源返回结果或确认未命中，另有来源失败或不支持该条件。Partial response; check `attempts` for errors or unsupported filters. |

遇到 HTTP 429，按服务提示等待。请求按进程内的来源限速，请勿并行启动多个实例。

On HTTP 429, wait as directed by the provider. Rate limits apply per index within one process; avoid running multiple instances in parallel.

## 离线测试 · Offline tests

用安装时的虚拟环境运行 / Run in the same virtual environment:

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

```sh
.venv/bin/python -m unittest discover -s tests -v
```
