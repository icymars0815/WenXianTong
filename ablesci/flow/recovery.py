"""A small, independent site-action checkpoint. Never restore consent from a checkpoint."""
import json
import uuid

ACTIONS = ("publish_action", "adopt_action", "reject_action")
HOLD = "队列曾从备份恢复，网站操作已暂停。请先运行 kytdl sync，核对求助和积分后运行 kytdl recover"
STORAGE_ERROR = "队列写入失败，网站操作已暂停。请检查磁盘并重启服务后核对状态"


def checkpoint(data):
    """Only the fields needed to reconcile a stale backup, never credentials or file contents."""
    accounts = {key: {k: v.get(k, {}) for k in ("spend_pending", "spend_log")}
                for key, v in data.get("account_metrics", {}).items()
                if v.get("spend_pending") or v.get("spend_log")}
    fields = (*ACTIONS, "highspeed_payment", "highspeed_paid", "highspeed_clicks")
    items = {i["id"]: {k: i[k] for k in (*fields, "account_id", "assist_url", "source", "owned") if i.get(k)}
             for i in data["items"] if any(i.get(k) for k in fields)}
    charges = {key: t["charges"] for key, t in data.get("tasks", {}).items() if t.get("charges")}
    if accounts or items or charges:
        return dict(accounts=accounts, items=items, charges=charges)
    return {}


def restore(data, path, stamp):
    """An older backup is never proof that a site action wasn't sent."""
    safety = data["recovery"] = dict(id=uuid.uuid4().hex, time=stamp, checkpoint=False)
    if path.exists():
        try:
            saved = json.loads(path.read_bytes())
            if not all(isinstance(saved.get(k), dict) for k in ("items", "accounts", "charges")):
                raise ValueError
        except (AttributeError, OSError, ValueError):
            safety["checkpoint_error"] = True
        else:
            safety["checkpoint"] = True
            for account_id, fields in saved["accounts"].items():
                data.setdefault("account_metrics", {}).setdefault(account_id, {}).update(fields)
            for item in data["items"]:
                entry = saved["items"].get(item["id"])
                if entry and entry.get("account_id", "default") == item.get("account_id", "default"):
                    item.update(entry)
                    if entry.get("assist_url") and (entry.get("publish_action") or {}).get("status") == "confirmed":
                        adopted = (entry.get("adopt_action") or {}).get("status") == "confirmed"
                        item.update(status="adopted" if adopted else "published", note="已恢复站点记录，需同步核实")
            for tid, entries in saved["charges"].items():
                if tid in data.get("tasks", {}):
                    data["tasks"][tid]["charges"] = entries
    prefs = data.setdefault("preferences", {})
    prefs.update(mcp_action_generation=prefs.get("mcp_action_generation", 0) + 1,
                 smart_mode=False, smart_rules="", mcp_website_actions=False, pipeline_enabled=False)
    for batch in data.get("batches", []):
        batch["prompted"] = True
    for item in data["items"]:
        item["request_mcp_auto_publish"] = False
        if item.get("source") == "import" and not item.get("publish_action") and not item.get("assist_url"):
            item.update(request_confirmed=False, request_auto_confirmed=False, requires_preview=True)


def blocked(data, active):
    recovery = data.get("recovery")
    if recovery and recovery["id"] != data.get("account_metrics", {}).get(active, {}).get("reviewed_recovery"):
        return HOLD
    return ""


def review(store, active, *, confirmed=False):
    """A fresh complete sync and explicit review release one account, never a previous consent."""
    with store.lock:
        store.check_storage()
        data = store.data
        recovery = data.get("recovery")
        if not blocked(data, active):
            return dict(ok=True, paused=False, next="当前账户无需恢复")
        account = data.get("account_metrics", {}).get(active, {})
        ready = (account.get("recovery_sync") == recovery["id"] and type(account.get("points")) is int
                 and not account.get("site_gate_sync_issue"))
        uncertain = [i["id"] for i in data["items"] if i.get("account_id", "default") == active
                     and any((i.get(k) or {}).get("status") in ("attempted", "uncertain") for k in ACTIONS)]
        pending = account.get("spend_pending", {})
        summary = dict(ok=True, paused=True, synced=ready, checkpoint=recovery["checkpoint"],
                       points=account.get("points"), uncertain=uncertain,
                       pending=sum(e["point"] for e in pending.values()), recovered_at=recovery["time"])
        if not confirmed:
            return dict(summary, next="请本人核对网站求助记录、待核实操作和积分，再运行 kytdl recover --confirmed。旧授权不会恢复"
                        if ready else "请先运行 kytdl sync，等待求助列表和积分同步完整")
        if not ready:
            raise ValueError("需要先完成一次完整的求助列表和积分同步，请运行 kytdl sync")
        store.update_account(active, reviewed_recovery=recovery["id"])
        return dict(summary, paused=False, next="已解除暂停。待核实的操作仍保留，未发布的求助需重新预览确认")
