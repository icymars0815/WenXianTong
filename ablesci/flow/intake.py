"""Intake review: import batches, free-source screening bookkeeping, the confirmation table and reward validation.
Nothing here talks to 科研通; confirming only marks items (request_confirmed) so the pipeline may later act on them."""
import hashlib
import uuid
from datetime import datetime
from pathlib import Path

import pymupdf

from ablesci.flow.core import doi_value, now, item_retracted, retracted_dois
from ablesci.flow.pipeline import stage_of
from ablesci.papers import local_library
from ablesci.system import applog
from ablesci.website import publish_policy as pp, reference_check
from ablesci.flow import settings as app_settings, task_budget

REWARD_STEPS = (10, 20, 30, 50, 80, 100, 150, 200)
REWARD_MIN = 10
REWARD_DEFAULT = 10
UNKNOWN_POINTS_CAP = 200
KEEP_BATCHES = 30
VISIBLE_COMPLETED_BATCHES = 10


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def reward_cap(points):
    return points if _is_int(points) else UNKNOWN_POINTS_CAP


def reward_tiers(points):
    """Official reward tiers the current balance can pay for."""
    cap = reward_cap(points)
    return [v for v in REWARD_STEPS if v <= cap]


def validate_reward(value, points):
    """Reward points: only the official tiers, and not above the current points (200 cap when the balance is unknown)."""
    if not _is_int(value):
        raise ValueError("悬赏积分须为整数")
    cap = reward_cap(points)
    if cap < REWARD_MIN:
        raise ValueError("当前积分不足 %d，无法设置悬赏" % REWARD_MIN)
    if value not in REWARD_STEPS:
        raise ValueError("悬赏积分仅可选 %s" % "、".join(str(v) for v in REWARD_STEPS))
    if value > cap:
        raise ValueError("悬赏积分不能超过当前积分 %d" % cap)
    return value


def default_reward(prefs, points=None):
    value = (prefs or {}).get("default_reward")
    value = value if _is_int(value) and value >= REWARD_MIN else REWARD_DEFAULT
    tiers = reward_tiers(points)
    if not tiers:
        return value
    return max([v for v in tiers if v <= value] or [tiers[0]])


def _reference_conflict(title, doi, known_title):
    if title and known_title and not reference_check.title_agrees(title, known_title):
        return dict(doi=doi, title=title, known_title=known_title, status="reference_mismatch",
                    note="提交的标题与该 DOI 对应的本地记录不一致，请核对原始引用。")
    return None


def archive_conflict(record, archived):
    conflict = _reference_conflict(record["title"], record["doi"], archived["title"])
    if conflict or not record["doi"]:
        return conflict
    known = archived.get("authors") or []
    if isinstance(known, str):
        known = [name.strip() for name in known.split(";") if name.strip()]
    issues = []
    if record.get("year") and archived.get("year") and str(record["year"]) != str(archived["year"]):
        issues.append("年份")
    if known and any(name and not any(reference_check.author_matches(name, other) for other in known)
                     for name in record.get("authors", [])):
        issues.append("作者")
    if issues:
        return dict(status="reference_mismatch", doi=record["doi"], title=record["title"],
                    note="引用的" + "、".join(issues) + "与本地书目不符，请核对原始引用")


def local_results(store, records):
    """Find usable archives in a single index scan and check supplied titles."""
    try:
        matches = local_library.match_many(store.root, [dict(doi=r["doi"]) if r["doi"] else r for r in records])
    except (OSError, ValueError) as exc:
        applog.record(store, "library", "lookup", exc)
        raise ValueError("本地文献库索引不可读，已暂停本次获取。请检查 literature/list.csv") from exc
    from ablesci.flow import fulfillment
    with store.lock:
        warnings = retracted_dois(store.data)
    outcomes = []
    for record, archived in zip(records, matches):
        path = local_library.resolve_pdf(store.root, archived) if archived else None
        outcome = None
        if path and path.is_file():
            outcome = archive_conflict(record, archived) or dict(
                doi=archived["doi"], title=archived["title"], status="done", via="local_library", path=str(path),
                verification=archived["verification"], archive_source=archived["source"], sha256=archived["sha256"],
                version=archived["version"])
            if outcome["status"] == "done":
                check = fulfillment.evaluate(store, {}, archived, warnings=warnings)
                if check["status"] != "done":
                    outcome.pop("path")
                    outcome.update(status="needs_check", note=check["reason"], retracted=check.get("retracted", False))
        outcomes.append(outcome)
    return outcomes


