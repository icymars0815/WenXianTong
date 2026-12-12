"""Authenticated CLI research operations. No website writes, paid requests or LLM calls."""
from ablesci.flow import tasks
from ablesci.papers.paste_parser import make_record
from ablesci.papers.research_store import workspace, home
from ablesci.server.api_search import literature_page, openalex_key


def _collect(c, active, review, body):
    mode = body.get("mode", "free")
    if mode not in ("local", "free"):
        raise ValueError("从筛选清单直接获取仅支持本地或免费模式")
    chosen = {r["number"]: r for r in review["records"] if r["label"] == "include"}
    ids = body.get("ids", list(chosen))
    if not isinstance(ids, list) or not ids or any(type(n) is not int or n not in chosen for n in ids):
        raise ValueError("请先标记纳入记录，只能选择已纳入的序号")
    records = []
    for n in sorted(set(ids)):
        row = chosen[n]
        if row.get("doi_conflict") or row.get("is_retracted") or not (row["title"] or row["doi"]):
            raise ValueError(f"第 {n} 条书目冲突、存在撤稿提示或信息不足，请核对后另行处理")
        ref = make_record(row["title"], row.get("authors") or [], row["doi"], "research", row.get("year"))
        records.append(dict(ref, original_number=n, review_id=review["review_id"], journal=row.get("journal") or "",
                            raw=" ".join([row["title"], row["doi"]]).strip()))
    options = dict(name=body.get("name") or review["name"], output=body.get("output"), mode=mode, budget=0,
                   no_paid_download=True)
    tid = tasks.create(c.store, active, options, selected=records)
    with c.store.lock:
        queued = bool(tasks.get(c.store.data, active, tid)["item_ids"])
    if queued and c.pipeline.auto_screen and mode == "free" and c.accounts.active_id == active:
        c.pipeline.screen_step()
    result = tasks.refresh(c.store, active, tid, notifier=c.notifier)
    return dict(result, review_id=review["review_id"], selected=sorted(set(ids)))


def _related(store, active):
    """Keep the B task's original row references as the only cross-link source."""
    linked = {}
    with store.lock:
        for task in store.data.get("tasks", {}).values():
            if task["account_id"] == active and task["rows"]:
                rid = task["rows"][0]["reference"].get("review_id")
                if rid:
                    linked.setdefault(rid, []).append(task["id"])
    return linked


def handle(c, body):
    from ablesci.papers import discovery, knowledge, screening

    if not isinstance(body, dict):
        raise ValueError("研究请求格式无效")
    active, store = c.accounts.active_id, c.store
    action, rid = body.get("action"), body.get("target")
    if action == "search":
        rows, meta = screening.discover(body, lambda request: literature_page(c, request, abstracts=True))
    elif action == "import":
        rows = screening.from_csv(body.get("text"), body.get("use_labels") is True)
        meta = dict(source="csv", warnings=[], filename=body.get("filename", ""))
    if c.accounts.active_id != active:
        raise ValueError("账户已变化，请重新运行")
    if body.get("task"):
        with store.lock:
            tasks.get(store.data, active, body["task"])
    with workspace(store, active) as db:
        folder = home(store, active)
        if action in ("update", "chase", "history"):
            review = screening.load(db, rid)
            if action == "history":
                return dict(review_id=rid, search=review["search"], events=screening.history(db, rid),
                            paths=[dict(number=r["number"], **path) for r in review["records"]
                                   for path in r.get("citation_paths", [])])
            if action == "chase":
                rows, event = discovery.chase(review, body, openalex_key(c))
            else:
                rows, event = discovery.update(review, body, lambda req: literature_page(c, req, abstracts=True))
            if c.accounts.active_id != active:
                raise ValueError("账户已变化，请重新运行")
            event = discovery.apply(db, store, review, rows, event)
            result = screening.screen(db, rid, {})
            return dict(result, changes=event, task_ids=_related(store, active).get(rid, []))
        if action in ("search", "import"):
            rid = screening.create(db, store, rows, meta, body.get("name"))
        if action == "decide":
            screening.decide(db, rid, body)
        if action in ("screen", "search", "import", "decide"):
            result = screening.screen(db, rid, body)
            return dict(result, task_ids=_related(store, active).get(rid, []))
        if action == "list":
            linked = _related(store, active)
            return dict(reviews=[dict(row, task_ids=linked.get(row["review_id"], [])) for row in db.execute(
                "SELECT id AS review_id,name,created FROM reviews ORDER BY rowid DESC")])
        if action == "export":
            return screening.export(db, folder, rid, body)
        if action == "collect":
            return _collect(c, active, screening.load(db, rid), body)
        if action in ("index", "ocr", "tables"):
            with store.research_lock:
                if action == "index":
                    return knowledge.index(db, store, active, body)
                return knowledge.analyze(db, store, folder, body)
        if action == "docs":
            return knowledge.catalog(db, store, body.get("task"))
        if action == "read":
            return knowledge.read(db, store, folder, body)
        if action == "find":
            return knowledge.find(db, store, body)
        if action == "extract":
            return knowledge.extract(db, store, folder, body)
        if action == "note":
            return knowledge.add_note(db, store, body)
        if action == "notes":
            return knowledge.notes(db, store, folder, body)
        raise ValueError("未知研究操作")


def route_research(c, h, body, path, origin):
    return h.respond(200, dict({"ok": True}, **handle(c, body)))


ROUTES = {"/api/research": route_research}
PREFIX_ROUTES = {}
