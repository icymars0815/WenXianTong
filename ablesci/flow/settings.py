"""Effective settings, optional integrations, account-bound consent and daily limits.
Turning takeover off explicitly revokes website authority, including any older permission.
"""
from datetime import datetime

from ablesci.flow import notifications, task_budget, recovery
from ablesci.flow.core import update_account_fields
from ablesci.website import publish_policy as pp
from ablesci.website.download_policy import download_settings, chosen_mode

SMART_RULES = "smart-mode-v1"
RAISE_CHOICES = (30, 50, 100, 150)
RESERVE_RANGE = (0, 1000)
CAP_RANGE = (10, 2000)
DEFAULTS = dict(raise_max=50, reserve=50, daily_cap=200)
# AI takeover: papers whose reward is at most this many points are requested without asking (0 = always ask).
# Stored only when the person sets it explicitly (CLI `kytdl ai on --auto-max N` or the settings page); never a silent default.
AUTO_CONFIRM_RANGE = (0, 50)
# Preferences smart mode writes; their previous values are kept in smart_snapshot and put back when it is turned off.
MANAGED = ("mcp_website_actions", "mcp_actions_account", "publish_raise_mode", "publish_raise_rules", "publish_raise_max",
           "publish_reserve_points", "default_reward", "monitor_enabled", "mcp_silent")


def zotero_settings(prefs):
    prefs = prefs or {}
    on = prefs.get("zotero_enabled") is True
    collection = prefs.get("zotero_collection")
    return dict(enabled=on, check=on and prefs.get("zotero_check", True) is not False,
                save=on and prefs.get("zotero_save", True) is not False, prompted=bool(prefs.get("zotero_prompted")),
                collection=collection.strip() if isinstance(collection, str) else "")


def validate_zotero(body):
    """Validated preference changes for the optional Zotero integration (any answer also counts as "asked once")."""
    if not isinstance(body, dict) or not body or set(body) - {"enabled", "check", "save", "prompted", "collection"}:
        raise ValueError("Zotero 设置参数无效")
    if any(not isinstance(body[k], bool) for k in body if k != "collection"):
        raise ValueError("Zotero 设置参数无效")
    if "collection" in body and (not isinstance(body["collection"], str) or len(body["collection"]) > 200):
        raise ValueError("Zotero 分类名称无效")
    changes = dict(zotero_prompted=True)
    for key in ("enabled", "check", "save"):
        if key in body:
            changes["zotero_" + key] = body[key]
    if "collection" in body:
        changes["zotero_collection"] = " ".join(body["collection"].split())
    return changes


def zotero_module(*, required=False):
    """Only load the connector when an enabled feature or an explicit command needs it."""
    try:
        from ablesci.papers import zotero_bridge
    except ImportError:
        if required:
            raise ValueError("Zotero 扩展未安装或依赖不完整，文献互助仍可用。") from None
        return None
    return zotero_bridge


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def smart(prefs):
    """Effective smart mode: on only with the stored rules confirmation; damaged numbers fall back to the defaults."""
    prefs = prefs or {}
    cfg = prefs.get("smart_config") if isinstance(prefs.get("smart_config"), dict) else {}
    out = dict(enabled=prefs.get("smart_mode") is True and prefs.get("smart_rules") == SMART_RULES, **DEFAULTS)
    if cfg.get("raise_max") in RAISE_CHOICES:
        out["raise_max"] = cfg["raise_max"]
    if _is_int(cfg.get("reserve")) and RESERVE_RANGE[0] <= cfg["reserve"] <= RESERVE_RANGE[1]:
        out["reserve"] = cfg["reserve"]
    if _is_int(cfg.get("daily_cap")) and CAP_RANGE[0] <= cfg["daily_cap"] <= CAP_RANGE[1]:
        out["daily_cap"] = cfg["daily_cap"]
    auto = cfg.get("auto_confirm_max")
    out["auto_confirm_max"] = auto if _is_int(auto) and AUTO_CONFIRM_RANGE[0] <= auto <= AUTO_CONFIRM_RANGE[1] else 0
    out["auto_confirm_since"] = cfg.get("auto_confirm_since") if out["auto_confirm_max"] and isinstance(cfg.get("auto_confirm_since"), str) else None
    return out