def completed_pdf_path(store, item):
    """Return a readable completed PDF, checking the original digest when recorded."""
    relative = item.get("pdf")
    if not isinstance(relative, str) or not relative:
        return None
    try:
        path = (store.root / relative).resolve()
        if not path.is_relative_to(store.root.resolve()) or not path.is_file():
            return None
        with pymupdf.open(path) as document:
            if not document.is_pdf or not document.page_count or document.needs_pass or document.is_repaired:
                return None
        expected = (item.get("verification") or {}).get("sha256")
        if isinstance(expected, str) and expected:
            digest = hashlib.sha256()
            with path.open("rb") as handle:
                for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                    digest.update(chunk)
            if digest.hexdigest() != expected.lower():
                return None
        return path
    except (OSError, RuntimeError, ValueError):
        return None


def queue_record(store, record, account_id, batch_id=None, *, task=None, free_only=False):
    """Register/match one item after a local archive miss."""
    title, doi = record["title"], record["doi"]
    with store.lock:
        unavailable, title_only, free_misses = [], [], []
        paid_flow = (task and task["mode"] == "auto") or (batch_id is not None and not task and not free_only)
        duplicates = store.import_duplicates(title, doi, account_id)
        # An obsolete free miss is still history. Prefer its successor and the real budget owner.
        duplicates.sort(key=lambda i: (not bool(i.get("request_confirmed") or i.get("assist_url") or i.get("pdf")),
                                       i.get("task_mode") == "free" or not i.get("batch_id")))
        for item in duplicates:
            if not doi:
                return dict(doi=doi, title=title, status="needs_reference", note="同名任务不足以确认是同一篇文献。")
            if doi_value(item.get("doi", "")) != doi:
                title_only.append(item["id"])
                continue
            completed = stage_of(item) == "done"
            if completed and not completed_pdf_path(store, item):
                unavailable.append(item["id"])
                continue
            conflict = archive_conflict(record, dict(item, title=item.get("title") or ""))
            if conflict:
                return conflict
            check = item.get("oa_check") or {}
            if (paid_flow and item.get("source") == "import" and stage_of(item) == "queued"
                    and (item.get("task_mode") == "free" or not item.get("batch_id"))
                    and not any(item.get(k) for k in ("request_confirmed", "publish_action", "assist_url", "pdf", "publish_blocked"))
                    and check.get("status") in ("not_oa", "failed", "skipped") and not check.get("retry_at")):
                free_misses.append(item)
                continue
            if completed and doi:
                try:
                    if local_library.archive(store.root, item):
                        outcome = local_results(store, [record])[0]
                        if outcome:
                            return outcome
                except (OSError, ValueError) as exc:
                    applog.record(store, "library", "repair", exc, item_id=item["id"])
            return dict(id=item["id"], existing=True)
        original = dict(title=title, doi=doi, authors=list(record["authors"]))
        if record.get("year"):
            original["year"] = record["year"]
        fields = dict(account_id=account_id, authors=record["authors"], import_format=record["format"],
                      request_confirmed=False, submitted_reference=original)
        if batch_id is not None:
            fields["batch_id"] = batch_id
        if task:
            fields.update(task_id=task["id"], task_mode=task["mode"], task_version=task["version"])
        if free_only:
            fields.update(task_mode="free", request_mcp_auto_publish=False)
        if free_misses:
            fields.update(requires_preview=True, prior_free_ids=[i["id"] for i in free_misses],
                          oa_check=dict(free_misses[-1]["oa_check"]))
        if doi and doi in retracted_dois(store.data):
            fields["retraction_warning"] = True
        if unavailable:
            fields["recovery_of"] = unavailable
        return dict(id=store.add(title, doi, ignored_import_ids=unavailable + title_only + [i["id"] for i in free_misses], defer_save=bool(task), **fields), existing=False)


