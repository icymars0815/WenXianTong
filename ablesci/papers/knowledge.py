"""A page-addressable local full-text index over verified library or task files."""
import base64
import hashlib
import json
import re
import uuid
from pathlib import Path

import pymupdf

from ablesci.flow import tasks
from ablesci.flow.core import doi_value, now
from ablesci.papers import local_library, page_analysis, pdf_review
from ablesci.papers.research_store import alternatives, expression, tokens, save_files


def _checksum(text):
    return hashlib.sha256(text.encode()).hexdigest()


def _source(store, doc):
    root = store.root.resolve()
    path = root / doc["source"]
    if (path.resolve() != path or not path.is_relative_to(root) or path.suffix.lower() != ".pdf"
            or path.relative_to(root).parts[0] not in ("oa", "downloads", "literature")):
        raise ValueError("来源不在受支持的文献目录")
    if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != doc["digest"]:
        raise ValueError("原 PDF 缺失或已变化，请重新核验并更新索引")
    return path


def _candidates(store, active, task_id, doi, pending):
    if task_id:
        data = store.snapshot()
        report = tasks.report(store, data, tasks.get(data, active, task_id))
        for row in report["papers"]:
            if row["status"] == "done":
                yield row
            else:
                pending.append({k: row[k] for k in ("number", "doi", "status", "reason")})
        return
    for row in local_library.rows(store.root):
        if doi and row["doi"] != doi:
            continue
        path = local_library.resolve_pdf(store.root, row)
        yield dict(row, path=str(path) if path else "")


def _convert(store, doc, path):
    check = pdf_review.inspect_pages(path, doc["digest"])
    if check["flags"]:
        raise ValueError("待复核 " + ", ".join(check["flags"]))
    exported = pdf_review.export_review(path, store.root, "kb-" + doc["digest"][:20],
                                        expected_sha256=doc["digest"], full_document=True)
    manifest, chunks = pdf_review.verified_chunks(Path(exported["path"]), path)
    if manifest["source_sha256"] != doc["digest"]:
        raise ValueError("来源文件校验不符")
    pages = {}
    # verified_chunks places each page's sorted variant first, falling back to the original.
    for chunk in chunks:
        pages.setdefault(chunk["page"], chunk["text"])
    if set(pages) != set(range(1, check["pages"] + 1)):
        raise ValueError("页码记录不完整")
    return pages, exported["warnings"]


def index(db, store, active, body):
    task_id = body.get("task")
    doi = doi_value(body.get("doi", ""))
    if sum(bool(v) for v in (task_id, doi, body.get("library") is True)) != 1:
        raise ValueError("请用 --task、--doi 或 --library 指定一种索引范围")
    scope = task_id or "library"
    found, skipped, pending, seen = [], [], [], {}
    for row in _candidates(store, active, task_id, doi, pending):
        digest = row["sha256"]
        try:
            if digest in seen:
                if seen[digest] != row["doi"]:
                    raise ValueError("同一文件关联了不同 DOI，需核对")
                continue
            if not row["path"] or not re.fullmatch("[a-f0-9]{64}", digest):
                raise ValueError("缺少可核对的来源文件")
            rel = Path(row["path"]).relative_to(store.root.resolve())
            doc = dict(digest=digest, doi=row["doi"], title=row["title"], source=str(rel), version=row.get("version") or "")
            path = _source(store, doc)
            prior = db.execute("SELECT * FROM documents WHERE digest=?", (digest,)).fetchone()
            if prior and prior["doi"] != doc["doi"]:
                raise ValueError("同一文件关联了不同 DOI，需核对")
            reuse = prior is not None and not body.get("rebuild")
            if reuse:
                count, warnings = prior["pages"], json.loads(prior["warnings"])
            else:
                pages, warnings = _convert(store, doc, path)
                count = len(pages)
            with db:
                if not reuse:
                    if prior:
                        db.execute("DELETE FROM passages WHERE digest=?", (digest,))
                    db.executemany("INSERT INTO passages(digest,page,original,checksum,body) VALUES (?,?,?,?,?)",
                                   [(digest, n, text, _checksum(text), tokens(text)) for n, text in pages.items()])
                db.execute("INSERT OR REPLACE INTO documents VALUES(?,?,?,?,?,?,?,?)",
                           (digest, doc["doi"], doc["title"], doc["source"], count, json.dumps(warnings), doc["version"], now()))
                db.execute("INSERT OR IGNORE INTO collections VALUES(?,?)", (scope, digest))
            found.append(dict(sha256=digest, doi=doc["doi"], title=doc["title"], pages=count,
                              warnings=warnings, reused=reuse))
            seen[digest] = doc["doi"]
        except (ValueError, RuntimeError, OSError) as exc:
            skipped.append(dict(doi=row.get("doi"), reason=str(exc)[:200]))
    if task_id or not doi:
        previous = db.execute("SELECT digest FROM collections WHERE name=?", (scope,)).fetchall()
        db.executemany("DELETE FROM collections WHERE name=? AND digest=?",
                       [(scope, r[0]) for r in previous if r[0] not in seen])
    if doi and not found and not skipped:
        raise ValueError("本地库未收录此 DOI 的已核验文件")
    result = dict(collection=scope, indexed=len(found), reused=sum(p["reused"] for p in found),
                  papers=found, skipped=skipped, not_indexed=pending)
    if body.get("ocr"):
        result["ocr"] = []
        for paper in found:
            report = analyze(db, store, None, dict(action="ocr", target=paper["sha256"], rebuild=body.get("rebuild")))
            result["ocr"].append(dict(sha256=paper["sha256"], processed=len(report["pages"]),
                                      reused=sum(bool(p.get("reused")) for p in report["pages"])))
            skipped.extend(report["skipped"])
    return result


