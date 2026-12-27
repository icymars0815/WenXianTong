"""A task owns the new queue items it created, and follows the other rows without changing their authority."""
import base64
import hashlib
import json
import re
import time
from collections import Counter
from pathlib import Path

from ablesci.flow import intake, task_budget, lookups, fulfillment, settings, recovery
from ablesci.flow.core import now, review_blockers, item_retracted, retracted_dois
from ablesci.flow.pipeline import stage_of, ai_review_task, automatic_pending
from ablesci.papers import delivery, local_library
from ablesci.papers.import_files import import_file
from ablesci.papers.paste_parser import parse_references
from ablesci.system import applog


RUNNING = {"screening", "requesting", "waiting_answer", "downloading", "adopting"}
REVIEW = {"needs_check", "needs_reference", "reference_mismatch", "needs_points", "attention",
          "file_unavailable", "needs_human", "task_budget", "download_failed", "paused"}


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


def create(store, active, body, *, selected=None, hold=False):
    """Bind a replay to one account and one immutable creation payload before allocating an output."""
    if body.get("expected_account", active) != active:
        raise ValueError("创建任务时账户已切换，请核对当前账户")
    request_id = body.get("request_id")
    if request_id is not None and (not isinstance(request_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{8,96}", request_id)):
        raise ValueError("请求编号应为 8 到 96 位字母、数字、下划线或连字符")
    with store.creation_lock:
        receipt = {}
        if request_id:
            payload = {k: v for k, v in body.items() if k not in ("request_id", "expected_account")}
            digest = hashlib.sha256(json.dumps([payload, selected], sort_keys=True).encode()).hexdigest()
            receipt = dict(request_id=request_id, request_digest=digest)
            with store.lock:
                for prior in store.data.get("tasks", {}).values():
                    if prior["account_id"] == active and prior.get("request_id") == request_id:
                        if prior.get("request_digest") != digest:
                            raise ValueError("请求编号已用于另一份清单或预算，未创建新任务")
                        return prior["id"]
        return _create(store, active, body, selected, receipt, hold)


def _create(store, active, body, selected, receipt, hold):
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
                no_paid_download=body.get("no_paid_download") is True, rows=[], item_ids=[], **limits(body), **receipt)
    hits = intake.local_results(store, records)
    with store.transaction():
        tasks = store.data.setdefault("tasks", {})
        if tid in tasks or any(Path(t["output"]) == output for t in tasks.values()):
            raise ValueError("该交付目录已绑定其他任务，请指定新目录")
        seen = {}
        for number, (ref, hit) in enumerate(zip(records, hits), 1):
            row = dict(number=number, reference=ref)
            task["rows"].append(row)
            key = (ref["doi"], ref["title"].casefold(), tuple(ref["authors"]), ref.get("year"))
            if ref.get("ambiguous_dois"):
                row.update(origin="unparsed", note="同条引用含多个 DOI，请每篇单独一行")
            elif not (ref["title"] or ref["doi"]):
                row.update(origin="unparsed", note="未识别到题名或 DOI，请补充原始引用")
            elif key in seen:
                previous = seen[key]
                row.update(origin=previous["origin"], duplicate_of=previous["number"], id=previous.get("id"),
                           note=previous.get("note", ""))
            elif hit:
                row.update(origin="local" if hit["status"] in ("done", "needs_check") else "reference_mismatch", note=hit.get("note", ""))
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
            batch = intake.create_batch(store, tid, active, task["item_ids"], origin="task")
            if hold:
                batch["initializing"] = True
        else:
            store.save()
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
                original=ref.get("raw", ""), source_line=ref.get("source_line"), doi=ref["doi"] or archive.get("doi", ""),
                title=archive.get("title") or b.get("reference_title") or item.get("title") or ref["title"],
                year=archive.get("year") or b.get("reference_year") or meta.get("year") or ref.get("year", ""),
                journal=archive.get("journal") or b.get("reference_journal") or meta.get("journal") or ref.get("journal", ""),
                authors=authors, version=archive.get("version") or (item.get("ai_verification") or {}).get("document_version")
                or item.get("archive_version") or v.get("version_marker") or (item.get("oa_check") or {}).get("version") or "",
                verification=archive.get("verification") or v.get("identity_status") or v.get("status", ""),
                retracted=item_retracted(item),
                blockers=review_blockers(v), completeness=v.get("completeness") or {}, via="", reason="", next="")