def use_local_result(store, item):
    """Recheck an existing queue item before online work, including items created before the library."""
    if item.get("source") != "import" or stage_of(item) != "queued" or item.get("pdf"):
        return False
    original = item.get("submitted_reference") or {}
    doi = doi_value(item.get("doi", ""))
    if original.get("doi") and doi_value(original["doi"]) != doi:
        return False
    title = original.get("title") or item.get("cited_text") or item.get("title", "")
    outcome = local_results(store, [dict(doi=doi, title=title, authors=original.get("authors", item.get("authors", [])),
                                         year=original.get("year"))])[0]
    if not outcome:
        return False
    with store.lock:
        current = store.get(item["id"])
        if not current or current.get("pdf") or stage_of(current) != "queued" or current.get("doi") != doi:
            return True
        if outcome["status"] in ("reference_mismatch", "needs_check"):
            store.update(item["id"], status="attention", publish_blocked=True, note=outcome["note"],
                         publish_check=dict(kind="unverified_reference"), oa_check=dict(status="reference_mismatch"))
        else:
            relative = Path(outcome["path"]).relative_to(store.root.resolve())
            store.update(item["id"], title=current.get("title") or outcome["title"], doi=outcome["doi"], status="checked",
                         pdf=str(relative), done_via="local_library", archive_version=outcome["version"],
                         verification=dict(status=outcome["verification"],
                                           sha256=outcome["sha256"], reason="已核对的本地归档"),
                         request_confirmed=False, request_mcp_auto_publish=False,
                         oa_check=None, note="已取得核对通过的本地归档 PDF。")
            store.event("已取得本地归档 PDF：" + outcome["title"][:40], kind="library", item_id=item["id"])
    return True


# ---------- batches ----------
def new_batch_id():
    return uuid.uuid4().hex[:10]


def _batch_record(batch_id, account_id, item_ids, origin, created):
    return dict(id=batch_id, account_id=account_id, origin=origin, created=created, item_ids=list(item_ids),
                screened=[], screening_done_at=None, confirmed_at=None, confirmed_ids=[], prompted=False, deferred_at=None)


def create_batch(store, batch_id, account_id, item_ids, origin="app"):
    with store.lock:
        batch = _batch_record(batch_id, account_id, item_ids, origin, now())
        batches = store.data.setdefault("batches", [])
        batches.append(batch)
        by_id = {item["id"]: item for item in store.data["items"]}
        kept = []
        completed = 0
        for candidate in reversed(batches):
            items = _items_of(by_id, candidate)
            if phase_of(candidate, items) == "done":
                completed += 1
                if completed > KEEP_BATCHES:
                    continue
            kept.append(candidate)
        store.data["batches"] = list(reversed(kept))
        store.save()
    store.event("已导入 %d 条新文献，开始筛选免费全文。" % len(item_ids), kind="intake", batch_id=batch_id)
    return batch


def recover_missing_batches(store):
    """Restore unfinished batches whose membership is still recorded on the queue items."""
    with store.lock:
        batches = store.data.get("batches", [])
        known_ids = {batch["id"] for batch in batches}
        orphaned = {}
        for item in store.data["items"]:
            batch_id = item.get("batch_id")
            if isinstance(batch_id, str) and batch_id and batch_id not in known_ids:
                orphaned.setdefault(batch_id, []).append(item)
        recovered = []
        for batch_id, items in orphaned.items():
            accounts = {item.get("account_id", "default") for item in items}
            if len(accounts) != 1 or any(item["source"] not in ("import", "website") for item in items):
                continue
            if any(item.get("request_batch_id") not in (None, "", batch_id) for item in items):
                continue
            created = min((item["created"] for item in items if item.get("created")), default=now())
            batch = _batch_record(batch_id, accounts.pop(), [item["id"] for item in items], "recovered", created)
            if not any(screening_candidate(item) for item in items):
                batch["screening_done_at"] = now()
                if phase_of(batch, items) == "done":
                    continue
            confirmed = [item for item in items if item.get("request_confirmed") is True and item.get("request_batch_id") == batch_id]
            batch.update(prompted=True, confirmed_ids=sorted(item["id"] for item in confirmed),
                         confirmed_at=max((item["request_confirmed_at"] for item in confirmed if item.get("request_confirmed_at")),
                                          default=None))
            recovered.append(batch)
        if recovered:
            store.data["batches"] = sorted([*batches, *recovered], key=lambda batch: batch["created"])
            store.save()


