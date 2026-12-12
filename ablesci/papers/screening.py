"""Reproducible literature searches, ASReview-compatible labels and transparent keyword triage."""
import csv
import io
import json
import uuid
from collections import Counter

from ablesci.flow.core import doi_value, normalize, now
from ablesci.papers import asreview_rank, local_library
from ablesci.papers.paste_parser import split_authors
from ablesci.papers.research_store import alternatives, expression, tokens, save_files
from ablesci.website.reference_check import title_agrees


def discover(body, fetch, *, page_state=None):
    source = body.get("source", "both")
    sources = ["openalex", "pubmed"] if source == "both" else [source]
    pages, size = body.get("pages", 1), body.get("page_size", 25)
    if source not in ("both", "openalex", "pubmed") or type(pages) is not int or not 1 <= pages <= 5:
        raise ValueError("检索来源或页数无效，每次可查 1 至 5 页")
    if type(size) is not int or not 1 <= size <= 50:
        raise ValueError("每页须为 1 至 50 条")
    if not isinstance(body.get("query"), str) or not body["query"].strip():
        raise ValueError("检索词不能为空")
    records, history, warnings = [], [], []
    for provider in sources:
        cursor = page_state["cursor"] if page_state is not None else "*"
        for _ in range(pages):
            try:
                result = fetch(dict(body, source=provider, cursor=cursor, page_size=size))
            except ValueError as exc:
                warnings.append(provider + " " + str(exc)[:250])
                if page_state is not None:
                    page_state["incomplete"] = True
                break
            rows = result["records"]
            history.append(dict(source=provider, count=len(rows), total=result.get("total"),
                                query_translation=result.get("query_translation"), more=bool(result.get("next_cursor"))))
            if result.get("abstract_warning"):
                warnings.append(result["abstract_warning"])
            records.extend(dict(r, source=provider) for r in rows)
            following = result.get("next_cursor")
            more = bool(following and rows and following != cursor)
            if page_state is not None:
                page_state["seen"] = page_state.get("seen", 0) + len(rows)
                total = result.get("total")
                if isinstance(total, int) and page_state["seen"] >= total:
                    more = False
                elif (following and following == cursor) or (isinstance(total, int) and not more and page_state["seen"] < total):
                    warnings.append(provider + " 未返回有效的下一页，请检查检索上限或缩小范围")
                    page_state["incomplete"] = True
                    break
                page_state.update(cursor=following if more else cursor, incomplete=more)
            if not more:
                break
            cursor = following
    if not history:
        raise ValueError(" / ".join(warnings) or "文献检索失败")
    return records, dict(history=history, warnings=warnings, retrieved=now(),
                         **{k: body.get(k) for k in ("query", "source", "year_from", "year_to", "open_access", "pages", "page_size")})


def from_csv(text, use_labels):
    if not isinstance(text, str) or len(text) > 8_000_000:
        raise ValueError("请提供不超过 800 万字符的 CSV")
    rows = []
    reader = csv.DictReader(io.StringIO(text.lstrip("\ufeff"), newline=""))
    for number, raw in enumerate(reader, 2):
        row = {k.lower().strip(): (v or "").strip() for k, v in raw.items() if k}
        if not any(row.values()):
            continue
        title = row.get("title") or row.get("primary_title") or row.get("标题") or ""
        abstract = row.get("abstract") or row.get("abstract note") or row.get("摘要") or ""
        doi = doi_value(row.get("doi", ""))
        if not (title or abstract or doi):
            raise ValueError(f"第 {number} 行缺少题名、摘要或 DOI")
        label = next((row[k] for k in ("asreview_label", "included", "label", "final_included", "label_included", "included_label",
                                       "included_final", "included_flag", "include") if row.get(k)), "") if use_labels else ""
        if label in ("1.0", "0.0"):
            label = label[0]
        if label not in ("0", "1", ""):
            raise ValueError(f"第 {number} 行需要 0、1 或空白标签")
        rows.append(dict(source="csv", id=str(number), doi=doi, title=title[:2000], abstract=abstract[:30000],
                         authors=split_authors(row.get("authors") or row.get("author") or row.get("作者") or ""),
                         year=row.get("year") or row.get("年份") or "", journal=row.get("journal") or row.get("期刊") or "",
                         is_retracted=row.get("is_retracted", "").lower() in ("1", "true", "yes"),
                         imported_label={"1": "include", "0": "exclude"}.get(label)))
        if len(rows) > 2000:
            raise ValueError("一次最多导入 2000 条筛选记录")
    if not rows:
        raise ValueError("没有可供筛选的记录")
    return rows


def _identity(source, row):
    provider, sid = source["source"], str(source.get("id") or "")
    if provider == "csv":
        # CSV line numbers are scoped to a file. Do not use them as external IDs.
        return ("csv", normalize(row["title"]), tuple(row.get("authors") or ()), str(row.get("year") or ""),
                row["abstract"]) if not row["doi"] else None
    if provider == "openalex":
        sid = sid.rstrip("/").split("/")[-1].upper()
    if provider == "pubmed":
        sid = sid.removeprefix("PMID:") or row.get("pmid")
    return (provider, sid) if sid else None


