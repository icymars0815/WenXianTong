"""Bounded, read-only work search (OpenAlex, PubMed); never starts a download or an assist request."""
import os
import threading
import time
from datetime import date
from xml.etree import ElementTree
from urllib.error import HTTPError
from urllib.parse import urlencode

from ablesci.flow.core import doi_value
from ablesci.papers.metadata import get_json, metadata_bytes, reconstruct_abstract

_semantic_lock = threading.Lock()
_last_semantic = 0.0
_WORK_FIELDS = "id,doi,title,authorships,publication_year,primary_location,open_access,cited_by_count,is_retracted"

def search_works(query, cursor="*", year_from=None, year_to=None, open_access=False, page_size=50, mode="keyword", api_key=None,
                 *, abstracts=False, publication_since=None, publication_until=None):
    if mode not in ("keyword", "exact", "semantic"):
        raise ValueError("搜索模式须为 keyword、exact 或 semantic")
    limit = 2000 if mode == "semantic" else 500
    if not isinstance(query, str) or not query.strip() or len(query) > limit:
        raise ValueError("检索词为空或超过该模式的长度上限")
    if not isinstance(cursor, str) or not cursor or len(cursor) > 4096:
        raise ValueError("无效的翻页游标")
    filters = []
    for value, name in ((year_from, "from_publication_date"), (year_to, "to_publication_date")):
        if value not in (None, ""):
            if isinstance(value, bool) or not str(value).isdigit() or not 1800 <= int(value) <= 2100:
                raise ValueError("年份须为 1800 至 2100")
            if mode != "semantic":
                filters.append(name + ":" + str(value) + ("-01-01" if name.startswith("from") else "-12-31"))
    if year_from and year_to and int(year_from) > int(year_to):
        raise ValueError("起始年份不能晚于结束年份")
    if mode == "semantic":
        if year_from and year_to:
            filters.append("publication_year:%s-%s" % (year_from, year_to))
        elif year_from:
            filters.append("publication_year:>%d" % (int(year_from) - 1))
        elif year_to:
            filters.append("publication_year:<%d" % (int(year_to) + 1))
    if not isinstance(open_access, bool):
        raise ValueError("开放获取筛选参数无效")
    if isinstance(page_size, bool) or not isinstance(page_size, int) or not 1 <= page_size <= 100:
        raise ValueError("每页数量须为 1 至 100")
    if mode == "semantic" and (page_size > 50 or cursor != "*"):
        raise ValueError("语义搜索每次最多 50 条，不支持游标翻页")
    if open_access:
        filters.append("is_oa:true")
    if publication_since:
        start = max(date.fromisoformat(publication_since), date(int(year_from or 1800), 1, 1))
        end = date(int(year_to or 2100), 12, 31)
        if publication_until:
            end = min(end, date.fromisoformat(publication_until))
        if start > end:
            return dict(records=[], total=0, next_cursor=None)
        filters = [f for f in filters if "publication_date:" not in f]
        filters.extend(["from_publication_date:" + start.isoformat(), "to_publication_date:" + end.isoformat()])
    search_field = {"keyword": "search", "exact": "search.exact", "semantic": "search.semantic"}[mode]
    params = {search_field: query.strip(), "per-page": page_size,
              "select": _WORK_FIELDS + ",relevance_score"}
    if mode != "semantic":
        params["cursor"] = cursor
    if abstracts:
        params["select"] += ",abstract_inverted_index"
    if filters:
        params["filter"] = ",".join(filters)
    key = (api_key if api_key is not None else os.environ.get("OPENALEX_API_KEY", "")).strip()
    if not key and mode != "semantic" and cursor != "*":
        raise ValueError("OpenAlex 游标翻页需要免费 API Key；请在服务进程环境中配置 OPENALEX_API_KEY 后重启")
    data = _works_request(params, key, mode)
    records = _work_records(data, page_size, abstracts)
    meta = data.get("meta") if isinstance(data.get("meta"), dict) else {}
    return dict(records=records, total=meta.get("count"), next_cursor=meta.get("next_cursor") if mode != "semantic" else None,
                notice=str(meta.get("notice") or "")[:1000], cost_usd=meta.get("cost_usd"), mode=mode, source="OpenAlex",
                key_configured=bool(key), paging_requires_api_key=mode != "semantic",
                usage_note="匿名额度共享；关键词游标翻页需免费 API Key，可在设置中配置。" if not key else "使用已配置的 API Key；额度以 OpenAlex 当前政策为准。")