def find_batch(store, batch_id):
    return next((b for b in store.data.get("batches", []) if b["id"] == batch_id), None)


def _items_of(by_id, batch):
    return [by_id[i] for i in batch["item_ids"] if i in by_id]


def screening_candidate(item):
    check = item.get("oa_check")
    return (item.get("source") == "import" and bool(item.get("doi")) and (not check or bool(check.get("retry_at"))) and not item.get("pdf")
            and item.get("request_confirmed") is not True and stage_of(item) == "queued")


def next_screening(store, oa_first=True, notifier=None):
    """Item id to screen next (marked as screened immediately), or None; a batch with nothing left is finished."""
    finished = []
    next_id = None
    with store.lock:
        by_id = {item["id"]: item for item in store.data["items"]}
        for batch in store.data.get("batches", []):
            if batch.get("announcement_pending"):
                finished.append(batch["id"])
            if batch.get("screening_done_at") or batch.get("initializing"):
                continue
            if oa_first or batch.get("origin") == "task":
                waiting = False
                for item in _items_of(by_id, batch):
                    if screening_candidate(item):
                        retry_at = (item.get("oa_check") or {}).get("retry_at")
                        if retry_at and retry_at > now():
                            waiting = True
                            continue
                        # An interrupted worker may have marked the item before saving its result.
                        # Pipeline.screen_step serializes workers, so a still-missing result is retryable.
                        if item["id"] not in batch["screened"]:
                            batch["screened"].append(item["id"])
                            store.save()
                        next_id = item["id"]
                        break
                if next_id:
                    break
                if waiting:
                    continue
            batch.update(screening_done_at=now(), announcement_pending=True)
            finished.append(batch["id"])
        if finished:
            store.save()
    for bid in finished:
        _announce_screened(store, bid, notifier)
        with store.lock:
            batch = find_batch(store, bid)
            if batch and batch.pop("announcement_pending", False):
                store.save()
    return next_id


def _announce_screened(store, batch_id, notifier=None):
    snap = store.snapshot()
    batch = next((b for b in snap["batches"] if b["id"] == batch_id), None)
    if batch is None:
        return
    by_id = {item["id"]: item for item in snap["items"]}
    rows = [classify(i, True) for i in _items_of(by_id, batch)]
    wanted = sum(1 for r in rows if r["checked"])
    review_count = sum(1 for r in rows if r["code"] == "oa_review")
    if review_count and not any(r["selectable"] for r in rows):
        store.event("免费全文筛选完成：%d 篇已下载，待核对。" % review_count, kind="intake", batch_id=batch_id, action="open-batch")
    elif any(r["selectable"] for r in rows):
        store.event("免费全文筛选完成：%d 条建议向科研通求助，待确认。" % wanted, kind="intake", batch_id=batch_id, action="open-batch")
        cfg = app_settings.smart(snap.get("preferences", {}))
        ai_decides = app_settings.ai_takeover(snap.get("preferences", {}), batch.get("account_id", "default")) and cfg["auto_confirm_max"]
        if notifier and batch.get("origin") not in ("mcp", "recovered") and not ai_decides:   # under AI takeover Pipeline.ai_auto_confirm asks only when needed
            notifier.notify("needs_action", "batch:" + batch_id, "待确认求助清单", "免费全文筛选完成：%d 条建议向科研通求助，待确认。" % wanted)
    else:
        store.event("免费全文筛选完成：无需向科研通求助。", kind="intake", batch_id=batch_id)