def _progress(item, data):
    stage = stage_of(item)
    iid = item["id"]
    check = item.get("oa_check") or {}
    oa = check.get("status")
    review = ai_review_task(item)
    note = item.get("note", "")
    active = item.get("account_id", "default")
    prefs = data.get("preferences", {})
    wait = item.get("confirmation_wait") or {}
    if stage == "queued" and wait and not item.get("request_confirmed"):
        return "paused", wait["reason"], "kytdl status --json"
    if stage == "queued" and item.get("request_confirmed"):
        reason = recovery.blocked(data, active)
        if reason:
            return "paused", reason, "kytdl recover"
        if (item.get("resume_required") or (item.get("request_mcp_auto_publish") and not
                (prefs.get("mcp_website_actions") and prefs.get("mcp_actions_account", "default") == active))):
            return "paused", "网站操作已暂停，原授权未恢复", f"kytdl confirm {iid} --reward {_reward(item, data)}"
        account = data.get("account_metrics", {}).get(active, {})
        reason = settings.cap_block(prefs, account, settings.incremental_pending_cost(item, account))
        if reason:
            return "paused", reason, "kytdl status --json"
    if (item.get("spending_wait") or {}).get("kind") == "task_budget":
        return "task_budget", note or "任务额度不足", "核对任务预算或使用免费通道"
    if stage in ("oa_review", "awaiting_decision"):
        if automatic_pending(item, prefs, active) and not recovery.blocked(data, active):
            return "adopting", "正在按授权核对并保存应助" if stage == "awaiting_decision" else "正在核对并保存免费全文", ""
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
            if recommendation["retracted"] and recommendation["selectable"]:
                return "needs_check", recommendation["advice"], f"kytdl confirm {item.get('batch_id')} --ids {iid}"
            return "attention", recommendation["advice"], ""
        if any(b["id"] == item.get("batch_id") and not b.get("screening_done_at") for b in data.get("batches", [])):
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


def _row(store, data, task, raw, item, archive, warnings=()):
    origin = raw["origin"]
    conflict = origin == "reference_mismatch"
    if archive and intake.archive_conflict(raw["reference"], archive):
        conflict = True
    if conflict:
        archive = {}
    row = _source(raw, item, archive)
    if conflict:
        return dict(row, status="reference_mismatch", reason=raw.get("note") or "所给题名、作者或年份与归档记录冲突，请核对原始引用")
    if origin == "unparsed":
        return dict(row, status="needs_reference", reason=raw["note"])
    if row["doi"] in warnings:
        row["retracted"] = True
    if archive or (item and stage_of(item) == "done"):
        row.update(via="local_library" if archive else item.get("done_via") or "website")
        if archive:
            row["archive_source"] = archive["source"]
        verdict = fulfillment.evaluate(store, item, archive, warnings=warnings)
        if verdict["status"] == "needs_check" and item:
            row["next"] = f"kytdl result {item['id']} --json"
        return dict(row, **verdict)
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