def _doc(db, target):
    if not isinstance(target, str) or not target.strip():
        raise ValueError("请指定 DOI 或 SHA-256")
    if re.fullmatch("[a-fA-F0-9]{12,64}", target):
        rows = db.execute("SELECT * FROM documents WHERE digest LIKE ?", (target.lower() + "%",)).fetchall()
    elif doi_value(target):
        rows = db.execute("SELECT * FROM documents WHERE doi=?", (doi_value(target),)).fetchall()
    else:
        raise ValueError("请指定有效 DOI 或至少 12 位文件摘要")
    if not rows:
        raise ValueError("知识库未收录，请先执行 kytdl research index")
    if len(rows) != 1:
        raise ValueError("找到多个版本，请使用 research docs 中对应的文件摘要")
    return rows[0]


def _reference(doc):
    return dict(sha256=doc["digest"], doi=doc["doi"], title=doc["title"], version=doc["version"],
                pages=doc["pages"], warnings=json.loads(doc["warnings"]))


def _docs(db, task_id=None):
    if task_id:
        return db.execute("SELECT d.* FROM documents d JOIN collections c ON c.digest=d.digest WHERE c.name=? ORDER BY d.doi",
                          (task_id,)).fetchall()
    return db.execute("SELECT * FROM documents ORDER BY doi, digest").fetchall()


def catalog(db, store, task_id):
    documents = []
    for d in _docs(db, task_id):
        item = _reference(d)
        try:
            _source(store, d)
            item.update(available=True)
        except (OSError, ValueError) as exc:
            item.update(available=False, reason=str(exc))
        documents.append(item)
    return dict(documents=documents, count=len(documents))


def _text(row):
    if row is None or _checksum(row["original"]) != row["checksum"]:
        raise ValueError("页文本缺失或校验失败，请用 research index --rebuild 重建")
    return row["original"]


def _span(doc, page, text, begin, end, origin="pdf"):
    return dict(doi=doc["doi"], title=doc["title"], sha256=doc["digest"], version=doc["version"],
                origin=origin, needs_verification=origin == "rapidocr",
                page=page, start=begin, end=end, quote=text[begin:end],
                read=f"kytdl research read {doc['digest']} --pages {page} --image --json")


def _passages(db, doc):
    return db.execute("SELECT page,original,checksum FROM passages WHERE digest=? ORDER BY page", (doc["digest"],))


def _tables(page):
    # Recent PyMuPDF builds print a one-time package suggestion to stdout, breaking JSON consumers.
    if hasattr(pymupdf, "no_recommend_layout"):
        pymupdf.no_recommend_layout()
    return [dict(bbox=list(t.bbox), rows=t.extract(), header=list(t.header.names),
                 external_header=t.header.external, needs_verification=True) for t in page.find_tables().tables]


def _pdf(path, digest):
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError("PDF 在读取时变化，请重新核对")
    return pymupdf.open(stream=raw, filetype="pdf")