def deduplicate(rows, existing=None, matched=None):
    """Append without renumbering any saved decisions, even on conflicts or repeated citation paths."""
    records = existing if existing is not None else []
    dois, ids, titles = {}, {}, {}

    def remember(row):
        if row["doi"]:
            dois.setdefault(row["doi"], {})[row["number"]] = row
        for source in row["sources"]:
            key = _identity(source, row)
            if key:
                ids.setdefault(key, {})[row["number"]] = row
        title = normalize(row["title"])
        if title:
            titles.setdefault(title, row)

    for row in records:
        remember(row)
    for original in rows:
        row = dict(original)
        row["doi"] = doi_value(row.get("doi") or "")
        row["title"] = row.get("title") or ""
        row["abstract"] = row.get("abstract") or ""
        source = dict(source=row["source"], id=row.get("id", ""))
        if row.get("filename"):
            source["filename"] = row["filename"]
        row["sources"] = [source]
        row["abstract_source"] = row["source"] if row["abstract"] else None
        related = {**ids.get(_identity(source, row), {}), **dois.get(row["doi"], {})}
        same = next((r for r in related.values()
                     if (not r["doi"] or not row["doi"] or r["doi"] == row["doi"])
                     and (not r["title"] or not row["title"] or r["title"] == row["title"]
                          or title_agrees(row["title"], r["title"]))), None)
        if same:
            if source not in same["sources"]:
                same["sources"].append(source)
            for k in ("doi", "title", "year", "journal", "authors", "pmid"):
                if not same.get(k) and row.get(k):
                    same[k] = row[k]
            if not same["abstract"] and row["abstract"]:
                same.update(abstract=row["abstract"], abstract_source=row["source"])
            if row.get("is_retracted"):
                same["is_retracted"] = True
            if row.get("imported_label") and same.get("imported_label") not in (None, row["imported_label"]):
                same.update(label_conflict=True, imported_label=None)
            elif row.get("imported_label") and not same.get("label_conflict"):
                same["imported_label"] = row["imported_label"]
            for path in row.get("citation_paths", []):
                if path not in same.setdefault("citation_paths", []):
                    same["citation_paths"].append(path)
            row = same
        else:
            row["number"] = len(records) + 1
            for other in related.values():
                other["doi_conflict"] = row["doi_conflict"] = True
            other = titles.get(normalize(row["title"]))
            if other:
                row["possible_duplicate"] = other["number"]
                other["possible_duplicate"] = row["number"]
            records.append(row)
        remember(row)
        if matched is not None:
            matched.append(row["number"])
    return records


def inventory(store, records, meta):
    refs = [dict(doi=r["doi"], title=r["title"], authors=r.get("authors", []), year=r.get("year")) for r in records]
    try:
        for record, match in zip(records, local_library.match_many(store.root, refs)):
            record["in_local_library"] = bool(match)
    except (OSError, ValueError):
        meta.setdefault("warnings", []).append("本地库存未能核实")


def create(db, store, rows, meta, name):
    records = deduplicate(rows)
    inventory(store, records, meta)
    meta.update(raw_count=len(rows), unique_count=len(records))
    rid = uuid.uuid4().hex[:12]
    stamp = now()
    db.execute("INSERT INTO reviews VALUES (?,?,?,?,?)",
               (rid, stamp, str(name or meta.get("query") or "筛选清单")[:160], json.dumps(meta, ensure_ascii=False),
                json.dumps(records, ensure_ascii=False)))
    db.executemany("INSERT INTO decisions VALUES (?,?,?,?,?)",
                   [(rid, r["number"], r["imported_label"], "从筛选表导入", stamp)
                    for r in records if r.get("imported_label")])
    return rid


def load(db, rid):
    saved = db.execute("SELECT * FROM reviews WHERE id=?", (rid,)).fetchone()
    if not saved:
        raise ValueError("未找到当前账户的筛选清单")
    records = json.loads(saved["records"])
    for row in records:
        row.update(label="undecided", reason="")
    for d in db.execute("SELECT * FROM decisions WHERE review=? ORDER BY rowid", (rid,)):
        records[d["number"] - 1].update(label=d["label"], reason=d["reason"], labeled_at=d["updated"])
    return dict(review_id=rid, created=saved["created"], name=saved["name"], search=json.loads(saved["metadata"]), records=records)


def decide(db, rid, body):
    review = load(db, rid)
    ids, label, reason = body.get("ids"), body.get("label"), body.get("reason", "")
    if not isinstance(ids, list) or not ids or any(type(i) is not int or not 1 <= i <= len(review["records"]) for i in ids):
        raise ValueError("请指定清单中有效的记录序号")
    if label not in ("include", "exclude", "undecided") or not isinstance(reason, str) or not reason.strip():
        raise ValueError("请选择纳入、排除或待定，并提供判断理由")
    with db:
        db.executemany("INSERT INTO decisions VALUES (?,?,?,?,?)",
                       [(rid, i, label, reason.strip()[:1000], now()) for i in dict.fromkeys(ids)])


