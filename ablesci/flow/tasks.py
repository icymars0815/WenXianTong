"""A task owns the new queue items it created, and follows the other rows without changing their authority."""
import base64
import hashlib
import json
from collections import Counter
from functools import lru_cache
from pathlib import Path

from ablesci.flow import intake, task_budget, lookups
from ablesci.flow.core import now, review_blockers, is_retracted
from ablesci.flow.pipeline import stage_of, ai_review_task
from ablesci.papers import delivery, local_library, pdf_review
from ablesci.papers.import_files import import_file
from ablesci.papers.paste_parser import parse_references
from ablesci.system import applog


RUNNING = {"screening", "requesting", "waiting_answer", "downloading"}
REVIEW = {"needs_check", "needs_reference", "reference_mismatch", "needs_points", "attention",
          "file_unavailable", "needs_human", "task_budget", "download_failed"}


def get(data, active, tid):
    task = data.get("tasks", {}).get(tid) if isinstance(tid, str) else None
    if not task or task["account_id"] != active:
        raise ValueError("未找到当前账户的任务")
    return task


def limits(body):
    values = {k: body[k] for k in ("budget", "max_reward") if body.get(k) is not None}
    if any(type(v) is not int or v < 0 for v in values.values()):
        raise ValueError("预算和单篇悬赏上限须为非负整数")
    return values


def create(store, active, body, *, selected=None):
    if selected is not None:
        records = selected
        if len(records) > 200:
            raise ValueError("每次最多创建 200 条任务，请分批选择")
    elif "base64" in body:
        records = import_file(str(body.get("filename", "")), base64.b64decode(body["base64"], validate=True),
                              preserve_rows=True)
    else:
        records = parse_references(body.get("text", ""), preserve_rows=True)
    if not records:
        raise ValueError("清单没有非空记录")
    tid = intake.new_batch_id()
    mode, version = body.get("mode", "auto"), body.get("version", "published")
    if mode not in ("auto", "free", "local") or version not in ("any", "published"):
        raise ValueError("获取模式或版本偏好无效")
    name = str(body.get("name") or "").strip()[:160] or "文献任务 " + tid
    output = delivery.destination(store.root, body.get("output"), tid)
    task = dict(id=tid, name=name, account_id=active, mode=mode, version=version, created=now(), output=str(output),
                no_paid_download=body.get("no_paid_download") is True, rows=[], item_ids=[], **limits(body))
    hits = intake.local_results(store, records)
    with store.lock:
        tasks = store.data.setdefault("tasks", {})
        if tid in tasks or any(Path(t["output"]) == output for t in tasks.values()):
            raise ValueError("该交付目录已绑定其他任务，请指定新目录")
        initial = len(store.data["items"])
        seen = {}
        try:
            for number, (ref, hit) in enumerate(zip(records, hits), 1):
                row = dict(number=number, reference=ref)
                task["rows"].append(row)
                key = (ref["doi"], ref["title"].casefold(), tuple(ref["authors"]), ref.get("year"))
                if not (ref["title"] or ref["doi"]):
                    row.update(origin="unparsed", note="未识别到题名或 DOI，请补充原始引用")
                elif key in seen:
                    previous = seen[key]
                    row.update(origin=previous["origin"], duplicate_of=previous["number"], id=previous.get("id"),
                               note=previous.get("note", ""))
                elif hit:
                    row.update(origin="local" if hit["status"] == "done" else "reference_mismatch", note=hit.get("note", ""))
                elif not ref["doi"]:
                    row.update(origin="needs_reference", note="本地未唯一命中，请补充 DOI")
                elif mode == "local":
                    row.update(origin="local_miss", note="本地库未命中")
                else:
                    result = intake.queue_record(store, ref, active, batch_id=tid, task=task)
                    if result.get("id"):
                        iid = result["id"]
                        row.update(id=iid, origin="existing" if result["existing"] else "new")
                        if not result["existing"]:
                            task["item_ids"].append(iid)
                        elif iid in task["item_ids"]:
                            row["duplicate_of"] = next(r["number"] for r in task["rows"] if r.get("id") == iid)
                    else:
                        row.update(origin="local" if result["status"] == "done" else result["status"], note=result.get("note", ""))
                seen.setdefault(key, row)
            tasks[tid] = task
            if task["item_ids"]:
                intake.create_batch(store, tid, active, task["item_ids"], origin="task")
            else:
                store.save()
        except Exception:
            del store.data["items"][initial:]
            tasks.pop(tid, None)
            store.data["batches"] = [b for b in store.data.get("batches", []) if b["id"] != tid]
            raise
    return tid