# ---- AI takeover (docs/AI_TAKEOVER_20261109.md) ----
def ai_takeover(prefs, account_id):
    """The person handed downloads to an AI: smart mode is on (its rules confirmed) and the MCP website permission is on
    for this account. Then confirmed papers run publish -> wait -> download -> verify -> adopt-if-matching on their own,
    across restarts, without the separate pipeline / auto-publish switches. Every spending guard still applies."""
    prefs = prefs or {}
    return (smart(prefs)["enabled"] and prefs.get("mcp_website_actions") is True
            and prefs.get("mcp_actions_account", "default") == (account_id or "default"))


# Under AI takeover nothing that only tunes the GUI-era flow is asked of the person ("they just want the paper"):
AI_DEFAULT_AUTO = 10            # `kytdl ai on` proposes this no-ask amount when none is stored (user, 2026-11-09: "≤10 分不用问")
AI_HIDDEN_SETUP = ("smart_mode_off", "raise_mode_ask", "zotero_available", "mcp_permission")


def oa_challenge_mode(prefs, account_id):
    """Publisher page needs a human check: under AI takeover never stop to ask or open a window (prompt/popup -> skip);
    the paper then goes the usual way (科研通 request within what the person agreed to)."""
    mode = (prefs or {}).get("oa_challenge_mode", "prompt")
    return "skip" if ai_takeover(prefs, account_id) else mode


def raise_settings_for(prefs, account_id, base):
    """Reward-raise setting for one paper. Under AI takeover a raised minimum is accepted only up to what the person
    already agreed to for this paper (its confirmed reward, or the per-paper no-ask amount): above that it stops and asks.
    Within that amount it is accepted even if the GUI-era raise setting says "ask" (real 2026-11-09: a stored "ask"
    stopped a paper although it was set to accept within the agreed amount); the reserve check stays."""
    out = pp.raise_settings(prefs)
    if ai_takeover(prefs, account_id):
        agreed = max(base if _is_int(base) else 0, smart(prefs)["auto_confirm_max"])
        out = dict(out, mode="auto", max=min(out["max"], agreed))
    return out


def validate_smart(body, current=None):
    """{"enabled": bool, "confirmed": true when turning on, optional raise_max / reserve / daily_cap / auto_confirm_max}.
    current: the stored smart_config; an auto_confirm_max that is not sent keeps its stored value (never a silent default)."""
    if not isinstance(body, dict) or not isinstance(body.get("enabled"), bool) or set(body) - {"enabled", "confirmed", "raise_max", "reserve", "daily_cap", "auto_confirm_max"}:
        raise ValueError("智能模式参数无效")
    if body["enabled"] and body.get("confirmed") is not True:
        raise ValueError("请先阅读并确认智能模式会设置的内容")
    cfg = dict(DEFAULTS)
    if "raise_max" in body:
        if body["raise_max"] not in RAISE_CHOICES:
            raise ValueError("自动接受上限只能选 %s 积分" % "、".join(map(str, RAISE_CHOICES)))
        cfg["raise_max"] = body["raise_max"]
    for key, (low, high), label in (("reserve", RESERVE_RANGE, "保留积分"), ("daily_cap", CAP_RANGE, "每日花费上限")):
        if key in body:
            if not _is_int(body[key]) or not low <= body[key] <= high:
                raise ValueError("%s须为 %d–%d 的整数" % (label, low, high))
            cfg[key] = body[key]
    current = current if isinstance(current, dict) else {}
    if "auto_confirm_max" in body:
        value = body["auto_confirm_max"]
        if not _is_int(value) or not AUTO_CONFIRM_RANGE[0] <= value <= AUTO_CONFIRM_RANGE[1]:
            raise ValueError("免确认额度须为 %d–%d 的整数（0 表示每篇都问）" % AUTO_CONFIRM_RANGE)
        cfg["auto_confirm_max"] = value
        if value:   # only batches screened after this moment are confirmed without asking
            same = current.get("auto_confirm_max") == value and isinstance(current.get("auto_confirm_since"), str)
            cfg["auto_confirm_since"] = current["auto_confirm_since"] if same else datetime.now().astimezone().isoformat(timespec="seconds")
    elif _is_int(current.get("auto_confirm_max")):
        cfg["auto_confirm_max"] = current["auto_confirm_max"]
        if isinstance(current.get("auto_confirm_since"), str):
            cfg["auto_confirm_since"] = current["auto_confirm_since"]
    return cfg