def criteria(groups):
    if not isinstance(groups, list) or len(groups) > 30:
        raise ValueError("筛选条件最多 30 组")
    rules = []
    for group in groups:
        if not isinstance(group, str) or len(group) > 300 or not all(normalize(s) for s in alternatives(group)):
            raise ValueError("每组须为非空短语，同义词用 OR 分隔")
        rules.append((group, [" " + tokens(s) + " " for s in alternatives(group)]))
    return rules


def _active_order(records):
    """Use ASReview's own local classifiers. Its output is an ordering, never a decision."""
    labeled = [i for i, r in enumerate(records) if r["label"] != "undecided"]
    unknown = [i for i, r in enumerate(records) if r["label"] == "undecided"]
    y = [int(records[i]["label"] == "include") for i in labeled]
    if len(set(y)) != 2 or not unknown:
        raise ValueError("ASReview 排序需要至少一条已纳入、一条已排除和一条待定记录")
    features = [{k: tokens(r[k]) for k in ("title", "abstract")} for r in records]
    order = asreview_rank.rank(features, labeled, y, unknown)
    for rank, pos in enumerate(order, 1):
        records[unknown[pos]]["asreview_rank"] = rank
    records.sort(key=lambda r: (r.get("asreview_rank", len(unknown) + 1), r["number"]))
    return dict(engine="ASReview", model="TF-IDF / NaiveBayes / Max", labeled=len(labeled), ranked=len(unknown))


def screen(db, rid, body):
    review = load(db, rid)
    records = review["records"]
    saved = review["search"].get("rules", {}) if not body.get("reset") else {}
    rules = {key: body.get(key, saved.get(key, default)) for key, default in (("rank", ""), ("include", []), ("exclude", []))}
    query = rules["rank"]
    include, exclude = criteria(rules["include"]), criteria(rules["exclude"])
    scores = {}
    if query:
        db.execute("CREATE VIRTUAL TABLE temp.candidates USING fts5(title, abstract)")
        db.executemany("INSERT INTO candidates(rowid,title,abstract) VALUES(?,?,?)",
                       [(r["number"], tokens(r["title"]), tokens(r["abstract"])) for r in records])
        scores = dict(db.execute("SELECT rowid, bm25(candidates,4,1) FROM candidates WHERE candidates MATCH ?",
                                 (expression(query, any_term=True),)))
        db.execute("DROP TABLE temp.candidates")
    for r in records:
        text = " " + tokens(r["title"] + " " + r["abstract"]) + " "
        missing = [name for name, words in include if not any(w in text for w in words)]
        objections = [name for name, words in exclude if any(w in text for w in words)]
        flags = [k for k in ("is_retracted", "doi_conflict", "possible_duplicate", "label_conflict") if r.get(k)]
        if not r["abstract"]:
            flags.append("no_abstract")
        suggestion = "review"
        if not flags:
            if objections:
                suggestion = "exclude_candidate"
            elif not missing and (include or r["number"] in scores):
                suggestion = "priority"
        r.update(suggestion=suggestion, flags=flags, missing=missing, exclude_hits=objections,
                 include_hits=[g for g, _ in include if g not in missing], bm25=scores.get(r["number"]))
    order = {"priority": 0, "review": 1, "exclude_candidate": 2}
    records.sort(key=lambda r: (order[r["suggestion"]], r["bm25"] is None, r["bm25"] or 0, r["number"]))
    if body.get("asreview") is True:
        review["ranking"] = _active_order(records)
    if rules != review["search"].get("rules"):
        review["search"]["rules"] = rules
        db.execute("UPDATE reviews SET metadata=? WHERE id=?", (json.dumps(review["search"], ensure_ascii=False), rid))
    review.update(labels=dict(Counter(r["label"] for r in records)), suggestions=dict(Counter(r["suggestion"] for r in records)), rules=rules)
    return review


def export(db, folder, rid, body):
    review = screen(db, rid, body)
    review["discovery_history"] = history(db, rid)
    review["decision_history"] = [dict(d) for d in db.execute("SELECT * FROM decisions WHERE review=? ORDER BY rowid", (rid,))]
    fields = ("number", "title", "abstract", "authors", "year", "journal", "doi", "included", "reason", "is_retracted",
              "flags", "sources", "suggestion", "include_hits", "exclude_hits", "missing", "asreview_rank", "citation_paths")
    rows = []
    for r in review["records"]:
        item = dict(r, included={"include": 1, "exclude": 0}.get(r["label"], ""),
                    citation_paths=json.dumps(r.get("citation_paths", []), ensure_ascii=False),
                    sources="; ".join(s["source"] + "/" + str(s["id"]) for s in r["sources"]))
        for k in ("authors", "flags", "include_hits", "exclude_hits", "missing"):
            item[k] = "; ".join(item.get(k) or [])
        rows.append(item)
    return dict(review_id=rid, total=len(rows), labels=review["labels"], **save_files(folder, "screening", review, fields, rows))


def history(db, rid):
    return [json.loads(row[0]) for row in db.execute("SELECT detail FROM discoveries WHERE review=? ORDER BY rowid", (rid,))]