def _works_request(params, key, mode="keyword"):
    if key:
        params["api_key"] = key
    url = "https://api.openalex.org/works?" + urlencode(params)
    if len(url.encode("utf-8")) > 4094:
        raise ValueError("检索请求编码后超过 OpenAlex 长度上限，请缩短检索词或分组搜索")
    try:
        if mode == "semantic":
            global _last_semantic
            with _semantic_lock:
                delay = 1.0 - (time.monotonic() - _last_semantic)
                if delay > 0:
                    time.sleep(delay)
                _last_semantic = time.monotonic()
                data = get_json(url)
        else:
            data = get_json(url)
    except HTTPError as exc:
        if exc.code == 401:
            raise ValueError("OpenAlex 拒绝认证；检查 API Key，游标翻页需要免费密钥") from None
        if exc.code == 429:
            raise ValueError("OpenAlex 达到请求频率或额度限制，请稍后重试") from None
        raise ValueError("OpenAlex 检索失败（HTTP %s）" % exc.code) from None
    except Exception:
        raise ValueError("OpenAlex 检索失败，可能是网络、服务限额或接口不可用，请稍后重试") from None
    if not isinstance(data, dict) or not isinstance(data.get("results"), list):
        raise ValueError("OpenAlex 返回格式异常")
    return data


def _work_records(data, page_size, abstracts):
    records = []
    def obj(value):
        return value if isinstance(value, dict) else {}
    for work in data["results"][:page_size]:
        if not isinstance(work, dict):
            continue
        location = obj(work.get("primary_location"))
        source = obj(location.get("source"))
        byline = work.get("authorships")
        authors = [str(obj(a.get("author")).get("display_name") or "")[:200]
                   for a in (byline if isinstance(byline, list) else [])[:30] if isinstance(a, dict)]
        oa = obj(work.get("open_access"))
        records.append(dict(id=str(work.get("id") or "")[:150], doi=doi_value(str(work.get("doi") or "")),
                            title=str(work.get("title") or "")[:2000], authors=authors,
                            year=work.get("publication_year"), journal=str(source.get("display_name") or "")[:300],
                            cited_by_count=work.get("cited_by_count"), is_oa=oa.get("is_oa"),
                            is_retracted=work.get("is_retracted"), relevance_score=work.get("relevance_score")))
        if abstracts:
            records[-1]["abstract"] = reconstruct_abstract(work.get("abstract_inverted_index"))
    return records


def works_by_filter(condition, size, key, *, seed=False):
    fields = _WORK_FIELDS + (",referenced_works,ids" if seed else ",abstract_inverted_index")
    data = _works_request({"filter": condition, "per-page": size, "select": fields}, key)
    if seed:
        if len(data["results"]) != 1 or not isinstance(data["results"][0], dict):
            raise ValueError("OpenAlex 未能唯一定位种子论文")
        return data["results"][0]
    meta = data.get("meta") or {}
    return _work_records(data, size, True), meta.get("count")


EUTILS = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/"
_pubmed_lock = threading.Lock()
_last_pubmed = 0.0


def _pubmed_get(endpoint, params):
    """NCBI allows 3 requests/s without a key: keep calls >= 0.4 s apart."""
    global _last_pubmed
    with _pubmed_lock:
        delay = 0.4 - (time.monotonic() - _last_pubmed)
        if delay > 0:
            time.sleep(delay)
        _last_pubmed = time.monotonic()
        if endpoint == "efetch.fcgi":
            url = EUTILS + endpoint + "?" + urlencode(dict(params, tool="KYTDL", retmode="xml"))
            return metadata_bytes(url, "application/xml", 8_000_000)
        return get_json(EUTILS + endpoint + "?" + urlencode(dict(params, tool="KYTDL", retmode="json")))


def pubmed_abstracts(records):
    """One batch per result page, matched by PMID. Missing abstracts stay missing."""
    ids = {r["pmid"] for r in records}
    if not ids:
        return
    raw = _pubmed_get("efetch.fcgi", dict(db="pubmed", id=",".join(sorted(ids))))
    if b"<!ENTITY" in raw:
        raise ValueError("PubMed 摘要含不支持的 XML 声明")
    abstracts = {}
    for article in ElementTree.fromstring(raw).findall("PubmedArticle/MedlineCitation"):
        pmid = article.findtext("PMID")
        if pmid not in ids:
            continue
        parts = []
        for paragraph in article.findall("Article/Abstract/AbstractText"):
            label = paragraph.get("Label")
            text = "".join(paragraph.itertext()).strip()
            if text:
                parts.append((label + " " if label else "") + text)
        abstracts[pmid] = "\n".join(parts)[:30000]
    for record in records:
        record["abstract"] = abstracts.get(record["pmid"], "")