def classify(item, screened_done=True):
    """One confirmation-table row: free-source result, advice and whether it is selectable / pre-checked."""
    stage = stage_of(item)
    st = (item.get("oa_check") or {}).get("status")
    oa = item.get("oa_check") or {}
    retracted = item_retracted(item)
    row = dict(id=item["id"], title=item.get("title", ""), doi=item.get("doi", ""), code="other", result="", advice="", checked=False, selectable=False,
               version=oa.get("version") or "", retracted=bool(retracted))

    def done(code, result, advice, checked=False, selectable=False):
        if retracted and selectable:
            advice = "存在撤稿提示，请本人核实后明确选择"
            checked = False
        row.update(code=code, result=result, advice=advice, checked=checked, selectable=selectable)
        return row
    if stage == "done" and item.get("done_via") == "local_library":
        return done("local_done", "已取得核对通过的本地归档 PDF", "无需求助")
    if (item.get("publish_check") or {}).get("kind") == "unverified_reference":
        return done("reference_review", "原始引用尚未通过独立书目核实", item.get("note") or "核对 DOI、标题和作者，暂不发布")
    if item.get("request_confirmed") is True:
        if stage == "done":
            return done("confirmed", "已确认的求助已完成", "已完成，无需重复求助")
        return done("confirmed", "已确认向科研通求助", "已在求助中")
    if stage == "done" and item.get("done_via") == "oa":
        return done("oa_done", "免费全文已下载，核对通过", "无需求助")
    if stage == "oa_review":
        return done("oa_review", "免费全文已下载，核对未完全通过", "请在任务列表中确认，或改走科研通")
    if not item.get("doi"):
        return done("no_doi", "无 DOI，无法自动筛选", "请补充 DOI 或手动求助")
    if stage != "queued":
        return done("other", "已在求助中", "无需再求助")
    if item.get("task_mode") == "free":
        return done("free_only", "任务只获取免费全文", "可重试免费来源，不发布求助")
    # A lookup error is not evidence of an OA miss, even for legacy batches.
    if st == "failed":
        return done("oa_failed", "免费来源暂不可用", "可重试免费来源，或明确选择该条求助", False, not oa.get("retry_at"))
    zotero = item.get("zotero_check") or {}
    if zotero.get("found"):
        if zotero.get("has_pdf"):
            return done("in_zotero", "Zotero 文献库中已有（含 PDF）", "无需求助；如仍需要可勾选", False, True)
        return done("in_zotero_no_pdf", "Zotero 文献库中已有条目，但没有 PDF", "可向科研通求助全文", True, True)
    if st is None:
        if not screened_done:
            return done("pending", "等待筛选", "")
        return done("unscreened", "未做免费全文筛选", "向科研通求助", True, True)
    if st == "not_oa":
        return done("not_oa", "暂未找到免费全文", "可继续向科研通求助", True, True)
    if st == "skipped":
        return done("skipped", "已改走科研通", "向科研通求助", True, True)
    if st == "needs_human":
        return done("needs_human", "需人工验证", "请先完成验证，或改走科研通", False, True)
    if st == "found":
        return done("found", "找到免费全文链接，尚未下载", "可先尝试免费链接", False, True)
    return done("other", "免费全文状态：" + str(st), "", False, True)


def phase_of(batch, items):
    if not batch.get("screening_done_at"):
        return "screening"
    mine = [i for i in items if i.get("request_batch_id") == batch["id"] and i.get("request_confirmed") is True]
    if not mine:
        return "awaiting_confirmation" if any(classify(i)["selectable"] or classify(i)["code"] == "oa_review" for i in items) else "done"
    stages = [stage_of(i) for i in mine]
    if any(s in ("queued", "attention") for s in stages):
        return "requesting"
    if any(s in ("submitted", "fulfilled", "downloading", "awaiting_decision") for s in stages):
        return "monitoring"
    auto = batch.get("ai_auto")
    ask_ids = set(auto.get("ask") or ()) if isinstance(auto, dict) else set()
    recovered = batch.get("origin") == "recovered"
    for item in items:
        row = classify(item)
        if row["code"] == "oa_review" or (row["selectable"] and (recovered or item["id"] in ask_ids)):
            return "awaiting_confirmation"
    return "done"


def _seconds(a, b):
    try:
        return max(0, int((datetime.fromisoformat(b) - datetime.fromisoformat(a)).total_seconds()))
    except (TypeError, ValueError):
        return None