def _preview(body):
    try:
        raw = base64.b64decode(body["pdf_base64"], validate=True)
        if len(raw) > 26_000_000 or b"%PDF-" not in raw[:1024]:
            raise ValueError
        pdf = pymupdf.open(stream=raw, filetype="pdf")
    except (ValueError, TypeError, RuntimeError, pymupdf.FileDataError):
        raise ValueError("预览文件需要是有效的 PDF，最大 26 MB") from None
    with pdf:
        if not pdf.is_pdf or pdf.needs_pass or not 1 <= len(pdf) <= 1000:
            raise ValueError("预览 PDF 不可读、已加密或超过 1000 页")
        doc = dict(digest=hashlib.sha256(raw).hexdigest(), doi="")
        native = {page.number + 1: page.get_text(sort=True) for page in pdf}
        return doc, page_analysis.analyze(None, doc, pdf, native, body)


def analyze(db, store, folder, body):
    preview = "pdf_base64" in body
    if sum([bool(body.get("task")), bool(body.get("target")), preview]) != 1:
        raise ValueError("请指定一篇已索引文献、任务或本地 PDF")
    depth = body.get("header_rows", 1)
    if type(depth) is not int or not 1 <= depth <= 6:
        raise ValueError("表头行数须为 1 至 6")
    if body.get("task") and (body.get("pages") or body["action"] == "tables"):
        raise ValueError("指定页码或提取表格时请只选一篇文献")
    if preview:
        doc, pages = _preview(body)
        docs = []
    else:
        docs = _docs(db, body["task"]) if body.get("task") else [_doc(db, body.get("target"))]
        if not docs:
            raise ValueError("所选范围没有已索引的全文，请先执行 research index")
        pages = []
    for doc in docs:
        path = _source(store, doc)
        native = {p["page"]: _text(p) for p in _passages(db, doc)}
        if len(native) != doc["pages"]:
            raise ValueError("页文本不完整，请重建索引")
        with _pdf(path, doc["digest"]) as pdf:
            analyzed = page_analysis.analyze(db, doc, pdf, native, body)
        _source(store, doc)
        pages.extend(analyzed)
    skipped = []
    for p in pages:
        reason = p.get("error") or p.get("table_error") or p.get("warning")
        if reason:
            skipped.append(dict(sha256=p["sha256"], page=p["page"], reason=reason))
    response = dict(pages=pages, skipped=skipped, documents=len(docs) or 1, needs_verification=True,
                    preview_only=preview, identity_verified=not preview)
    if preview:
        response.update(filename=body.get("filename", ""), sha256=doc["digest"])
    if body["action"] == "tables":
        tables = page_analysis.summarize(pages, depth, body.get("join"))
        response.update(sha256=doc["digest"], doi=doc["doi"], tables=tables)
    if body.get("save"):
        response.update(page_analysis.export(folder, response))
    return response


