"""One-hop citation chasing and resumable additions to an existing screening review."""
import json
import re
from datetime import date, timedelta

from ablesci.flow.core import doi_value, now
from ablesci.papers import literature_search, screening
from ablesci.website.reference_check import title_agrees


def _work_id(value):
    match = re.fullmatch(r"(?:https?://(?:www\.)?openalex\.org/)?(W[0-9]+)", str(value).strip("/"), re.I)
    return match[1].upper() if match else ""


def _seed(row, key):
    wid = next((_work_id(s["id"]) for s in row["sources"]
                if s["source"] == "openalex" and _work_id(s["id"])), "")
    if wid:
        condition = "openalex_id:" + wid
    elif row["doi"] and not re.search(r"[,|!\\\s]", row["doi"]):
        condition = "doi:" + row["doi"]
    elif str(row.get("pmid", "")).isdigit():
        condition = "pmid:" + str(row["pmid"])
    else:
        raise ValueError("缺少可唯一查询的 DOI、PMID 或 OpenAlex 编号")
    work = literature_search.works_by_filter(condition, 2, key, seed=True)
    returned = _work_id(work.get("id"))
    doi = doi_value(work.get("doi") or "")
    pmid = str((work.get("ids") or {}).get("pmid") or "").strip("/").split("/")[-1]
    if (not returned or (wid and wid != returned) or (row["doi"] and row["doi"] != doi)
            or (condition.startswith("pmid:") and pmid != str(row["pmid"]))
            or (row["title"] and not title_agrees(row["title"], work.get("title") or ""))):
        raise ValueError("种子论文与 OpenAlex 题录不一致")
    return returned, work


def chase(review, body, key):
    limit, direction = body.get("limit", 20), body.get("direction", "both")
    if type(limit) is not int or not 1 <= limit <= 50 or direction not in ("both", "forward", "backward"):
        raise ValueError("每篇每个方向限 1 至 50 条，请检查追踪方向")
    records = {r["number"]: r for r in review["records"]}
    ids = body.get("ids", [n for n, r in records.items() if r["label"] == "include"])
    if (not isinstance(ids, list) or not 1 <= len(ids) <= 10
            or any(type(n) is not int or n not in records for n in ids)):
        raise ValueError("请用 --ids 指定 1 至 10 条种子论文，默认使用已纳入的记录")
    directions = ("backward", "forward") if direction == "both" else (direction,)
    rows, warnings, runs = [], [], []
    seeds = list(dict.fromkeys(ids))
    for n in seeds:
        row = records[n]
        if row.get("doi_conflict") or row.get("is_retracted"):
            warnings.append(f"第 {n} 条有书目冲突或撤稿标记，已跳过")
            continue
        try:
            wid, seed = _seed(row, key)
        except ValueError as exc:
            warnings.append(f"第 {n} 条 {exc}")
            continue
        if seed.get("is_retracted"):
            rows.append(dict(source="openalex", id=wid, is_retracted=True, title=row["title"], doi=row["doi"]))
            warnings.append(f"第 {n} 条新发现撤稿标记，已停止追踪")
            continue
        for way in directions:
            expected = None
            try:
                if way == "backward":
                    raw = seed.get("referenced_works")
                    if not isinstance(raw, list):
                        raise ValueError("未返回参考文献列表")
                    targets = list(dict.fromkeys(_work_id(v) for v in raw if _work_id(v) and _work_id(v) != wid))
                    total, expected = len(targets), targets[:limit]
                    hits = []
                    if expected:
                        hits, _ = literature_search.works_by_filter("openalex_id:" + "|".join(expected), len(expected), key)
                        hits = [h for h in hits if _work_id(h["id"]) in expected]
                else:
                    hits, total = literature_search.works_by_filter("cites:" + wid, limit, key)
            except ValueError as exc:
                warnings.append(f"第 {n} 条 {way} {exc}")
                continue
            seen = set()
            for hit in hits[:limit]:
                target = _work_id(hit.get("id"))
                if not target or target == wid or target in seen or (row["doi"] and row["doi"] == hit.get("doi")):
                    continue
                seen.add(target)
                path = dict(seed=n, seed_id=wid, direction=way, target_id=target)
                rows.append(dict(hit, source="openalex", citation_paths=[path]))
            runs.append(dict(seed=n, direction=way, total=total, fetched=len(seen),
                             more=isinstance(total, int) and total > len(seen)))
            if expected and set(expected) - seen:
                warnings.append(f"第 {n} 条有部分参考文献缺失题录")
    return rows, dict(action="chase", seeds=seeds, direction=direction, limit=limit, runs=runs, warnings=warnings)