def public_batch(batch, items, prefs, points):
    phase = phase_of(batch, items)
    done_screen = bool(batch.get("screening_done_at"))
    rows = []
    for i in items:
        r = classify(i, done_screen)
        r["reward"] = i.get("request_reward") or default_reward(prefs, points)
        rows.append(r)
    mine = [i for i in items if i.get("request_batch_id") == batch["id"] and i.get("request_confirmed") is True]
    mine_ids = {i["id"] for i in mine}
    stages = [stage_of(i) for i in mine]
    total = len(items)
    with_doi = sum(1 for i in items if i.get("doi"))
    screened = sum(1 for i in items if i.get("doi") and (i.get("oa_check") or i.get("pdf") or i["id"] in batch.get("screened", [])))
    want = len(mine) if mine else sum(1 for r in rows if r["checked"])
    published = sum(1 for s in stages if s in ("submitted", "fulfilled", "downloading", "awaiting_decision", "done"))
    got = sum(1 for s in stages if s in ("fulfilled", "downloading", "awaiting_decision", "done"))
    finished = sum(1 for s in stages if s == "done") + sum(1 for r in rows if r["code"] in ("oa_done", "local_done") and r["id"] not in mine_ids)
    # a submit click still being confirmed is progress, and a scheduled retry is not an error (real 2026-11-10: "0/3 error")
    in_flight = [i for i in mine if stage_of(i) == "attention" and (i.get("publish_action") or {}).get("status") == "attempted"
                 and (i.get("publish_check") or {}).get("kind") == "submitting"]
    errors = sum(1 for i in mine if stage_of(i) == "attention" and i not in in_flight)
    retrying = sum(1 for i in mine if stage_of(i) == "queued" and i.get("publish_retry"))
    spent = _seconds(batch["created"], batch.get("screening_done_at"))
    steps = [dict(key="import", label="导入 %d 条" % total, status="done", detail="")]
    steps.append(dict(key="screen", label="免费全文筛选 %d/%d" % (screened, with_doi), status="done" if done_screen else "active",
                      detail=("用时 %d 分 %d 秒" % divmod(spent, 60)) if done_screen and spent is not None else ""))
    if phase == "screening":
        conf = "pending"
    elif phase == "awaiting_confirmation":
        conf = "waiting_you"
    elif batch.get("confirmed_at"):
        conf = "done"
    else:
        conf = "skipped"
    review_count = sum(1 for r in rows if r["code"] == "oa_review")
    label = ("已确认 %d 条求助" % len(mine) if conf == "done" else
             "免费全文待核对 %d 条" % review_count if review_count and not want else "待确认（%d 条需求助）" % want)
    steps.append(dict(key="confirm", label=label, status=conf, detail=""))
    confirmed = conf == "done"
    req = ("error" if errors else "retrying" if retrying else "pending" if not confirmed else
           "done" if mine and published == len(mine) else "active")
    steps.append(dict(key="request", label="科研通求助 %d/%d" % (published, len(mine)), status=req, detail=""))
    answered = sum(1 for s in stages if s in ("fulfilled", "downloading", "awaiting_decision", "done"))
    steps.append(dict(key="wait", label="等待应助 %d/%d" % (answered, published), status="pending" if not confirmed or not published else
                      "active" if "submitted" in stages else "done" if answered == len(mine) else "active", detail=""))
    steps.append(dict(key="download", label="下载与核对 %d/%d" % (got, len(mine)),
                      status="pending" if not confirmed else "done" if mine and got == len(mine) else "active" if got else "pending", detail=""))
    steps.append(dict(key="done", label="完成 %d/%d" % (finished, total), status="done" if phase == "done" and done_screen else "pending", detail=""))
    current = next((st["key"] for st in steps if st["status"] in ("active", "waiting_you", "error", "retrying")), None)
    current = current or ("done" if phase == "done" else next((st["key"] for st in steps if st["status"] == "pending"), "done"))
    return dict(id=batch["id"], created=batch["created"], phase=phase, prompted=bool(batch.get("prompted")), deferred=bool(batch.get("deferred_at")),
                ai_auto=bool(batch.get("ai_auto")), current_step=current,
                total=total, counts=dict(total=total, with_doi=with_doi, screened=screened, to_request=want, confirmed=len(mine),
                                         published=published, got=got, finished=finished, errors=errors, retrying=retrying),
                steps=steps, items=rows)


def public_batches(snapshot, account_id, prefs, points):
    by_id = {item["id"]: item for item in snapshot["items"]}
    out = []
    completed = 0
    for batch in reversed(snapshot.get("batches", [])):
        if batch.get("account_id", "default") != account_id:
            continue
        view = public_batch(batch, _items_of(by_id, batch), prefs, points)
        if view["phase"] == "done":
            if completed == VISIBLE_COMPLETED_BATCHES:
                continue
            completed += 1
        out.append(view)
    return out