def smart_on(prefs, account_id, cfg):
    """Preference changes that turn smart mode on (snapshot taken only when it was off, so re-saving keeps the original)."""
    prefs = prefs or {}
    changes = dict(smart_mode=True, smart_rules=SMART_RULES, smart_config=dict(cfg),
                   mcp_website_actions=True, mcp_actions_account=account_id,
                   publish_raise_mode="auto", publish_raise_rules=pp.RAISE_RULES_TEXT, publish_raise_max=cfg["raise_max"],
                   publish_reserve_points=cfg["reserve"], default_reward=10, monitor_enabled=True, mcp_silent=True)
    if not smart(prefs)["enabled"]:
        changes["smart_snapshot"] = {k: prefs.get(k) for k in MANAGED}
    return changes


def change_authority(store, active, body):
    """Switch authority and invalidate queued work in the same durable transaction."""
    with store.transaction() as data:
        prefs = data.setdefault("preferences", {})
        prior = smart(prefs)
        cfg = validate_smart(body, prefs.get("smart_config"))
        enabled = body["enabled"]
        fresh = enabled and not ai_takeover(prefs, active)
        if enabled:
            blocked = store.action_block(active)
            if blocked:
                raise ValueError(blocked)
            if fresh and cfg.get("auto_confirm_max"):
                cfg["auto_confirm_since"] = datetime.now().astimezone().isoformat(timespec="seconds")
            changes = smart_on(prefs, active, cfg)
        else:
            changes = smart_off(prefs)
        limit = cfg.get("auto_confirm_max", 0) if enabled else 0
        paused = []
        for batch in data.get("batches", []):
            if batch.get("account_id", "default") != active:
                continue
            if not enabled or (batch.get("screening_done_at") and (fresh or limit != prior["auto_confirm_max"])):
                batch.update(prompted=True, auto_retry=[])
        for item in data["items"]:
            if item.get("account_id", "default") != active:
                continue
            if item.get("source") == "import" and not item.get("publish_action") and not item.get("assist_url"):
                exceeds = (item.get("request_reward") or 10) > limit
                if item.get("request_auto_confirmed") and (not enabled or exceeds):
                    item.update(request_confirmed=False, request_auto_confirmed=False, requires_preview=True)
                    paused.append(item["id"])
                if not enabled and item.get("request_confirmed"):
                    item["resume_required"] = True
                    paused.append(item["id"])
                if not enabled or fresh or limit != prior["auto_confirm_max"]:
                    item.pop("confirmation_wait", None)
            if not enabled or not item.get("request_confirmed"):
                item["request_mcp_auto_publish"] = False
        prefs.update(changes, mcp_action_generation=prefs.get("mcp_action_generation", 0) + 1)
        store.save()
    return cfg, paused


def smart_off(prefs):
    """Preference changes that turn smart mode off and put back what it replaced (unknown earlier values become unset)."""
    snapshot = (prefs or {}).get("smart_snapshot")
    restored = {k: snapshot.get(k) for k in MANAGED} if isinstance(snapshot, dict) else {}
    # An older permission cannot outlive an explicit stop.
    restored["mcp_website_actions"] = False
    return dict(restored, smart_mode=False, smart_rules="", smart_snapshot=None, pipeline_enabled=False)


# ---- daily spending (rewards and paid high speed), per account ----
def _day(when=None):
    return (when or datetime.now().astimezone()).strftime("%Y-%m-%d")


def spent_today(account, when=None):
    log = (account or {}).get("spend_log")
    value = log.get(_day(when)) if isinstance(log, dict) else 0
    return value if _is_int(value) else 0


def pending_today(account, when=None):
    day = _day(when)
    return sum(entry["point"] for entry in _pending_spends(account).values() if entry.get("day") == day)


def _pending_spends(account):
    pending = (account or {}).get("spend_pending")
    if not isinstance(pending, dict):
        return {}
    return {key: entry for key, entry in pending.items() if isinstance(entry, dict)
            and _is_int(entry.get("point")) and entry["point"] > 0 and isinstance(entry.get("day"), str)}