def _source(row, item, archive):
    ref = row["reference"]
    v = item.get("verification") or {}
    b, meta = v.get("bibliography") or {}, item.get("metadata_ref") or {}
    authors = archive.get("authors") or b.get("reference_authors") or meta.get("authors") or item.get("authors") or ref["authors"]
    if isinstance(authors, list):
        authors = "; ".join(str(a) for a in authors)
    return dict(number=row["number"], origin=row["origin"], duplicate_of=row.get("duplicate_of"), id=row.get("id"),
                batch_id=item.get("batch_id"), owner_task=item.get("task_id"),
                oa_status=(item.get("oa_check") or {}).get("status"),
                original=ref.get("raw", ""), doi=ref["doi"] or archive.get("doi", ""),
                title=archive.get("title") or b.get("reference_title") or item.get("title") or ref["title"],
                year=archive.get("year") or b.get("reference_year") or meta.get("year") or ref.get("year", ""),
                journal=archive.get("journal") or b.get("reference_journal") or meta.get("journal") or ref.get("journal", ""),
                authors=authors, version=archive.get("version") or (item.get("ai_verification") or {}).get("document_version")
                or item.get("archive_version") or v.get("version_marker") or (item.get("oa_check") or {}).get("version") or "",
                verification=archive.get("verification") or v.get("identity_status") or v.get("status", ""),
                retracted=is_retracted(meta) is True or "retracted" in review_blockers(v),
                blockers=review_blockers(v), completeness=v.get("completeness") or {}, via="", reason="", next="")


def _progress(item, data):
    stage = stage_of(item)
    iid = item["id"]
    check = item.get("oa_check") or {}
    oa = check.get("status")
    review = ai_review_task(item)
    note = item.get("note", "")
    if (item.get("spending_wait") or {}).get("kind") == "task_budget":
        return "task_budget", note or "任务额度不足", "核对任务预算或使用免费通道"
    if stage in ("oa_review", "awaiting_decision"):
        return "needs_check", (item.get("verification") or {}).get("reason") or note, f"kytdl text {iid} --json"
    if stage == "attention":
        if review and review.get("stage") == "download_failed":
            return "download_failed", note, f"kytdl retry {iid}"
        return "attention", note or "需人工核实当前状态", f"kytdl result {iid} --json"
    if stage == "queued":
        if item.get("request_confirmed"):
            return "requesting", note, ""
        if not item.get("doi"):
            return "needs_reference", "需补充 DOI", ""
        if not oa:
            return "screening", "正在筛查免费来源", ""
        if check.get("retry_at"):
            return "screening", note, check["retry_at"]
        if oa == "failed":
            retry = "kytdl task resume " + item["task_id"] if item.get("task_id") else ""
            return "attention", note or "免费来源暂不可用", retry
        if oa == "needs_human":
            return "needs_human", "需本人在来源网站完成验证", ""
        if item.get("task_mode") == "free":
            return "free_miss", note or "未取得免费全文", "可稍后重试免费来源"
        recommendation = intake.classify(item)
        if not recommendation["checked"]:
            return "attention", recommendation["advice"], ""
        if any(b["id"] == item.get("batch_id") and not b.get("screening_done_at") for b in data["batches"]):
            return "screening", "正在等待本批次完成免费筛查", ""
        amount = _reward(item, data)
        problem = task_budget.block(data, item.get("account_id", "default"), "publish:" + iid, amount, confirming=True)
        if problem:
            return "task_budget", problem, "核对任务额度"
        return "needs_points", "等待悬赏授权", "kytdl confirm %s --ids %s" % (item.get("batch_id"), iid)
    if stage in ("fulfilled", "downloading"):
        return "downloading", note, ""
    return "waiting_answer", note, ""


def _reward(item, data):
    account = data.get("account_metrics", {}).get(item.get("account_id", "default"), {})
    return item.get("request_reward") or intake.default_reward(data.get("preferences", {}), account.get("points"))


@lru_cache(maxsize=512)
def _checked_pages(path, digest):
    # Both source lookups already verified the bytes on this read. Reuse the rendering for that digest.
    return pdf_review.inspect_pages(path, digest)


