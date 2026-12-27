"""Decide whether a specific local file can be delivered independently of site lifecycle."""
from functools import lru_cache

from ablesci.flow.core import item_retracted, review_blockers, doi_value
from ablesci.papers import local_library, pdf_review


@lru_cache(maxsize=512)
def _checked_pages(path, digest):
    # Callers verify the file digest on every read. Only rendering is cached.
    return pdf_review.inspect_pages(path, digest)


def evidence_problem(item):
    v = item.get("verification") or {}
    if item_retracted(item):
        return "文献有撤稿提示，请本人复核"
    if (item.get("reject_action") or {}).get("status") in ("attempted", "uncertain", "confirmed"):
        return "驳回记录尚需核对"
    if item.get("done_via") == "local_library":
        if v.get("sha256") and v.get("status") in ("identity_match", "local_match", "ai_verified") and not review_blockers(v):
            return ""
        return "缺少归档核对证据"
    if not local_library.tracking_key(item):
        return v.get("reason") or "缺少通过核对的 PDF 证据"
    return ""


def evaluate(store, item, archive=None, *, warnings=()):
    """Only the done result includes a deliverable path. Keep any evidence for review separately."""
    from ablesci.flow.intake import completed_pdf_path
    if archive:
        path = local_library.resolve_pdf(store.root, archive)
        digest = archive["sha256"]
    else:
        path = completed_pdf_path(store, item)
        digest = (item.get("verification") or {}).get("sha256")
    if not path or not path.is_file():
        return dict(status="file_unavailable", reason="原始 PDF 缺失、不可读或与核验摘要不符")
    doi = doi_value((archive or item).get("doi") or "")
    if item_retracted(item) or doi in warnings:
        return dict(status="needs_check", reason="文献有撤稿提示，请本人复核", retracted=True)
    if not archive:
        problem = evidence_problem(item)
        if problem:
            return dict(status="needs_check", reason=problem)
    check = _checked_pages(path, digest)
    if check["flags"]:
        return dict(status="needs_check", reason="请复核 " + ", ".join(check["flags"]), completeness=check)
    return dict(status="done", path=str(path), sha256=digest, completeness=check)