def _account_metrics(data, account_id):
    return data.setdefault("account_metrics", {}).setdefault(account_id, {})


def points_revision(store, account_id):
    return store.snapshot().get("account_metrics", {}).get(account_id, {}).get("points_revision", 0)


def refresh_points(store, account_id, points, expected_revision):
    """Store a website observation only if no other observation or debit has intervened."""
    with store.lock:
        account = store.data.get("account_metrics", {}).get(account_id, {})
        if account.get("points_revision", 0) != expected_revision:
            return False
        pending = _pending_spends(account)
        if any(entry.get("finished") and not entry.get("balance_covered") for entry in pending.values()):
            account["spend_pending"] = {key: dict(entry, balance_covered=True) if entry.get("finished") else entry
                                       for key, entry in pending.items()}
        store.update_account(account_id=account_id, points=points, points_source="website")
        return True


def finish_pending_balance(data, account_id, key):
    """A later website balance covers this completed action even if its exact fee is unknown."""
    account = _account_metrics(data, account_id)
    entry = _pending_spends(account).get(key)
    if entry is not None and not entry.get("finished"):
        entry["finished"] = True
        update_account_fields(data, account_id, points_revision=account.get("points_revision", 0) + 1)


def balance_reserve_block(data, account_id, key, amount, *, balance=None, reserve=None):
    """Factor open paid actions into the reserve floor while holding the Store lock."""
    account = _account_metrics(data, account_id)
    balances = [value for value in (balance, account.get("points")) if _is_int(value)]
    if reserve is None:
        reserve = pp.raise_settings(data.get("preferences", {}))["reserve"]
    if not balances:
        return "余额未知，无法核对保留的 %d 积分，请先同步积分" % reserve if reserve else ""
    available = min(balances)
    reserved = sum(entry["point"] for other, entry in _pending_spends(account).items()
                   if other != key and not entry.get("balance_covered"))
    if available - reserved - amount < reserve:
        return "余额 %d 积分，待核实 %d 积分，本次 %d 积分会低于保留的 %d 积分" % (available, reserved, amount, reserve)
    return ""


def _deduct_balance(data, account_id, amount):
    balance = _account_metrics(data, account_id).get("points")
    if _is_int(balance):
        update_account_fields(data, account_id, points=max(0, balance - amount), points_source="estimated")


def _record_spend(data, account_id, amount, day):
    account = _account_metrics(data, account_id)
    log = dict(account["spend_log"]) if isinstance(account.get("spend_log"), dict) else {}
    log[day] = (log.get(day) if _is_int(log.get(day)) else 0) + amount
    update_account_fields(data, account_id, spend_log={key: log[key] for key in sorted(log)[-14:]})


def record_spend(store, account_id, amount, when=None):
    """Add points spent today (publish reward, or a charged high-speed click). Keeps the last 14 days."""
    if not _is_int(amount) or amount <= 0:
        return
    store.mutate(lambda data: _record_spend(data, account_id, amount, _day(when)))


def reserve_spend(data, account_id, key, amount, when=None, *, reuse=False):
    """Reserve before the external action, inside a Store mutation. Return a reason if it cannot proceed."""
    blocked = recovery.blocked(data, account_id) or task_budget.block(data, account_id, key, amount)
    if blocked:
        return blocked
    account = _account_metrics(data, account_id)
    pending = account.get("spend_pending")
    pending = dict(pending) if isinstance(pending, dict) else {}
    entry = dict(point=amount, day=_day(when))
    if key in pending:
        prior = pending[key]
        if not reuse or not isinstance(prior, dict) or any(prior.get(field) != entry[field] for field in entry):
            return "上次积分操作的结果尚未确认，需先核实"
        amount = 0   # Same-day retry uses the previous reservation.
    over = cap_block(data.get("preferences", {}), account, amount, when)
    if over:
        return over
    pending[key] = entry
    account["spend_pending"] = pending
    return ""