def report(store, data, task):
    items = {i["id"]: i for i in data["items"] if i.get("account_id", "default") == task["account_id"]}
    refs = [row["reference"] for row in task["rows"]]
    archives = local_library.match_many(store.root, [dict(doi=r["doi"]) if r["doi"] else r for r in refs])
    warnings = retracted_dois(data)
    papers = [_row(store, data, task, row, items.get(row.get("id"), {}), archive or {}, warnings)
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


SUMMARY = ("task_id", "total", "done", "missing", "running", "needs_action", "counts")


def _signature(store, data, task, result=None):
    """Fingerprint exactly what this task would deliver, including file verification and owner batches."""
    result = result if result is not None else report(store, data, task)
    ids = {r.get("batch_id") for r in result["papers"]}
    phases = [(b["id"], b.get("screening_done_at")) for b in data.get("batches", []) if b["id"] in ids]
    return hashlib.sha256(json.dumps([result, phases], sort_keys=True).encode()).hexdigest()


def _output_state(task):
    """Missing generated files may be recreated. User edits always require a decision."""
    root = Path(task["output"])
    missing = False
    for name, expected in task.get("files", {}).items():
        path = root / name
        try:
            if path.resolve() != path or not path.is_relative_to(root) or ".." in path.parts:
                return True, "交付文件路径已改变，已停止写入"
            if not path.exists():
                missing = True
            elif delivery._sha(path) != expected:
                return True, "交付文件已被修改，保留原文件，请移开后再次导出 " + name
        except OSError:
            return True, "交付文件不可读取，请检查权限或占用情况 " + name
    return missing, ""


def status(store, data, task):
    result = report(store, data, task)
    pending, problem = _output_state(task)
    error = task.get("export_error") or problem
    pending = bool(pending or error or task.get("signature") != _signature(store, data, task, result))
    result.update(ok=not error, export_error=error, update_pending=pending)
    if pending:
        result["next"] = f"kytdl task export {task['id']}"
    return result


def refresh(store, active, tid, *, automatic=False, notifier=None):
    """Commit only a successful export signature. Never overwrite a user-edited deliverable."""
    with store.delivery_lock:
        data = store.snapshot()
        task = get(data, active, tid)
        files = dict(task.get("files", {}))
        error = ""
        signature = None
        result = None
        try:
            result = report(store, data, task)
            signature = _signature(store, data, task, result)
            if automatic and task.get("export_error") and task.get("attempt_signature") == signature:
                return
            pending, conflict = _output_state(task)
            if automatic and not pending and not task.get("export_error") and task.get("signature") == signature:
                return
            if conflict:
                raise ValueError(conflict)
            delivery.export(result, files)
            # Never delete historical copies. They leave the current manifest when no longer verified.
            current = {p.get("pdf") for p in result["papers"] if p["status"] == "done"}
            files = {name: digest for name, digest in files.items() if not name.lower().endswith(".pdf") or name in current}
        except (OSError, ValueError) as exc:
            error = str(exc)
        summary = {k: result[k] for k in SUMMARY} if result else task.get("summary", {})
        changed = task.get("summary") != summary or task.get("export_error", "") != error

        def commit(live):
            entry = get(live, active, tid)
            entry.update(summary=summary, files=files, export_error=error, attempt_signature=signature, updated=now())
            if not error:
                entry["signature"] = signature
            batch = intake.find_batch(store, tid)
            if batch:
                if error:
                    batch.update(initializing=True, prompted=True, auto_retry=[])
                else:
                    batch.pop("initializing", None)

        if changed or files != task.get("files") or task.get("signature") != signature or not automatic:
            store.mutate(commit)
        if result is None:
            result = dict(task_id=tid, output=task["output"])
        previous = task.get("summary", {})
        relevant = (error or task.get("export_error") or result.get("needs_action") or previous.get("needs_action")
                    or result.get("done") != previous.get("done", 0) or not result.get("running"))
        if changed and relevant and notifier:
            message = ("任务「%s」交付失败。%s" % (task["name"], error) if error else
                       "任务「%s」已取得 %d/%d 条，处理中 %d 条，待处理 %d 条。交付目录已更新。" % (
                           task["name"], result["done"], result["total"], result["running"], result["needs_action"]))
            with notifier.lock:
                notifier.to_inbox("needs_action" if error or result["needs_action"] else "task_update",
                                  "batch:" + tid, "文献任务进度", message)
                notifier._save()
        result.update(export_error=error, update_pending=bool(error), ok=not error)
        if error:
            result.update(paused=True, next=f"kytdl task export {tid}")
        return result


def _file_stamp(path):
    try:
        info = path.stat()
        return (str(path), info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_ino)
    except (OSError, ValueError):
        return (str(path), None)


def background(store, active, notifier):
    """Skip unchanged tasks on short ticks. Explicit status and exports always verify the bytes."""
    data = store.snapshot()
    work = [t for t in data.get("tasks", {}).values() if t["account_id"] == active and not t.get("export_error")]
    if not work:
        return
    items = {i["id"]: i for i in data["items"] if i.get("account_id", "default") == active}
    phases = {b["id"]: b.get("screening_done_at") for b in data.get("batches", [])}
    account = data.get("account_metrics", {}).get(active, {})
    common = [now()[:10], data.get("preferences"), data.get("recovery"), sorted(retracted_dois(data)),
              {k: account.get(k) for k in ("points", "spend_pending", "spend_log", "reviewed_recovery")}]
    archives = {}
    try:
        for entry in local_library.rows(store.root):
            path = local_library.resolve_pdf(store.root, entry)
            if path:
                archives[entry["doi"]] = path
        common.append(_file_stamp(store.root / "literature" / "list.csv"))
    except (OSError, ValueError):
        common.append("index_unavailable")  # refresh below will report the original error
    shared = hashlib.sha256(json.dumps(common, sort_keys=True).encode()).digest()
    tick = time.monotonic()
    for task in work:
        tid = task["id"]
        try:
            linked = [items.get(r.get("id"), {}) for r in task["rows"]]
            inputs = [task, linked, [phases.get(i.get("batch_id")) for i in linked]]
            paths = [Path(task["output"]) / name for name in task.get("files", {})]
            paths.extend(store.root / i["pdf"] for i in linked if i.get("pdf"))
            for row in task["rows"]:
                doi = row["reference"].get("doi")
                if doi in archives:
                    paths.append(archives[doi])
                elif not doi:  # title-only matches can change as files are restored
                    paths.extend(archives.values())
            stamp = (shared, hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).digest(),
                     tuple(_file_stamp(p) for p in dict.fromkeys(paths)))
            old, checked = store.delivery_checks.get(tid, (None, 0))
            if old == stamp and tick - checked < 300:
                continue
            refresh(store, active, tid, automatic=True, notifier=notifier)
            store.delivery_checks[tid] = (stamp, tick)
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
                    or (item.get("requires_preview") and (item.get("oa_check") or {}).get("status") == "not_oa")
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
        for item in store.data["items"]:
            wait = item.get("spending_wait") or {}
            if item.get("task_id") != tid or wait.get("kind") != "task_budget":
                continue
            amount = wait.get("points") or _reward(item, store.data)
            download = wait.get("operation") == "download"
            key = ("highspeed:" if download else "publish:") + item["id"]
            reason = task_budget.block(store.data, active, key, amount, confirming=not download)
            if reason:
                item.update(note=reason, updated=now())
            elif download:
                item.update(spending_wait=None, note="预算限制已解除，可手动重试下载", updated=now())
            elif not item.get("publish_action") and not item.get("assist_url"):
                item.update(spending_wait=None, publish_blocked=False, status="ready", request_confirmed=False,
                            request_mcp_auto_publish=False, request_auto_confirmed=False, requires_preview=True,
                            request_reward=amount, note="任务额度已调整，需重新预览确认悬赏", updated=now())
        store.save()