def _row(store, data, task, raw, item, archive):
    origin = raw["origin"]
    conflict = origin == "reference_mismatch"
    if archive and intake._reference_conflict(raw["reference"]["title"], raw["reference"]["doi"], archive["title"]):
        conflict = True
    if conflict:
        archive = {}
    row = _source(raw, item, archive)
    if conflict:
        return dict(row, status="reference_mismatch", reason="标题与 DOI 对应的本地记录冲突，请核对原始引用")
    if origin == "unparsed":
        return dict(row, status="needs_reference", reason=raw["note"])
    if archive:
        path = local_library.resolve_pdf(store.root, archive)
        digest = archive["sha256"]
        row.update(via="local_library", archive_source=archive["source"])
    elif item and stage_of(item) == "done":
        path = intake.completed_pdf_path(store, item)
        if path is None:
            return dict(row, status="file_unavailable", reason="已完结，原始 PDF 缺失、不可读或摘要不符")
        digest = (item.get("verification") or {}).get("sha256")
        row["via"] = item.get("done_via") or "website"
        if not digest or not row["verification"] or (row["verification"] != "identity_match"
                and item.get("done_via") != "local_library" and not local_library.tracking_key(item)):
            return dict(row, status="needs_check", reason="缺少通过核对的 PDF 证据", next=f"kytdl result {item['id']} --json")
    elif item:
        state, note, action = _progress(item, data)
        if state in ("screening", "requesting") and (retry := lookups.pending(item)):
            row["retry"] = retry
        if stage_of(item) == "oa_review":
            row["via"] = "oa"
        if item.get("task_id") != task["id"] and state == "needs_points":
            action = "该文献已在其他清单，须按原任务单独处理"
        if state == "needs_points":
            row["reward"] = _reward(item, data)
        return dict(row, status=state, reason=note, next=action)
    elif origin in ("local_miss", "needs_reference"):
        return dict(row, status=origin, reason=raw.get("note", ""))
    else:
        return dict(row, status="file_unavailable", reason="原始文件或条目缺失、损坏或校验值已变")
    if not path or not path.is_file():
        return dict(row, status="file_unavailable", reason="原始 PDF 不可用")
    check = _checked_pages(path, digest)
    row.update(sha256=digest, completeness=check)
    blockers = set(row["blockers"])
    if (item.get("ai_verification") or {}).get("status") == "passed" and local_library.tracking_key(item):
        blockers.discard("publication_version")
        if item["ai_verification"].get("reviewed_title_critical"):
            blockers.discard("title_critical_difference")
    if row["retracted"] or blockers or check["flags"]:
        return dict(row, status="needs_check", reason="请复核 " + ", ".join(sorted(blockers.union(check["flags"]))) +
                    (" 撤稿标记" if row["retracted"] else ""))
    return dict(row, status="done", path=str(path))


def report(store, data, task):
    items = {i["id"]: i for i in data["items"] if i.get("account_id", "default") == task["account_id"]}
    refs = [row["reference"] for row in task["rows"]]
    archives = local_library.match_many(store.root, [dict(doi=r["doi"]) if r["doi"] else r for r in refs])
    papers = [_row(store, data, task, row, items.get(row.get("id"), {}), archive or {})
              for row, archive in zip(task["rows"], archives)]
    counts = Counter(p["status"] for p in papers)
    budget = task_budget.ledger(data, task)
    charges_by_id, copies = {}, {}
    for entry in budget["entries"]:
        charges_by_id.setdefault(entry["id"], []).append(entry)
    for p in papers:
        charges = charges_by_id.pop(p["id"], ())
        p.update(label=delivery.LABELS[p["status"]], spent=sum(e["point"] for e in charges if not e["pending"]),
                 pending=sum(e["point"] for e in charges if e["pending"]))
        if p["status"] == "done":
            p["pdf"] = copies.setdefault(p["sha256"], delivery.filename(p))
    return dict(task_id=task["id"], name=task["name"], mode=task["mode"], version=task["version"],
                batch_id=task["id"] if task["item_ids"] else None, output=task["output"], created=task["created"],
                total=len(papers), done=counts["done"], missing=len(papers) - counts["done"], counts=dict(counts),
                pdf_count=len(copies),
                running=sum(counts[s] for s in RUNNING), needs_action=sum(counts[s] for s in REVIEW),
                budget=budget, no_paid_download=task["no_paid_download"], papers=papers)