def check_library(store, items):
    """A failed lookup or a new archive hit cannot silently turn into a paid request."""
    try:
        matches = local_library.match_many(store.root, [dict(doi=i.get("doi")) for i in items])
    except (OSError, ValueError) as exc:
        raise ValueError("本地文献库索引不可读，已暂停付费求助。请检查 literature/list.csv") from exc
    if any(matches):
        raise ValueError("本地已找到相同 DOI 的归档，请先核对，已暂停付费求助")


def prepare_confirm(store, batch_id, item_ids, rewards, points, account_id):
    """Validate a confirmation without changing anything. Returns [(item, reward)] in request order (item ids default to the pre-checked rows)."""
    rewards = rewards if isinstance(rewards, dict) else {}
    with store.lock:
        batch = find_batch(store, batch_id)
        if not batch or batch.get("account_id", "default") != account_id:
            raise ValueError("未找到该导入记录")
        if batch.get("initializing"):
            raise ValueError("交付目录尚未就绪，请运行 kytdl task export " + batch_id)
        if not batch.get("screening_done_at"):
            raise ValueError("免费全文筛选尚未完成，请稍后再试")
        prefs = store.data.get("preferences", {})
        items = {i["id"]: i for i in store.data["items"] if i["id"] in batch["item_ids"]}
        if item_ids is None:
            item_ids = [i for i in batch["item_ids"] if i in items and classify(items[i])["checked"]]
        if not isinstance(item_ids, list) or not item_ids or any(not isinstance(i, str) for i in item_ids):
            raise ValueError("没有可求助的条目")
        chosen = []
        warnings = retracted_dois(store.data)
        for iid in dict.fromkeys(item_ids):
            item = items.get(iid)
            if not item or item.get("account_id", "default") != account_id:
                raise ValueError("所选条目不在该导入记录中")
            if not classify(item)["selectable"]:
                raise ValueError("《%s》当前不能求助（无 DOI、已有免费全文或已在求助中）" % (item.get("title") or "?")[:30])
            if doi_value(item.get("doi") or "") in warnings:
                item = dict(item, retraction_warning=True)
            amount = validate_reward(rewards.get(iid, item.get("request_reward") or default_reward(prefs, points)), points)
            site = (item.get("publish_history") or [{}])[-1]
            minimum = site.get("needed") or site.get("min_reward")
            if site.get("kind") == "min_reward_raised" and type(minimum) is int and amount < minimum:
                raise ValueError(f"已知网站最低悬赏为 {minimum} 积分，请重新预览")
            chosen.append((dict(item), amount))
        check_library(store, [i for i, _ in chosen])
        task_budget.validate(store.data, account_id, [(item["id"], r) for item, r in chosen])
        return chosen