def handle(store, active, pipeline, body):
    action, tid = body.get("action"), body.get("task_id")
    if action == "list":
        data = store.snapshot()
        listed = []
        for task in reversed(list(data.get("tasks", {}).values())):
            if task["account_id"] != active:
                continue
            try:
                current = status(store, data, task)
            except (OSError, ValueError) as exc:
                current = dict(task.get("summary", {}), export_error=str(exc), update_pending=True)
            listed.append(dict({k: current[k] for k in SUMMARY if k in current}, task_id=task["id"], name=task["name"],
                               mode=task["mode"], created=task["created"], output=task["output"],
                               update_pending=current["update_pending"], export_error=current["export_error"],
                               budget=task_budget.ledger(data, task)))
        return dict(ok=True, tasks=listed)
    retried = []
    if action == "create":
        tid = create(store, active, body, hold=True)
    elif action == "resume":
        retried = _resume(store, active, tid)
    elif action == "budget":
        _budget(store, active, tid, body)
    elif action not in ("status", "review", "export"):
        raise ValueError("不支持该任务操作")
    if action in ("create", "resume", "export", "budget"):
        try:
            result = refresh(store, active, tid, notifier=getattr(pipeline, "notifier", None))
        except (ValueError, OSError) as exc:
            return dict(ok=False, task_id=tid, paused=True, export_error=str(exc), update_pending=True,
                        next=f"kytdl task export {tid}")
        if result.get("ok") and action in ("create", "resume", "export") and pipeline.auto_screen:
            with store.lock:
                start = bool(get(store.data, active, tid)["item_ids"])
            if start:
                pipeline.screen_step()
    else:
        data = store.snapshot()
        task = get(data, active, tid)
        try:
            result = status(store, data, task)
        except (OSError, ValueError) as exc:
            return dict(ok=False, task_id=tid, output=task["output"], paused=True, export_error=str(exc),
                        update_pending=True, next=f"kytdl task export {tid}")
    if action == "review":
        result["papers"] = [r for r in result["papers"] if r["status"] in REVIEW and not r["duplicate_of"]]
    if action == "resume":
        result["retried"] = retried
    return result
