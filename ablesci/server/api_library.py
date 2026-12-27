"""Local library queries and explicit backfill of verified historical queue PDFs."""
from collections import Counter

from ablesci.papers import local_library
from ablesci.flow.core import retracted_dois


def public_row(root, row):
    path = local_library.resolve_pdf(root, row)
    return dict(row, pdf_absolute_path=str(path) if path is not None else None)


def route_library_find(c, h, body, path, origin):
    root = c.store.root
    terms = {key: body.get(key, "") for key in ("query", "doi", "title")}
    if any(not isinstance(term, str) or len(term) > 2000 for term in terms.values()):
        raise ValueError("检索词须为不超过 2000 字的文本")
    year, limit = body.get("year"), body.get("limit", 50)
    if year is not None and (type(year) is not int or not 1000 <= year <= 2999):
        raise ValueError("年份须为 1000 至 2999 的整数")
    if type(limit) is not int or not 1 <= limit <= 200:
        raise ValueError("结果数量须为 1 至 200 的整数")
    matches = local_library.find(root, **terms, year=year, limit=limit)
    warnings = retracted_dois(c.store.snapshot())
    records = [dict(public_row(root, row), retracted=row.get("doi") in warnings) for row in matches]
    return h.respond(200, dict(ok=True, found=bool(records), count=len(records), records=records))


def route_library_backfill(c, h, body, path, origin):
    apply = body.get("apply", False)
    if not isinstance(apply, bool):
        raise ValueError("回填 apply 参数须为布尔值")
    root = c.store.root
    indexed = {row["doi"]: row for row in local_library.rows(root)}
    items = [item for item in c.store.snapshot()["items"] if item.get("source") != "demo" and item.get("pdf")]
    records = []
    planned = {}
    for item in items:
        record = {key: item.get(key) for key in ("id", "doi", "title")}
        records.append(record)
        try:
            candidate = local_library.archive_row(root, item)
            if candidate is None:
                record.update(status="skipped", reason="文件或现有核验记录不满足入库条件")
                continue
            doi = candidate["doi"]
            existing = indexed.get(doi)
            file_status = local_library.file_status(root, existing) if existing else None
            if existing and existing["sha256"] != candidate["sha256"]:
                record.update(public_row(root, existing), status="conflict", file_status=file_status,
                              reason="同一 DOI 的历史文件与现有归档内容不同")
                continue
            if file_status == "available":
                record.update(public_row(root, existing), status="already_archived", file_status=file_status)
                continue
            if existing and file_status != "missing":
                record.update(public_row(root, existing), status="conflict", file_status=file_status,
                              reason="已有记录无法用该历史文件恢复")
                continue
            if not apply:
                if doi in planned:
                    prior_id, prior_digest = planned[doi]
                    if prior_digest == candidate["sha256"]:
                        record.update(status="duplicate_candidate", duplicate_of=prior_id)
                    else:
                        record.update(status="conflict", related_id=prior_id, reason="同一 DOI 有不同内容的历史文件")
                else:
                    planned[doi] = item["id"], candidate["sha256"]
                    record.update(public_row(root, existing or candidate), status="would_restore" if existing else "would_archive")
                continue
            archived = local_library.archive(root, item)
            if archived is None:
                record.update(status="failed", reason="再次核验时文件已不满足入库条件")
                continue
            indexed[doi] = archived
            record.update(public_row(root, archived), status="restored" if existing else "archived", file_status="available")
        except (OSError, ValueError) as exc:
            record.update(status="failed", reason=str(exc)[:200])
    counts = dict(Counter(record["status"] for record in records))
    ok = not (counts.get("failed") or counts.get("conflict"))
    return h.respond(200, dict(ok=ok, mode="apply" if apply else "dry_run", count=len(records), counts=counts, records=records))


ROUTES = {
    "/api/library/find": route_library_find,
    "/api/library/backfill": route_library_backfill,
}
PREFIX_ROUTES = {}