def read(db, store, folder, body):
    doc = _doc(db, body.get("target"))
    path = _source(store, doc)
    requested = body.get("pages")
    if requested is not None and (not isinstance(requested, list) or not requested or
                                  any(type(p) is not int or not 1 <= p <= doc["pages"] for p in requested)):
        raise ValueError(f"页码超出范围，全文共 {doc['pages']} 页")
    pages = set(requested or range(1, doc["pages"] + 1))
    if body.get("image") and len(pages) > 10:
        raise ValueError("一次最多渲染 10 页，请用 --pages 选择页码")
    content = []
    for p in _passages(db, doc):
        if p["page"] not in pages:
            continue
        item = dict(page=p["page"], text=_text(p), origin="pdf")
        extra = page_analysis.cached(db, doc["digest"], p["page"], p["checksum"])
        if extra and "lines" in extra:
            item.update(ocr_text=extra["text"], ocr_lines=extra["lines"], needs_verification=True,
                        ocr_geometry={k: extra[k] for k in ("pixel_width", "pixel_height", "coordinates", "scale")})
            if extra["text"] and len("".join(item["text"].split())) < 50:
                item.update(native_text=item["text"], text=extra["text"], origin="rapidocr")
        if body.get("tables") and extra and extra["tables"]:
            item["tables"] = extra["tables"]
        content.append(item)
    if len(content) != len(pages):
        raise ValueError("页面不全，请重建索引")
    output = dict(document=_reference(doc), pages=content, source=str(path), evidence_only=True)
    if body.get("image") or body.get("save"):
        out = folder / ("reading-" + uuid.uuid4().hex[:12])
        out.mkdir()
        if body.get("save"):
            md = out / "fulltext.md"
            md.write_text(f"# {doc['title']}\n\nDOI {doc['doi']}\n\nSHA-256 {doc['digest']}\n\n"
                          + "\n\n".join(f"## Page {p['page']}\n\n{p.get('native_text', p['text'])}"
                                       + ("\n\n### OCR 候选文字，须核对原图\n\n" + p["ocr_text"] if p.get("ocr_text") else "")
                                       for p in content), encoding="utf-8")
            output["markdown_path"] = str(md)
    if body.get("image") or body.get("tables"):
        with _pdf(path, doc["digest"]) as pdf:
            for item in content:
                page = pdf[item["page"] - 1]
                if body.get("image"):
                    image = out / f"page-{item['page']}.png"
                    scale = min(2, 1800 / max(page.rect.width, page.rect.height, 1))
                    page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False).save(image)
                    item["image"] = str(image)
                if body.get("tables") and "tables" not in item:
                    try:
                        item["tables"] = _tables(page)
                    except Exception:
                        item["table_error"] = "未能解析表格，请查看原图"
    if body.get("tables") and body.get("save"):
        tables_file = out / "tables.json"
        tables_file.write_text(json.dumps(dict(document=output["document"], pages=[
            {k: v for k, v in p.items() if k in ("page", "tables", "table_error")} for p in content
        ]), ensure_ascii=False, indent=2), encoding="utf-8")
        output["tables_path"] = str(tables_file)
    return output


def _coverage(docs):
    if not docs:
        raise ValueError("所选范围没有已索引的全文，请先执行 research index")
    warnings = [dict(sha256=d["digest"], doi=d["doi"], warnings=json.loads(d["warnings"]))
                for d in docs if d["warnings"] != "[]"]
    return dict(indexed=len(docs), indexed_pages=sum(d["pages"] for d in docs), text_warnings=warnings)


def find(db, store, body):
    query, limit = body.get("query"), body.get("limit", 10)
    match = expression(query, exact=body.get("exact"), any_term=body.get("any"))
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("结果条数须为 1 至 100")
    task = body.get("task")
    coverage = _coverage(_docs(db, task))
    sql = ("SELECT d.*,p.page,p.original,p.checksum,'pdf' AS origin,bm25(passages) AS score FROM passages p "
           "JOIN documents d ON d.digest=p.digest WHERE passages MATCH ? ")
    params = [match]
    if task:
        sql += "AND d.digest IN (SELECT digest FROM collections WHERE name=?) "
        params.append(task)
    sql += " UNION ALL " + sql.replace("passages", "ocr_passages").replace("'pdf'", "'rapidocr'")
    sql += " ORDER BY score,doi,page"
    params *= 2
    verified, stale, evidence = set(), {}, []
    parts = re.findall(r"[^\W_]+", query)
    pattern = (r"[\W_]+".join(re.escape(t) for t in parts) if body.get("exact")
               else "|".join(re.escape(t) for t in sorted(parts, key=len, reverse=True)))
    anchor = re.compile(pattern, re.I) if parts else None
    for row in db.execute(sql, params):
        digest = row["digest"]
        if digest in stale:
            continue
        try:
            if digest not in verified:
                _source(store, row)
                verified.add(digest)
            text = _text(row)
        except (OSError, ValueError) as exc:
            stale[digest] = str(exc)
            continue
        location = anchor.search(text) if anchor else None
        start = max(0, location.start() - 150) if location else 0
        evidence.append(dict(_span(row, row["page"], text, start, min(start + 480, len(text)), row["origin"]),
                             bm25=row["score"]))
        if len(evidence) == limit:
            break
    return dict(query=query, matches=evidence, stale=stale, coverage=coverage, evidence_only=True)