def resolve_spend(data, account_id, key, *, charged, deduct_balance=False):
    """Settle a recorded reservation once, inside a Store mutation. Preserve the original operation date."""
    account = _account_metrics(data, account_id)
    pending = account.get("spend_pending")
    if not isinstance(pending, dict) or key not in pending:
        return False
    entry = pending.pop(key)
    if charged:
        task_budget.charge(data, account_id, key, entry)
        _record_spend(data, account_id, entry["point"], entry["day"])
        if deduct_balance:
            _deduct_balance(data, account_id, entry["point"])
    return True


def publish_spend_key(item_id):
    return "publish:" + item_id


def _publish_attempt_spend(item):
    action = item.get("publish_action") or {}
    amount = action.get("point")
    if action.get("status") not in ("attempted", "uncertain") or not _is_int(amount) or amount <= 0:
        return None
    try:
        when = datetime.fromisoformat(action.get("time"))
    except (TypeError, ValueError):
        return None
    return dict(point=amount, day=_day(when))


def restore_publish_spend(data, item):
    """Restore an open pre-upgrade publication reservation before dispatching more paid work."""
    if item.get("source") != "import" or item.get("assist_url"):
        return False
    entry = _publish_attempt_spend(item)
    if entry is None:
        return False
    account = _account_metrics(data, item.get("account_id", "default"))
    pending = account.get("spend_pending")
    pending = pending if isinstance(pending, dict) else {}
    key = publish_spend_key(item["id"])
    if key in pending:
        return False
    pending[key] = entry
    account["spend_pending"] = pending
    return True


def settle_publish_spend(data, item, account_id, *, deduct_balance):
    """Record a known publication. Pre-upgrade uncertain attempts can supply their original cost and time."""
    if resolve_spend(data, account_id, publish_spend_key(item["id"]), charged=True, deduct_balance=deduct_balance):
        return
    entry = _publish_attempt_spend(item)
    if entry is not None:
        task_budget.charge(data, account_id, publish_spend_key(item["id"]), entry)
        _record_spend(data, account_id, entry["point"], entry["day"])
        if deduct_balance:
            _deduct_balance(data, account_id, entry["point"])


def cap_block(prefs, account, amount, when=None):
    """Plain-Chinese reason when spending `amount` now would pass smart mode's daily cap, else ''. Only smart mode has a cap."""
    cfg = smart(prefs)
    if not cfg["enabled"]:
        return ""
    spent = spent_today(account, when)
    pending = pending_today(account, when)
    if spent + pending + (amount if _is_int(amount) else 0) > cfg["daily_cap"]:
        usage = "今日已花费 %d 积分" % spent
        if pending:
            usage += "，另有 %d 积分待核实" % pending
        return "%s，再花 %d 将超过智能模式每日上限 %d 积分；明天自动继续，或在设置中调高上限" % (usage, amount, cfg["daily_cap"])
    return ""


def unsubmitted_cost(items, account, exclude=()):
    """Already approved, but without a site reservation or recorded submission."""
    pending = _pending_spends(account)
    return sum(pending_cost(i) for i in items
               if i["id"] not in exclude and i.get("request_confirmed") and i.get("source") == "import"
               and not i.get("pdf") and not i.get("publish_action") and not i.get("publish_blocked")
               and not i.get("assist_url") and publish_spend_key(i["id"]) not in pending)


def confirmation_block(data, active, amount, *, exclude=(), when=None, balance=None):
    """Reserve unsubmitted commitments once across all batches, in addition to site reservations."""
    account = data.get("account_metrics", {}).get(active, {})
    prefs = data.get("preferences", {})
    mine = (i for i in data["items"] if i.get("account_id", "default") == active)
    committed = unsubmitted_cost(mine, account, exclude)
    reason = cap_block(prefs, account, amount + committed, when)
    if reason:
        return "daily_cap", reason
    reason = balance_reserve_block(data, active, None, amount + committed, balance=balance)
    if reason:
        return "reserve", "超出可用额度：" + reason
    return "", ""


def pending_cost(item, default=10):
    recorded = (item.get("spending_wait") or {}).get("points")
    return recorded if _is_int(recorded) and recorded > 0 else item.get("request_reward") or default


def incremental_pending_cost(item, account, default=10, when=None):
    key = (item.get("spending_wait") or {}).get("pending_key")
    entry = _pending_spends(account).get(key, {}) if isinstance(key, str) else {}
    return 0 if entry.get("day") == _day(when) else pending_cost(item, default)