def _signature(store, data, task):
    ids = {r.get("id") for r in task["rows"]}
    linked = [i for i in data["items"] if i["id"] in ids]
    paths = [store.root / "literature" / "list.csv"]
    paths.extend(store.root / i["pdf"] for i in linked if i.get("pdf"))
    stamps = []
    for path in paths:
        try:
            stat = path.stat() if path.resolve().is_relative_to(store.root.resolve()) else None
            stamps.append((stat.st_size, stat.st_mtime_ns) if stat else None)
        except OSError:
            stamps.append(None)
    payload = [linked, stamps, task_budget.ledger(data, task)]
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def refresh(store, active, tid, *, automatic=False, notifier=None):
    """Serialize exports, holding no queue lock during validation, file copies or table generation."""
    with store.delivery_lock:
        data = store.snapshot()
        task = get(data, active, tid)
        signature = _signature(store, data, task)
        if automatic and task.get("signature") == signature:
            return
        files = dict(task.get("files", {}))
        result = report(store, data, task)
        error = ""
        try:
            delivery.export(result, files)
        except (OSError, ValueError) as exc:
            error = str(exc)
        summary = {k: result[k] for k in ("task_id", "total", "done", "missing", "running", "needs_action", "counts")}
        changed = task.get("summary") != summary or task.get("export_error", "") != error
        if changed or files != task.get("files") or task.get("signature") != signature:
            store.mutate(lambda live: get(live, active, tid).update(
                summary=summary, files=files, signature=signature, export_error=error, updated=now()))
        if changed and notifier:
            message = "任务「%s」已取得 %d/%d 条，待处理 %d 条。%s" % (
                task["name"], result["done"], result["total"], result["needs_action"],
                "交付目录写入失败，请重新导出。" if error else "交付目录已更新。")
            with notifier.lock:
                notifier.to_inbox("needs_action" if error or result["needs_action"] else "oa_ok",
                                  "batch:" + tid, "文献任务进度", message)
                notifier._save()
        result.update(export_error=error, ok=not error)
        return result


def background(store, active, notifier):
    data = store.snapshot()
    for tid, t in data.get("tasks", {}).items():
        if t["account_id"] != active:
            continue
        try:
            if _signature(store, data, t) != t.get("signature"):
                refresh(store, active, tid, automatic=True, notifier=notifier)
        except Exception as exc:
            applog.record(store, "tasks", "refresh", exc)


def _resume(store, active, tid):
    """Only repeat a failed public lookup. Never restart a publication or override a human challenge."""
    retried = []
    with store.lock:
        task = get(store.data, active, tid)
        batch = intake.find_batch(store, tid)
        if not batch or task["mode"] == "local":
            return []
        for item in store.data["items"]:
            if (item["id"] not in task["item_ids"] or item.get("task_id") != tid
                    or item.get("account_id", "default") != active or stage_of(item) != "queued"
                    or item.get("request_confirmed") or item.get("publish_action") or item.get("pdf")
                    or (item.get("oa_check") or {}).get("status") not in ("failed", "not_oa")):
                continue
            item.update(oa_check=None, note="", oa_fresh_lookup=True, updated=now())
            retried.append(item["id"])
        if retried:
            # A retry of free sources never constitutes permission for a new paid action.
            batch.update(screening_done_at=None, prompted=True)
            store.save()
    return retried


def _budget(store, active, tid, body):
    values = limits(body)
    if not values or body.get("confirmed") is not True:
        raise ValueError("请指定新上限，用户同意后加 --confirmed")
    with store.lock:
        task = get(store.data, active, tid)
        balance = task_budget.ledger(store.data, task)
        if "budget" in values and values["budget"] < balance["spent"] + balance["pending"]:
            raise ValueError("额度不得小于已消费和待核实金额之和")
        task.update(values)
        store.save()


def handle(store, active, pipeline, body):
    action, tid = body.get("action"), body.get("task_id")
    if action == "list":
        data = store.snapshot()
        return dict(ok=True, tasks=[dict(t.get("summary", {}), task_id=t["id"], name=t["name"], mode=t["mode"],
                                         created=t["created"], output=t["output"], export_error=t.get("export_error", ""),
                                         budget=task_budget.ledger(data, t))
                                    for t in reversed(list(data.get("tasks", {}).values())) if t["account_id"] == active])
    retried = []
    if action == "create":
        tid = create(store, active, body)
    elif action == "resume":
        retried = _resume(store, active, tid)
    elif action == "budget":
        _budget(store, active, tid, body)
    elif action not in ("status", "review", "export"):
        raise ValueError("不支持该任务操作")
    if action in ("create", "resume") and pipeline.auto_screen:
        with store.lock:
            start = bool(get(store.data, active, tid)["item_ids"])
        if start:
            pipeline.screen_step()
    if action in ("create", "resume", "export", "budget"):
        result = refresh(store, active, tid, notifier=getattr(pipeline, "notifier", None))
    else:
        data = store.snapshot()
        task = get(data, active, tid)
        result = dict(report(store, data, task), ok=True, export_error=task.get("export_error", ""),
                      update_pending=task.get("signature") != _signature(store, data, task))
    if action == "review":
        result["papers"] = [r for r in result["papers"] if r["status"] in REVIEW and not r["duplicate_of"]]
    if action == "resume":
        result["retried"] = retried
    return result