def _table_evidence(db, doc, path, patterns, limit, depth):
    """Return individual cells with their original header, row, table coordinates and physical page."""
    results, errors = [], []
    remaining = dict.fromkeys(patterns, limit)
    with _pdf(path, doc["digest"]) as pdf:
        for page in pdf:
            if not any(remaining.values()):
                break
            prior = page_analysis.cached(db, doc["digest"], page.number + 1)
            try:
                tables = (prior and prior["tables"]) or _tables(page)
            except Exception:
                errors.append(dict(sha256=doc["digest"], page=page.number + 1, reason="表格解析失败，请回看原图"))
                continue
            for index, table in enumerate(tables, 1):
                names, skip = page_analysis.headers(table, depth)
                for field, pattern in patterns.items():
                    for col, name in enumerate(names):
                        if not remaining[field] or not name or not pattern.search(name):
                            continue
                        for n, row in enumerate(table["rows"], 1):
                            if n <= skip:
                                continue
                            if col >= len(row) or not row[col]:
                                continue
                            results.append(dict(doi=doc["doi"], title=doc["title"], sha256=doc["digest"], version=doc["version"],
                                                page=page.number + 1, field=field, status="table_candidate", matched=name,
                                                value=row[col], table=index, row=n, column=col + 1, bbox=table["bbox"],
                                                headers=names, cells=row, origin=table.get("origin", "pdf"),
                                                engine=table.get("engine", "pymupdf"), needs_verification=True,
                                                coordinates=table.get("coordinates", "pdf_points"), scale=table.get("scale", 1),
                                                cell_bbox=table["cell_boxes"][n-1][col] if "cell_boxes" in table else None,
                                                read=f"kytdl research read {doc['digest']} --pages {page.number + 1} --image --json"))
                            remaining[field] -= 1
                            if not remaining[field]:
                                break
    return results, errors


def extract(db, store, folder, body):
    depth = body.get("header_rows", 1)
    if type(depth) is not int or not 1 <= depth <= 6:
        raise ValueError("表头行数须为 1 至 6")
    fields = body.get("fields")
    if not isinstance(fields, dict) or not 1 <= len(fields) <= 30:
        raise ValueError('请提供 1 至 30 个字段，如 --field "剂量=dose OR mg/kg"')
    compiled = {}
    for key, value in fields.items():
        if (not key.strip() or len(key) > 80 or not isinstance(value, str) or len(value) > 300
                or not all(alternatives(value))):
            raise ValueError("提取字段名或关键词无效")
        terms = sorted(alternatives(value), key=len, reverse=True)
        compiled[key] = re.compile("|".join(r"\s+".join(map(re.escape, t.split())) for t in terms), re.I)
    if bool(body.get("task")) == bool(body.get("target")):
        raise ValueError("请指定文献或 --task")
    docs = _docs(db, body["task"]) if body.get("task") else [_doc(db, body.get("target"))]
    coverage = _coverage(docs)
    limit = body.get("limit", 3)
    if type(limit) is not int or not 1 <= limit <= 20:
        raise ValueError("每个字段的候选片段数限 1 至 20")
    hits, stale, errors = [], {}, []
    for doc in docs:
        try:
            path = _source(store, doc)
            found = {key: [] for key in compiled}
            for row in db.execute("SELECT page,original,checksum,'pdf' AS origin FROM passages WHERE digest=? "
                                  "UNION ALL SELECT page,original,checksum,'rapidocr' FROM ocr_passages WHERE digest=? "
                                  "ORDER BY page,origin", (doc["digest"], doc["digest"])):
                text = _text(row)
                for key, pattern in compiled.items():
                    if len(found[key]) == limit:
                        continue
                    for m in pattern.finditer(text):
                        start = max(m.start() - 160, 0)
                        end = min(m.end() + 240, len(text))
                        if (found[key] and found[key][-1]["page"] == row["page"]
                                and found[key][-1]["origin"] == row["origin"] and m.end() <= found[key][-1]["end"]):
                            continue
                        found[key].append(dict(_span(doc, row["page"], text, start, end, row["origin"]), status="candidate", field=key,
                                               matched=m.group(), match_start=m.start(), match_end=m.end()))
                        if len(found[key]) == limit:
                            break
            if body.get("tables"):
                cells, problems = _table_evidence(db, doc, path, compiled, limit, depth)
                errors.extend(problems)
                for cell in cells:
                    found[cell["field"]].append(cell)
            for key, items in found.items():
                hits.extend(items or [dict(_reference(doc), status="no_match", field=key)])
        except (OSError, ValueError) as exc:
            stale[doc["digest"]] = str(exc)
    response = dict(evidence=hits, fields=fields, stale=stale, coverage=coverage, table_errors=errors,
                    evidence_only=True, requires_review=True)
    if body.get("save"):
        response.update(save_files(folder, "evidence", response,
                                   ("doi", "title", "version", "field", "status", "matched", "page", "quote",
                                    "start", "end", "table", "row", "column", "value", "headers", "cells", "bbox",
                                    "origin", "needs_verification", "cell_bbox", "coordinates", "scale", "sha256", "read"), hits))
    return response