def daily_cap_task(prefs, account, items=(), when=None):
    """An actionable question for the driving AI; never expands authorization itself."""
    cfg = smart(prefs)
    if not cfg["enabled"]:
        return None
    from ablesci.flow.pipeline import stage_of
    pending = [i for i in items if i.get("request_confirmed") is True and not i.get("publish_blocked")
               and ((i.get("stage") or stage_of(i)) == "queued" or
                    ((i.get("spending_wait") or {}).get("operation") == "download" and (i.get("stage") or stage_of(i)) in ("attention", "fulfilled")))]
    default = prefs.get("default_reward") or 10
    item = next((i for i in pending if cap_block(prefs, account, incremental_pending_cost(i, account, default, when), when)), None)
    committed = 0
    if item:
        amount = incremental_pending_cost(item, account, default, when)
    else:
        item = next((i for i in items if not i.get("request_confirmed")
                     and (i.get("confirmation_wait") or {}).get("kind") == "daily_cap"
                     and (i.get("stage") or stage_of(i)) == "queued"), None)
        amount = item["confirmation_wait"]["points"] if item else 0
        if item:
            committed = unsubmitted_cost(items, account)
    spent = spent_today(account, when)
    pending_points = pending_today(account, when)
    cap = cfg["daily_cap"]
    proposed = spent + pending_points + committed + amount
    if proposed < cap or (proposed == cap and item):
        return None
    usage = f"今日已花费 {spent} 积分"
    if pending_points:
        usage += f"，另有 {pending_points} 积分待核实"
    if committed:
        usage += f"，已确认未发布 {committed} 积分"
    command = None
    if not item:
        prompt = f"{usage}，已达到每日上限 {cap} 积分。"
        next_step = "今日额度已用完，次日重新核对。"
    elif proposed > CAP_RANGE[1]:
        prompt = f"{usage}，下一笔 {amount} 积分将超过可设置的最高上限 {CAP_RANGE[1]}。"
        next_step = "请本人安排后续任务，暂不继续花费。"
    else:
        prompt = (f"{usage}，上限 {cap} 积分，下一笔需要 {amount} 积分。"
                  f"是否同意将每日上限调到 {proposed} 积分并继续？新上限以后每天也会生效。")
        next_step = "先询问本人是否同意具体新上限，同意后才可执行 confirmation_command，否则保持现有限制。"
        command = f"kytdl ai on --daily-cap {proposed} --confirmed"
    return dict(kind="daily_cap_reached", id=item.get("id") if item else None, requires_user=bool(item),
                spent_today=spent, pending_today=pending_points, confirmed_unpublished=committed,
                daily_cap=cap, next_points=amount, suggested_daily_cap=proposed if command else None,
                prompt=prompt, confirmation_command=command, next=next_step,
                key=f"{_day(when)}:{spent + pending_points}:{cap}:{amount}:{committed}")


# ---- the one place to read every effective setting ----
def effective(prefs, account=None, account_id=None):
    """Effective values of all setting groups, as the rest of the app interprets them (read-only view for the UI, MCP and docs)."""
    prefs = prefs or {}
    mode, chosen = chosen_mode(prefs)
    return dict(smart=dict(smart(prefs), spent_today=spent_today(account), pending_today=pending_today(account)),
                ai_takeover=ai_takeover(prefs, account_id or "default"),
                publish_raise=pp.raise_settings(prefs), default_reward=prefs.get("default_reward"),
                mcp=dict(website_actions=bool(prefs.get("mcp_website_actions")), account=prefs.get("mcp_actions_account", "default"),
                         silent=prefs.get("mcp_silent") is not False),
                download=download_settings(prefs), highspeed=dict(mode=mode, chosen_by_user=chosen),
                notifications=notifications.settings(prefs), zotero=zotero_settings(prefs),
                oa=dict(first=prefs.get("oa_first", True) is not False, contact_email=bool(prefs.get("oa_contact_email")),
                        challenge_mode=prefs.get("oa_challenge_mode", "prompt")),
                monitor_enabled=bool(prefs.get("monitor_enabled")))