def update(review, body, fetch):
    meta = review["search"]
    if "text" in body:
        rows = screening.from_csv(body["text"], False)
        filename = body.get("filename") or ""
        return [dict(r, filename=filename) for r in rows], dict(action="update", file=filename, warnings=[])
    if not meta.get("query") or meta.get("source") == "csv":
        raise ValueError("本地清单请用 update --file 追加题录，联网增量查询需要已保存的检索式")
    today = date.fromisoformat(now()[:10])
    since = body.get("since")
    if since is not None:
        try:
            if not isinstance(since, str) or not re.fullmatch(r"\d{4}-\d\d-\d\d", since) or date.fromisoformat(since) > today:
                raise ValueError
        except ValueError:
            raise ValueError("请使用 YYYY-MM-DD，起始日期不能晚于今天") from None
    pages = body.get("pages", meta.get("pages") or 1)
    if type(pages) is not int or not 1 <= pages <= 5:
        raise ValueError("每次限 1 至 5 页")
    source = meta.get("source") or "both"
    providers = ["openalex", "pubmed"] if source == "both" else [source]
    states = dict(meta.get("checkpoints", {}))
    rows, runs, warnings = [], [], []
    for provider in providers:
        previous = states.get(provider, {})
        checkpoint = previous.get("completed") or (meta.get("retrieved") or review["created"])[:10]
        pending = previous.get("pending")
        if body.get("full") or since or not pending:
            initial_failure = not previous and not any(r["source"] == provider for r in meta.get("history", []))
            start = since or (date.fromisoformat(checkpoint) - timedelta(days=7)).isoformat()
            if body.get("full") or (initial_failure and not since):
                start = None
            pending = dict(since=start, cursor="*", through=today.isoformat())
        state = dict(pending)
        start, through = state["since"], state["through"]
        req = dict(source=provider, query=meta["query"], page_size=meta.get("page_size") or 25,
                   pages=pages, open_access=bool(meta.get("open_access")), year_from=meta.get("year_from"),
                   year_to=meta.get("year_to"))
        if start:
            if provider == "pubmed":
                interval = start.replace("-", "/") + "[crdt] : " + through.replace("-", "/") + "[crdt]"
                req["query"] = f"({req['query']}) AND ({interval})"
            else:
                req.update(publication_since=start, publication_until=through)
        try:
            batch, history = screening.discover(req, fetch, page_state=state)
        except ValueError as exc:
            warnings.append(str(exc))
            states[provider] = dict(completed=checkpoint, pending=pending)
            continue
        rows.extend(batch)
        warnings.extend(history["warnings"])
        runs.append(dict(source=provider, since=start, through=through, pages=history["history"],
                         more=state["incomplete"], fetched=len(batch)))
        if state["incomplete"]:
            states[provider] = dict(completed=checkpoint, pending=state)
        else:
            states[provider] = dict(completed=through)
    if not runs:
        raise ValueError(" / ".join(warnings) or "无可用结果")
    return rows, dict(action="update", runs=runs, warnings=warnings, checkpoints=states)


def apply(db, store, review, rows, event):
    """Refresh only the snapshot read before the query. Decisions live in a separate append-only table."""
    rid = review["review_id"]
    saved = db.execute("SELECT metadata,records FROM reviews WHERE id=?", (rid,)).fetchone()
    previous = json.loads(saved["records"])
    meta = json.loads(saved["metadata"])
    if meta != review["search"]:
        raise ValueError("检索期间清单已经更新，请重新运行")
    before = {r["number"]: (bool(r.get("is_retracted")), bool(r.get("doi_conflict"))) for r in previous}
    count = len(previous)
    matched = []
    records = screening.deduplicate(rows, existing=previous, matched=matched)
    screening.inventory(store, records[count:], event)
    added = list(range(count + 1, len(records) + 1))
    retracted = [r["number"] for r in records if r.get("is_retracted") and not before.get(r["number"], (False,))[0]]
    conflicts = [r["number"] for r in records if r.get("doi_conflict") and not before.get(r["number"], (False, False))[1]]
    event.update(at=now(), fetched=len(rows), added=added, duplicates=len(rows) - len(added),
                 existing=sorted({v for v in matched if v <= count}), total=len(records),
                 retracted=retracted, conflicts=conflicts)
    if "checkpoints" in event:
        meta["checkpoints"] = event.pop("checkpoints")
        event["pending_sources"] = [name for name, pos in meta["checkpoints"].items() if pos.get("pending")]
    meta.update(unique_count=len(records), revision=meta.get("revision", 0) + 1)
    result = db.execute("UPDATE reviews SET records=?,metadata=? WHERE id=? AND metadata=? AND records=?",
                        (json.dumps(records, ensure_ascii=False), json.dumps(meta, ensure_ascii=False),
                         rid, saved["metadata"], saved["records"]))
    if not result.rowcount:
        raise ValueError("清单已在其他操作中更新，请重试")
    db.execute("INSERT INTO discoveries VALUES (?,?)", (rid, json.dumps(event, ensure_ascii=False)))
    return event