def search_pubmed(query, cursor="*", year_from=None, year_to=None, open_access=False, page_size=50):
    """PubMed (NCBI E-utilities, free, no key). The query is passed unchanged, so PubMed syntax works as on the website
    (MeSH terms, [tiab]/[au]/[ta] tags, AND/OR/NOT); results are in PubMed's relevance order. The reply carries PubMed's own
    query translation so the caller can check how the terms were mapped. cursor is the next record offset ("*" = first page)."""
    if not isinstance(query, str) or not query.strip() or len(query) > 2000:
        raise ValueError("检索词为空或超过 2000 字")
    if cursor in (None, "", "*"):
        start = 0
    elif isinstance(cursor, str) and cursor.isdigit() and int(cursor) <= 9998:
        start = int(cursor)
    else:
        raise ValueError("PubMed 翻页游标须为记录序号（来自 next_cursor）")
    if isinstance(page_size, bool) or not isinstance(page_size, int) or not 1 <= page_size <= 100:
        raise ValueError("每页数量须为 1 至 100")
    if not isinstance(open_access, bool):
        raise ValueError("开放获取筛选参数无效")
    for value in (year_from, year_to):
        if value not in (None, "") and (isinstance(value, bool) or not str(value).isdigit() or not 1800 <= int(value) <= 2100):
            raise ValueError("年份须为 1800 至 2100")
    if year_from and year_to and int(year_from) > int(year_to):
        raise ValueError("起始年份不能晚于结束年份")
    term = query.strip() + (" AND free full text[sb]" if open_access else "")
    params = dict(db="pubmed", term=term, retmax=page_size, retstart=start, sort="relevance")
    if year_from or year_to:
        params.update(datetype="pdat", mindate=str(year_from or 1800), maxdate=str(year_to or 2100))
    try:
        found = (_pubmed_get("esearch.fcgi", params) or {}).get("esearchresult") or {}
        ids = [i for i in found.get("idlist") or [] if str(i).isdigit()][:page_size]
        summary = (_pubmed_get("esummary.fcgi", dict(db="pubmed", id=",".join(ids))) or {}).get("result") or {} if ids else {}
    except HTTPError as exc:
        if exc.code == 429:
            raise ValueError("PubMed 达到请求频率限制，请稍后重试") from None
        raise ValueError("PubMed 检索失败（HTTP %s）" % exc.code) from None
    except Exception:
        raise ValueError("PubMed 检索失败，可能是网络或服务暂时不可用，请稍后重试") from None
    if found.get("ERROR") or found.get("errorlist", {}).get("phrasesnotfound") and not ids:
        raise ValueError("PubMed 无法解析该检索式：" + str(found.get("ERROR") or found.get("errorlist"))[:200])
    records = []
    for pmid in ids:
        doc = summary.get(pmid) or {}
        if not isinstance(doc, dict):
            continue
        idmap = {str(a.get("idtype")): str(a.get("value") or "") for a in doc.get("articleids") or [] if isinstance(a, dict)}
        year = str(doc.get("pubdate") or "")[:4]
        types = [str(t) for t in doc.get("pubtype") or []]
        records.append(dict(id="PMID:" + pmid, pmid=pmid, doi=doi_value(idmap.get("doi", "")), pmcid=idmap.get("pmc", ""),
                            title=str(doc.get("title") or "")[:2000].rstrip("."), authors=[str(a.get("name") or "")[:200] for a in (doc.get("authors") or [])[:30] if isinstance(a, dict)],
                            year=int(year) if year.isdigit() else None, journal=str(doc.get("fulljournalname") or doc.get("source") or "")[:300],
                            is_oa=True if idmap.get("pmc") else None, is_retracted="Retracted Publication" in types,
                            publication_types=types[:8]))
    total = int(found.get("count") or 0) if str(found.get("count") or "0").isdigit() else None
    following = start + len(ids)
    return dict(records=records, total=total, next_cursor=str(following) if total and following < min(total, 9999) else None,
                query_translation=str(found.get("querytranslation") or "")[:2000], mode="pubmed", source="PubMed",
                key_configured=False, paging_requires_api_key=False,
                usage_note="PubMed 免费、无需 Key；请核对 query_translation 是否符合检索意图。is_oa 仅表示有 PMC 全文（可能有延迟开放）。")