def confirm(store, batch_id, item_ids, rewards, points, session, account_id, *, authority=None, background=False, when=None):
    """Mark the chosen items as confirmed for 科研通 requests. Raises ValueError with a user-readable reason."""
    if not session:
        raise ValueError("请先登录科研通再求助")
    if not isinstance(item_ids, list) or not item_ids or any(not isinstance(i, str) for i in item_ids):
        raise ValueError("请至少选择一条")
    rewards = rewards if isinstance(rewards, dict) else {}
    with store.transaction() as data:
        blocked = store.action_block(account_id)
        if blocked:
            raise ValueError(blocked)
        batch = find_batch(store, batch_id)
        prefs = data.get("preferences", {})
        if authority is not None:
            accounts, generation, config = authority
            if (accounts.active_id != account_id or not app_settings.ai_takeover(prefs, account_id)
                    or prefs.get("mcp_action_generation", 0) != generation or app_settings.smart(prefs) != config
                    or not batch or (batch.get("prompted") and not set(item_ids) <= set(batch.get("auto_retry", [])))):
                raise ValueError("授权已改变，请重新核对")
        prepared = prepare_confirm(store, batch_id, item_ids, rewards, points, account_id)
        items = {i["id"]: i for i in data["items"] if i["id"] in batch["item_ids"]}
        chosen = [(item["id"], reward) for item, reward in prepared]
        warnings = {item["id"] for item, _ in prepared if item_retracted(item)}
        if authority is not None:
            if any(not row["checked"] or reward > config["auto_confirm_max"] or items[row["id"]].get("requires_preview")
                   for row, reward in ((classify(item), r) for item, r in prepared)):
                raise ValueError("所选条目已不符合免确认条件")
            points = data.get("account_metrics", {}).get(account_id, {}).get("points")
            if type(points) is not int:
                raise ValueError("余额未知，请先同步积分")
        total = sum(r for _, r in chosen)
        if type(points) is int or authority is not None:
            _, reason = app_settings.confirmation_block(data, account_id, total, exclude=item_ids, when=when, balance=points)
            if reason:
                raise ValueError(f"本次悬赏合计 {total} 积分，{reason}")
        stamp = now()
        for iid, reward in chosen:
            items[iid].update(request_confirmed=True, request_confirmed_at=stamp, request_batch_id=batch_id, request_reward=reward,
                              request_auto_confirmed=authority is not None, request_mcp_auto_publish=background,
                              reviewed_retraction=iid in warnings, requires_preview=False,
                              resume_required=False, confirmation_wait=None, updated=stamp)
        batch["confirmed_at"] = stamp
        batch["confirmed_ids"] = sorted(set(batch.get("confirmed_ids", [])) | {i for i, _ in chosen})
        batch["prompted"] = True
        if authority is None:
            batch["auto_retry"] = []
        store.save()
        store.event("已确认 %d 条向科研通求助，仅这些条目会被发布。" % len(chosen), kind="intake", batch_id=batch_id)
    return len(chosen)


def requeue_item(store, item, reward, points, who="用户"):
    """Withdraw the confirmation of a request that never reached 科研通 and return it to its batch's confirmation table,
    optionally with a new reward as its default. Re-publishing needs the normal two-step confirmation again.
    Refused for anything that may exist on the site: an attempted/uncertain/confirmed publish or a synced request."""
    with store.lock:
        target = next((i for i in store.data["items"] if i["id"] == item["id"]), None)
        if target is None or target.get("account_id", "default") != item.get("account_id", "default"):
            raise ValueError("未找到该条目")
        # A site action may have started after the caller read the item.
        if target.get("source") != "import" or target.get("assist_url") or (target.get("publish_action") or {}).get("status"):
            raise ValueError("该求助已提交或结果不确定，不能重新排队；请先在科研通“我的求助”核实")
        if stage_of(target) not in ("queued", "attention") or target.get("pdf"):
            raise ValueError("仅可重新排队尚未发布、没有文件的求助")
        if reward is not None:
            reward = validate_reward(reward, points)
            task_budget.validate(store.data, target.get("account_id", "default"), [(item["id"], reward)])
        history = (target.get("publish_history") or [])[-4:]
        if target.get("publish_check"):
            history.append(dict(target["publish_check"], requeued=now()))
        stamp = now()
        target.update(request_confirmed=False, request_mcp_auto_publish=False, publish_blocked=False, publish_check=None, publish_retry=None,
                      spending_wait=None, publish_history=history, status="ready", note="已撤回确认并重新排队，需重新确认后才会求助", updated=stamp,
                      **({"request_reward": reward} if reward is not None else {}))
        batch = next((b for b in store.data.get("batches", []) if item["id"] in b.get("item_ids", [])), None)
        if batch:
            batch["confirmed_ids"] = [i for i in batch.get("confirmed_ids", []) if i != item["id"]]
        store.save()
    store.event("%s已撤回确认并重新排队（悬赏 %s）：%s" % (who, reward if reward is not None else target.get("request_reward") or "默认", (item.get("title") or "")[:40]),
                item_id=item["id"], kind="intake", batch_id=batch["id"] if batch else None)
    return dict(ok=True, id=item["id"], batch_id=batch["id"] if batch else None, reward=target.get("request_reward"),
                next="confirm_batch(batch_id, item_ids=[id], rewards={id: reward}) to preview, then confirm with the user's agreement")


def mark(store, batch_id, account_id, **fields):
    with store.lock:
        batch = find_batch(store, batch_id)
        if not batch or batch.get("account_id", "default") != account_id:
            raise ValueError("未找到该导入记录")
        batch.update(fields)
        store.save()
