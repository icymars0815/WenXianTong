"""Lifetime task ceilings. Operate inside the same store transaction as account reservations."""


def ledger(data, task):
    ids = set(task["item_ids"])
    account = data.get("account_metrics", {}).get(task["account_id"], {})
    entries = list(task.get("charges", []))
    pending_log = account.get("spend_pending")
    for key, entry in (pending_log if isinstance(pending_log, dict) else {}).items():
        operation, _, rest = key.partition(":")
        iid = rest.partition(":")[0]
        if iid in ids and operation in ("publish", "highspeed"):
            if not isinstance(entry, dict) or type(entry.get("point")) is not int or entry["point"] < 0 or not entry.get("day"):
                raise ValueError("任务待核实积分记录异常，暂停积分操作")
            entries.append(dict(id=iid, operation=operation, point=entry["point"], day=entry["day"],
                                pending=True, key=key))
    spent = sum(e["point"] for e in entries if not e.get("pending"))
    pending = sum(e["point"] for e in entries if e.get("pending"))
    cap = task.get("budget")
    reserved = {e["id"] for e in entries if e["operation"] == "publish"}
    committed = {i["id"]: i["request_reward"] for i in data["items"]
                 if i["id"] in ids and i["id"] not in reserved and i.get("request_confirmed")
                 and i.get("source") == "import" and not i.get("publish_action") and not i.get("publish_blocked")
                 and not i.get("pdf") and type(i.get("request_reward")) is int}
    return dict(limit=cap, max_reward=task.get("max_reward"), spent=spent, pending=pending,
                remaining=None if cap is None else cap - spent - pending, entries=entries,
                confirmed_unpublished=committed)


def owner(data, account_id, key):
    operation, _, rest = key.partition(":")
    if operation not in ("publish", "highspeed"):
        return None
    iid = rest.partition(":")[0]
    item = next((i for i in data.get("items", []) if i["id"] == iid), {})
    if not item.get("task_id"):
        return None
    task = data.get("tasks", {}).get(item["task_id"])
    if not task or task["account_id"] != account_id or iid not in task["item_ids"]:
        raise ValueError("任务归属不明，已停止积分操作")
    return task


def block(data, account_id, key, amount, additional=0, *, confirming=False):
    task = owner(data, account_id, key)
    if task is None:
        return ""
    if task["mode"] != "auto":
        return "任务仅允许免费获取"
    if key.startswith("publish:"):
        cap = task.get("max_reward")
        if cap is not None and amount > cap:
            return f"超过任务单篇悬赏上限 {cap} 积分"
    elif task.get("no_paid_download"):
        return "任务已禁用付费高速下载"
    balance = ledger(data, task)
    if confirming:
        additional += sum(value for iid, value in balance["confirmed_unpublished"].items() if "publish:" + iid != key)
    # Reusing a pending key (including a retry after midnight) never consumes two reservations.
    prior = sum(e["point"] for e in balance["entries"] if e.get("key") == key and e.get("pending"))
    if balance["remaining"] is not None and amount + additional > balance["remaining"] + prior:
        return f"任务预算不足，剩余 {balance['remaining']} 积分，含本次还需 {amount + additional - prior} 积分"
    return ""


def validate(data, account_id, pairs):
    selected = {}
    for iid, amount in pairs:
        key = "publish:" + iid
        task = owner(data, account_id, key)
        if task:
            total = selected.get(task["id"], 0)
            error = block(data, account_id, key, amount, total, confirming=True)
            if error:
                raise ValueError(error)
            selected[task["id"]] = total + amount


def charge(data, account_id, key, entry):
    task = owner(data, account_id, key)
    if task:
        operation, iid, *_ = key.split(":")
        task.setdefault("charges", []).append(dict(id=iid, operation=operation, point=entry["point"],
                                                   day=entry["day"], pending=False))