def add_note(db, store, body):
    doc = _doc(db, body.get("target"))
    _source(store, doc)
    page, quote = body.get("page"), body.get("quote")
    note, tag = body.get("note", ""), body.get("tag", "")
    if type(page) is not int or not 1 <= page <= doc["pages"]:
        raise ValueError("请指定有效的 PDF 页码")
    if not isinstance(quote, str) or not quote.strip() or len(quote) > 5000:
        raise ValueError("请提供不超过 5000 字符的原文")
    if not isinstance(note, str) or len(note) > 10000 or not isinstance(tag, str) or len(tag) > 120:
        raise ValueError("笔记或标签过长")
    ocr = body.get("ocr") is True
    source = "ocr_passages" if ocr else "passages"
    row = db.execute(f"SELECT * FROM {source} WHERE digest=? AND page=?", (doc["digest"], page)).fetchone()
    if ocr and not row:
        raise ValueError("此页没有 OCR 文字，请先识别并核对原图")
    text = _text(row)
    begin = body.get("start")
    if begin is None:
        begin = text.find(quote)
        if begin >= 0 and text.find(quote, begin + 1) >= 0:
            raise ValueError("同页出现多次，请提供 --start 字符位置")
    if type(begin) is not int or begin < 0 or text[begin:begin + len(quote)] != quote:
        raise ValueError("所给引文与指定页原文不一致，未保存")
    nid = uuid.uuid4().hex[:12]
    db.execute("INSERT INTO notes VALUES(?,?,?,?,?,?,?,?)", (nid, doc["digest"], page, begin, quote, note, tag, now()))
    if ocr:
        db.execute("INSERT INTO ocr_notes VALUES(?,?)", (nid, row["checksum"]))
    return dict(note_id=nid, tag=tag, **_span(doc, page, text, begin, begin + len(quote), "rapidocr" if ocr else "pdf"))


def notes(db, store, folder, body):
    if body.get("task") and body.get("target"):
        raise ValueError("请只指定一种笔记检索范围")
    docs = _docs(db, body.get("task")) if not body.get("target") else [_doc(db, body["target"])]
    selected = {d["digest"]: d for d in docs}
    verified, results, stale = set(), [], {}
    query = (body.get("query") or "").casefold()
    for row in db.execute("SELECT n.*,o.page_checksum FROM notes n LEFT JOIN ocr_notes o ON n.id=o.id ORDER BY n.created,n.rowid"):
        digest = row["digest"]
        if digest not in selected or digest in stale or (body.get("tag") and body["tag"] != row["tag"]):
            continue
        doc = selected[digest]
        if query and query not in "\n".join([row["tag"], row["quote"], row["note"], doc["title"]]).casefold():
            continue
        try:
            if digest not in verified:
                _source(store, doc)
                verified.add(digest)
            source = "ocr_passages" if row["page_checksum"] else "passages"
            text = _text(db.execute(f"SELECT * FROM {source} WHERE digest=? AND page=?", (digest, row["page"])).fetchone())
            if row["page_checksum"] and _checksum(text) != row["page_checksum"]:
                raise ValueError("OCR 结果已变化，请回看原图复核笔记")
            pos = row["begin"]
            if not text.startswith(row["quote"], pos):
                raise ValueError("页文本已变化，笔记需要复核")
            origin = "rapidocr" if row["page_checksum"] else "pdf"
            results.append(dict(_span(doc, row["page"], text, pos, pos + len(row["quote"]), origin),
                                note_id=row["id"], note=row["note"], tag=row["tag"], created=row["created"]))
        except (ValueError, OSError) as exc:
            stale[digest] = str(exc)
    response = dict(notes=results, stale=stale)
    if body.get("save"):
        response.update(save_files(folder, "notes", response,
                                   ("note_id", "doi", "title", "tag", "quote", "note", "page", "start", "end",
                                    "origin", "needs_verification", "sha256", "read", "created"), results))
    return response
