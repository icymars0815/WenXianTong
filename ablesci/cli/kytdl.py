"""kytdl: the command line of WenXianTong (talks to the local background service on 127.0.0.1 only).
Read-only or local-only commands: nothing here publishes, adopts, rejects or changes 科研通 state itself.
Spending is only ever decided by the person: `kytdl ai on --confirmed` (AI takeover with its limits) and
`kytdl confirm ... --confirmed` (one batch / one raised reward). Show the rules or the preview to the user first.
AI workflow: `kytdl get <list>` -> report the results; `needs_points` -> ask the user -> `kytdl confirm`;
`needs_check` -> look at the PDF pages -> `kytdl verify`; later `kytdl inbox --ack` for results that arrived meanwhile.
Exit codes: 0 ok, 1 error, 2 service not running, 3 permission denied, 4 a paper needs a decision (AI review, points,
the person) - not an error."""
import argparse
import base64
import json
import subprocess
import sys
import time
from pathlib import Path

from ablesci.cli import research
from ablesci.flow import lookups
from ablesci.cli.kytdl_client import ApiError, Client, DEFAULT_BASE, ServiceDown, TOKEN_PATH, WAIT_MAX_SECONDS, wait_until

OK, BUSINESS, DOWN, DENIED, NEEDS = 0, 1, 2, 3, 4
BINARY_IMPORTS = (".docx", ".doc", ".csv")
LOCAL_LOOKUP_HINT = "没有 DOI 的条目可用 kytdl library find --title 查找候选。补充 DOI 或完整标题和作者后重试。"
FILE_UNAVAILABLE = "任务已完结，但 PDF 缺失、不可读或与核验记录不符。"
RECOVER_PDF = "用 kytdl get 重新获取该条文献。"


def clip(text, size):
    text = str(text or "")
    return text if len(text) <= size else text[:size - 1] + "…"


def render(value, indent=0, *, full=False):
    pad = "  " * indent
    if isinstance(value, dict):
        for key, item in value.items():
            if isinstance(item, (dict, list)) and item:
                print("%s%s:" % (pad, key))
                render(item, indent + 1, full=full)
            else:
                print("%s%s: %s" % (pad, key, "" if item is None else item))
    elif isinstance(value, list):
        for item in value:
            if full and isinstance(item, dict):
                render(item, indent, full=True)
                print()
            elif isinstance(item, dict):
                fields = (f"{key}={item_value if key in ('path', 'pdf_absolute_path') else clip(item_value, 60)}"
                          for key, item_value in item.items() if item_value not in (None, "", [], {}))
                print(f"{pad}- {'  '.join(fields)}")
            else:
                print("%s- %s" % (pad, item))
    else:
        print(pad + str(value))


def read_source(source, allow_text=False):
    """(kind, payload): ('text', str) or ('file', (name, bytes)). allow_text: a non-file argument is the text itself."""
    if source == "-":
        return "text", sys.stdin.read()
    path = Path(source)
    if not path.is_file():
        suffix = path.suffix
        if allow_text and (len(source) > 200 or suffix in ("", ".") or any(c.isspace() for c in suffix)
                           or source.lower().startswith(("10.", "doi", "http"))):
            return "text", source
        raise ValueError("找不到文件：" + source)
    binary = path.read_bytes()
    if path.suffix.lower() in BINARY_IMPORTS:
        return "file", (path.name, binary)
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            return "text", binary.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise ValueError("无法识别文本编码，请使用 UTF-8")


def needs_user(client, st):
    """Only what really needs the person before papers can arrive (login, AI takeover off, daily cap reached)."""
    out = []
    if not (st.get("settings") or {}).get("ai_takeover"):
        out.append(dict(kind="ai_takeover_off", reason="AI 接管未开启", next="kytdl ai on（把规则告诉用户，同意后加 --confirmed）"))
    try:
        reply = client.post("/api/mcp/needs-attention", {})
    except Exception:
        return out
    for row in reply.get("account") or []:
        out.append(dict(row, next="kytdl login" if "login" in (row.get("kind") or "") or row.get("kind") == "no_session" else row.get("next")))
    if out and out[0]["kind"] == "ai_takeover_off":
        return out   # `kytdl ai on` covers the remaining setup hints; only login matters before it
    for row in reply.get("setup") or []:
        if not row.get("optional") and row.get("kind") not in ("smart_mode_off", "mcp_permission", "oa_contact_email"):
            out.append(dict(kind=row.get("kind"), reason=row.get("reason"), next=row.get("next")))
    for row in reply.get("items") or []:
        if row.get("kind") == "pending_ai_review" and row.get("escalate"):   # waited 15+ minutes for the AI
            out.append(dict(kind="ai_review_overdue", id=row.get("id"), reason="已等待 AI 审核 %s 分钟：%s" % (row.get("minutes"), row.get("reason")),
                            next=row.get("next")))
    return out


def pending_ai_review(client):
    """Files waiting for the AI to look at them (AI takeover): the explicit backlog, oldest first."""
    try:
        rows = client.post("/api/mcp/needs-attention", {}).get("items") or []
    except Exception:
        return []
    rows = [dict(id=r.get("id"), title=clip(r.get("title"), 80), stage=r.get("stage"), minutes=r.get("minutes"), hint=r.get("reason"),
                 next=r.get("next")) for r in rows if r.get("kind") == "pending_ai_review"]
    return sorted(rows, key=lambda r: -(r["minutes"] or 0))


def cmd_email(client, args):
    """Optional contact e-mail for the free full-text services (Unpaywall needs one; OpenAlex/Crossref treat it politely).
    Only sent to those public services. Ask the user for their own address first."""
    if args.address is None:
        prefs = client.state().get("preferences") or {}
        return dict(ok=True, email_set=bool(prefs.get("oa_contact_email"))), OK
    client.post("/api/pipeline", {"oa_contact_email": args.address})
    return dict(ok=True, email_set=bool(args.address)), OK


def cmd_status(client, args):
    st = client.state()
    m = st.get("monitor") or {}
    return dict(running=True, needs_user=needs_user(client, st), points=((st.get("account") or {}).get("points")), version=(st.get("about") or {}).get("version"), papers=len(st["items"]), busy=bool(st.get("busy") or st.get("waiting")),
                active_account_id=st.get("active_account_id"), mcp_website_actions=bool((st.get("preferences") or {}).get("mcp_website_actions")),
                pending_ai_review=pending_ai_review(client), publish_gate=(st.get("pipeline") or {}).get("gate"),
                monitor=dict(enabled=m.get("enabled"), next_sync_at=m.get("next_sync_at"), last_sync_at=m.get("last_sync_at"), login_required=m.get("login_required"),
                             interval_seconds=m.get("interval_seconds") or m.get("interval"), band=m.get("band"), reason=m.get("reason")),
                batches=[dict(id=b["id"], phase=b["phase"], current_step=b.get("current_step"), total=b["total"]) for b in st.get("batches", [])[:5]]), OK


def import_source(client, args, start=False):
    kind, payload = read_source(args.source, getattr(args, "allow_text", False))

    def post(route, body):
        if start:
            return ensure_running(client, probe=lambda: client.post(route, body))
        return client.post(route, body)

    if kind == "file":
        name, binary = payload
        parsed = post("/api/parse-file", {"filename": name, "base64": base64.b64encode(binary).decode()})
        return post("/api/import", {"records": parsed["records"]}) if parsed["records"] else {}
    return post("/api/import", {"text": payload}) if payload.strip() else {}


def cmd_import(client, args):
    reply = import_source(client, args)
    batch = reply.get("batch_id")
    hits, conflicts = reply.get("local_hits", []), reply.get("reference_conflicts", [])
    reviews = reply.get("reference_reviews", [])
    if not (batch or hits or conflicts or reviews):
        return dict(ok=False, error="没有可导入的新文献（空内容、无法识别或全部重复）"), BUSINESS
    needs = bool(conflicts or reviews)
    out = dict(ok=not needs, batch_id=batch, count=reply["count"], skipped_duplicates=reply["skipped_duplicates"])
    if hits:
        out["local_hits"] = hits
    if conflicts:
        out["reference_conflicts"] = conflicts
    if reviews:
        out["reference_reviews"] = reviews
    if reply.get("needs_local_identity"):
        out["local_lookup_hint"] = LOCAL_LOOKUP_HINT
    if batch:
        out["next"] = "kytdl wait %s --until awaiting_confirmation,done" % batch
    return out, NEEDS if needs else OK


def cmd_research(client, args):
    body = research.request(args)
    result = ensure_running(client, probe=lambda: client.post("/api/research", body, timeout=600))
    if not result.get("ok"):
        return dict(result, error=result.get("export_error") or "研究操作未完成"), BUSINESS
    changes = result.get("changes") or {}
    pending = (result.get("skipped") or result.get("stale") or result.get("needs_action") or result.get("not_indexed")
               or result.get("table_errors") or (changes or result.get("search") or {}).get("warnings")
               or any(changes.get(k) for k in ("pending_sources", "retracted", "conflicts"))
               or any(page.get("table_error") for page in result.get("pages", [])))
    return result, NEEDS if pending else OK


def cmd_search(client, args):
    reply = client.post("/api/literature-search", dict(query=args.query, cursor=args.cursor, year_from=args.year_from,
                         year_to=args.year_to, open_access=args.open_access, page_size=args.page_size, mode=args.mode, source=args.source))
    return dict(ok=True, **reply), OK


def cmd_library(client, args):
    if args.library_command == "find":
        endpoint, timeout = "/api/library/find", 30
        body = dict(query=args.query, doi=args.doi, title=args.title, year=args.year, limit=args.limit)
    else:
        endpoint, timeout = "/api/library/backfill", 600
        body = {"apply": args.apply}
    try:
        reply = client.post(endpoint, body, timeout=timeout)
    except ServiceDown:
        # The default service can be launched here; a separately configured service must already be running.
        if not isinstance(client, Client) or client.base != DEFAULT_BASE or client.token_path.resolve() != TOKEN_PATH.resolve():
            raise
        ensure_running(client)
        reply = client.post(endpoint, body, timeout=timeout)
    return reply, OK if reply["ok"] else BUSINESS


def read_lookup(client, route, body, timeout):
    """Repeat only a read-only lookup classified as transient by the service."""
    result = client.post(route, body, timeout=timeout)
    for count, seconds in enumerate(lookups.CLI_DELAYS, 1):
        if not result.get("retryable"):
            break
        time.sleep(seconds)
        result = client.post(route, body, timeout=timeout)
        result["retry_count"] = count
    return result


def cmd_check(client, args):
    from ablesci.flow.core import doi_value
    body = {"doi": doi_value(args.target)} if doi_value(args.target) else {"id": args.target}
    if args.title_file:
        if "id" in body:
            raise ValueError("核对已有条目时使用保存的原始引用；--title-file 仅用于独立 DOI 查询")
        body["title"] = " ".join((sys.stdin.read() if args.title_file == "-" else Path(args.title_file).read_text("utf-8-sig")).split())
    result = read_lookup(client, "/api/mcp/reference-check", body, 60)
    return result, OK if result.get("verified") else NEEDS


def cmd_oa(client, args):
    if args.download:
        reply = client.post("/api/mcp/oa-fetch", {"doi": args.doi})
        if reply.get("via") == "local_library":
            return reply, OK
        if not reply.get("started"):
            return dict(ok=False, error="未开始：" + reply.get("reason", ""), id=reply.get("id")), BUSINESS
        return dict(ok=True, started=True, id=reply["id"], next="kytdl wait %s --until oa_finished; kytdl result %s" % (reply["id"], reply["id"])), OK
    reply = read_lookup(client, "/api/mcp/oa-lookup", {"doi": args.doi}, 130)
    found = reply["status"] == "found"
    return dict(reply, ok=found), OK if found else BUSINESS


def cmd_batch(client, args):
    st = client.state()
    if not args.id:
        return dict(batches=[dict(id=b["id"], created=b["created"], phase=b["phase"], total=b["total"], counts=b["counts"]) for b in st.get("batches", [])]), OK
    batch = next((b for b in st.get("batches", []) if b["id"] == args.id), None)
    if not batch:
        return dict(ok=False, error="未找到批次 " + args.id), BUSINESS
    rows = [dict(id=r["id"], title=clip(r["title"], 70), doi=r["doi"], code=r["code"], advice=r["advice"], checked=r["checked"], reward=r.get("reward"),
                 version=r["version"], retracted=r["retracted"]) for r in batch["items"]]
    return dict(id=batch["id"], phase=batch["phase"], counts=batch["counts"], steps=[dict(label=s["label"], status=s["status"]) for s in batch["steps"]], rows=rows), OK


def cmd_events(client, args):
    rows = client.state().get("events", [])[-max(1, min(args.n, 150)):]
    return dict(events=[dict(time=e["time"], message=e["message"]) for e in rows]), OK


def cmd_monitor(client, args):
    if args.mode in ("on", "off"):
        client.post("/api/monitor", {"enabled": args.mode == "on"})
    m = client.state().get("monitor") or {}
    return {k: m.get(k) for k in ("enabled", "label", "login_required", "pending", "next_sync_at", "last_sync_at", "interval_seconds", "reason", "failures")}, OK


def cmd_wait(client, args):
    result = wait_until(client, args.id, args.until, min(args.timeout, WAIT_MAX_SECONDS))
    if not result["ok"]:
        return dict(result, error="未找到 " + args.id), BUSINESS
    return result, OK if result["reached"] else BUSINESS


def cmd_result(client, args):
    reply = client.post("/api/mcp/result", {"id": args.id})
    if (reply.get("highspeed_payment") or {}).get("status") == "uncertain":
        reply = dict(reply, payment_note="高速费用待核实，安排下一笔付费操作时请参考 status 的额度。")
    if reply.get("automatic_pending"):
        return dict(reply, ok=True, pending=True, needs_decision=False), OK
    if reply.get("stage") in ("awaiting_decision", "oa_review"):
        # the file is here but someone (normally the AI) must decide: a decision, not an error (report 2026-11-10)
        return dict(reply, ok=True, needs_decision=True, next="kytdl pages %s --pages 1，再按 kytdl status 的 pending_ai_review 处理" % args.id), NEEDS
    if reply.get("stage") in ("queued", "submitted", "fulfilled", "downloading"):
        return dict(reply, ok=True, pending=True, next="kytdl watch %s --json" % args.id), OK
    if reply.get("stage") == "attention":
        return dict(reply, ok=False, pending=False, error="条目需要处理，请查看 kytdl status", next="kytdl status --json"), BUSINESS
    if reply.get("stage") == "done" and not reply.get("local_path"):
        return dict(reply, ok=False, pending=False, error=FILE_UNAVAILABLE, next=RECOVER_PDF), BUSINESS
    return dict(reply, ok=reply["has_pdf"], pending=False), OK if reply["has_pdf"] else BUSINESS


def cmd_open(client, args):
    """Open a downloaded PDF (or its folder) with the system viewer, for the person to read."""
    target = "folder" if args.folder else "pdf"
    client.post("/api/open", {"id": args.id, "target": target})
    return dict(ok=True, opened=target, id=args.id), OK


def doctor_checks():
    """Offline installation check (no service, no network): Python, packages, browser, writable data folder."""
    import importlib.util
    from ablesci.system import runtime_paths
    rows = []
    ok_py = sys.version_info >= (3, 10)
    rows.append(dict(check="python", ok=ok_py, detail="%d.%d.%d" % sys.version_info[:3] + ("" if ok_py else "（需要 3.10 或更高）")))
    missing = [name for name in ("playwright", "pymupdf", "certifi", "olefile") if importlib.util.find_spec(name) is None]
    rows.append(dict(check="packages", ok=not missing, detail="缺少：" + "、".join(missing) + "（运行 install.cmd）" if missing else "齐全"))
    channel = runtime_paths.installed_channel()
    browser = "runtime/browsers" if runtime_paths.bundled_browser() else channel
    rows.append(dict(check="browser", ok=bool(browser), detail=browser or "没有 Chrome / Edge：运行 .venv\\Scripts\\python.exe -m playwright install chromium"))
    try:
        folder = ROOT / "data"
        folder.mkdir(exist_ok=True)
        probe = folder / ".write-test"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        rows.append(dict(check="data_folder", ok=True, detail=str(folder)))
    except OSError as exc:
        rows.append(dict(check="data_folder", ok=False, detail="无法写入：%s" % exc))
    return rows


def cmd_doctor(client, args):
    rows = doctor_checks()
    good = all(r["ok"] for r in rows)
    return dict(ok=good, checks=rows, next="kytdl start，然后 kytdl login（第一次）和 kytdl ai on" if good else "按 detail 处理后再运行 kytdl doctor"), OK if good else BUSINESS


def cmd_stop(client, args):
    try:
        client.state()
    except ServiceDown:
        return dict(ok=True, running=False, message="后台服务本来就没有运行"), OK
    client.post("/api/shutdown", {})
    return dict(ok=True, stopping=True, message="后台服务正在退出（进行中的网页操作会先收尾）"), OK


def cmd_autostart(client, args):
    """Start the background service when Windows starts (a shortcut in the user's Startup folder; no admin rights)."""
    if args.mode != "status":
        client.post("/api/autostart", {"enabled": args.mode == "on"})
    return dict(ok=True, autostart=bool(((client.state().get("autostart") or {}).get("enabled")))), OK


AI_RULES = ("AI 接管会设置：允许本程序代你在科研通操作（当前账户）；后台监控开启；只在有结果时提醒；"
            "每篇悬赏不超过 {auto} 积分的求助无需逐条确认（0 = 每篇都问）；每日花费上限 {cap} 积分；保留 {reserve} 积分；"
            "科研通要求提高悬赏时，超过已同意的金额就停下询问。登录/验证码、驳回、超出上限的花费仍需你本人决定。"
            "本程序是第三方开源工具，不是科研通官方程序；同意即表示已阅读 DISCLAIMER.md。")


def ai_view(st):
    sm = (st.get("settings") or {}).get("smart") or {}
    return dict(ai_takeover=bool((st.get("settings") or {}).get("ai_takeover")), smart_mode=bool(sm.get("enabled")),
                auto_confirm_max=sm.get("auto_confirm_max", 0), daily_cap=sm.get("daily_cap"), reserve=sm.get("reserve"),
                spent_today=sm.get("spent_today", 0), pending_today=sm.get("pending_today", 0),
                raise_max=sm.get("raise_max"))


def cmd_ai(client, args):
    st = client.state()
    view = ai_view(st)
    if args.mode == "status":
        return view, OK
    if args.mode == "off":
        client.post("/api/preferences", {"smart_mode": {"enabled": False}})
        return dict(ai_view(client.state()), message="AI 接管已关闭，相关设置已恢复为开启前的值"), OK
    from ablesci.flow.settings import AI_DEFAULT_AUTO, AUTO_CONFIRM_RANGE, CAP_RANGE
    configured = "auto_confirm_max" in ((st.get("preferences") or {}).get("smart_config") or {}) or view["smart_mode"]
    auto = (view["auto_confirm_max"] if configured else AI_DEFAULT_AUTO) if args.auto_max is None else args.auto_max
    cap = view["daily_cap"] if args.daily_cap is None else args.daily_cap
    if not isinstance(cap, int) or not CAP_RANGE[0] <= cap <= CAP_RANGE[1]:
        raise ValueError("每日花费上限须为 %d–%d 的整数。需要逐篇确认请用 --auto-max 0" % CAP_RANGE)
    if not isinstance(auto, int) or not AUTO_CONFIRM_RANGE[0] <= auto <= AUTO_CONFIRM_RANGE[1]:
        raise ValueError("免确认额度须为 %d–%d 的整数（0 表示每篇都问）" % AUTO_CONFIRM_RANGE)
    rules = AI_RULES.format(auto=auto, cap=cap, reserve=view["reserve"])
    if not args.confirmed:
        return dict(ok=False, error="请先把以下规则告诉用户，用户同意后加 --confirmed 再执行", rules=rules), BUSINESS
    body = dict(enabled=True, confirmed=True, raise_max=view["raise_max"] or 50, reserve=view["reserve"] if view["reserve"] is not None else 50,
                daily_cap=cap, auto_confirm_max=auto)
    client.post("/api/preferences", {"smart_mode": body})
    client.post("/api/preferences", {"disclaimer_ack": True})
    return dict(ai_view(client.state()), rules=rules), OK


ROOT = Path(__file__).resolve().parents[2]   # project folder (data/ lives here), two levels above ablesci/<area>/
GET_WAIT_DEFAULT = 300
DECISION_GRACE = 90     # an answer that fully matches is adopted by the background flow within a pass or two


def ensure_running(client, wait=20, probe=None):
    """Start the service in the background (no window) when it is not running; its output goes to data/logs."""
    probe = probe or client.state
    try:
        return probe()
    except ServiceDown:
        pass
    # CREATE_NO_WINDOW gives the service a hidden console that its children (the browser driver node.exe) inherit.
    # DETACHED_PROCESS left it with no console at all, so every console child opened a visible window (2026-11-10).
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    logs = ROOT / "data" / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    with (logs / ("server-%s.stdout.log" % stamp)).open("ab") as out, (logs / ("server-%s.stderr.log" % stamp)).open("ab") as err:
        process = subprocess.Popen([sys.executable, "-m", "ablesci.server.app"], cwd=ROOT, creationflags=flags,
                                   stdin=subprocess.DEVNULL, stdout=out, stderr=err)
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        time.sleep(1)
        try:
            return probe()
        except ServiceDown:
            if process.poll() is not None:
                raise ServiceDown("后台服务没能启动（端口 8769 被占用或已有实例），请查看 data/logs 中最新的 server 日志") from None
            continue
    raise ServiceDown("后台服务启动超时，请查看 data/logs 中的 server 日志")


def cmd_start(client, args):
    st = ensure_running(client)
    return dict(ok=True, running=True, ai_takeover=bool((st.get("settings") or {}).get("ai_takeover"))), OK


def get_row(item, batch, first_decision, now, auto=0):
    """One paper's result for `kytdl get`: (status, done?). auto: the AI-takeover no-ask amount (0 = off)."""
    from ablesci.flow.core import review_blockers
    stage = item.get("stage") or "queued"
    if stage == "done" or (item.get("adopt_action") or {}).get("status") == "confirmed":
        # an adopted paper is finished even while a later sync briefly reads an unknown site status
        # (report 2026-11-10: needs_person reason=published after done)
        return "done", True
    if stage == "oa_review":
        return "needs_check", True
    if (item.get("publish_check") or {}).get("kind") == "submitting":
        return "requesting", False      # a submit in flight is not a question for anyone (test 2026-11-10)
    if stage == "attention" and item.get("download_failure") and not item.get("pdf"):
        # the answer is on 科研通 but the download stopped: the AI can retry it (real 2026-11-10: it sat as
        # needs_person and nobody had a command to move it)
        return "download_failed", True
    if (stage == "attention" and item.get("pdf") and item.get("status") in ("checked", "downloaded")
            and (item.get("publish_check") or {}).get("kind") == "published"
            and (item.get("verification") or {}).get("status") in ("identity_match", "review")
            and not review_blockers(item.get("verification"))
            and not any((item.get(k) or {}).get("status") in ("attempted", "uncertain") for k in ("publish_action", "adopt_action", "reject_action"))
            and now - first_decision.setdefault(item["id"], now) < DECISION_GRACE):
        return "adopting", False
    if stage == "attention" or (item.get("oa_check") or {}).get("status") == "needs_human" and not item.get("request_confirmed"):
        return "needs_person", True
    if stage == "awaiting_decision":
        return ("needs_check", True) if now - first_decision.setdefault(item["id"], now) >= DECISION_GRACE else ("adopting", False)
    if stage == "queued" and not item.get("request_confirmed"):
        check = item.get("oa_check") or {}
        if check.get("status") == "failed":
            return ("screening", False) if check.get("retry_at") else ("oa_failed", True)
        if batch and batch.get("phase") == "awaiting_confirmation":
            if auto and not (batch.get("ai_auto") or batch.get("prompted")) and (item.get("request_reward") or 10) <= auto:
                return "screening", False   # the background confirms it within a pass (it was reported too early before)
            return "needs_points", True
        if batch and batch.get("phase") == "done":
            return "not_requested", True
        return "screening", False
    return {"submitted": "waiting_answer", "fulfilled": "downloading"}.get(stage, stage), False


NEXT_FOR = {
    "oa_failed": "免费来源查询失败，已暂停自动求助。稍后重试免费来源。",
    "file_unavailable": RECOVER_PDF,
    "needs_points": "kytdl confirm {batch} 看预览 -> 告诉用户要花多少积分 -> 同意后加 --confirmed",
    "needs_check": "kytdl text {id} --json 读取本地 Markdown，有疑点 kytdl pages {id} 看首页图；先检查 result 的 review_blockers；科研通文件: kytdl verify {id} --doi ... --title-file ... --confirmed（Markdown 证据需 --evidence markdown --sha256 ...）；"
                   "免费全文: AI 自己比对首页的标题/作者，是同一篇就 kytdl resolve {id} keep --confirmed，不是就 request --confirmed",
    "needs_person": "把 note 告诉用户；若是最低悬赏高于已同意金额（site_min_reward），用户同意后 kytdl confirm {id} --reward N --confirmed",
    "download_failed": "kytdl retry {id}（AI 直接重试；同一文件高速费只扣一次）；连续 2 次仍失败再把 note 告诉用户",
}
FINAL_OK = ("done", "not_requested")
NEEDS_ACTION = ("needs_points", "needs_check", "needs_person", "download_failed", "oa_failed",
                "reference_mismatch", "file_unavailable", "needs_reference")


def takeover_auto(st):
    settings_now = st.get("settings") or {}
    return ((settings_now.get("smart") or {}).get("auto_confirm_max") or 0) if settings_now.get("ai_takeover") else 0


def paper_event(item, status, batch_id):
    """One line for the AI: what changed for this paper and, when it needs someone, what to do next."""
    ev = dict(event="paper", time=time.strftime("%H:%M:%S"), id=item["id"], doi=item.get("doi", ""),
              title=clip(item.get("title") or item.get("doi"), 80), status=status, note=clip(item.get("note"), 160))
    check = item.get("publish_check") or {}
    if retry := lookups.pending(item):
        ev["retry"] = retry
    if status == "needs_person" and check.get("kind"):
        ev["reason"] = check["kind"]
        if isinstance(check.get("min_reward"), int):
            ev["site_min_reward"] = check["min_reward"]
    if status in NEXT_FOR:
        ev["next"] = NEXT_FOR[status].format(batch=batch_id or item.get("batch_id") or "<batch>", id=item["id"])
    if status == "done" and item.get("_delivery"):
        ev["path"] = item["_delivery"]["path"]
        if item["_delivery"].get("version"):
            ev["version"] = item["_delivery"]["version"]
    if item.get("_spending_request"):
        ev.update(item["_spending_request"], reason="daily_cap_reached", next=item["_spending_request"]["next"])
    return ev


def track(client, target, timeout, emit, interval=3, auto=None):
    """Follow every paper of `target` (a batch id or one paper id) until each one is final or `timeout` seconds pass.
    emit(event) is called once per status change. Returns (rows, finished, batch_id); rows = [(item, status, final)]."""
    first_decision, last, ids, batch_id = {}, {}, None, None
    deliveries = {}
    start = time.monotonic()
    while True:
        st = client.state()
        auto_now = takeover_auto(st) if auto is None else auto
        batches = {b["id"]: b for b in st.get("batches") or []}
        if ids is None:
            if target in batches:
                batch_id = target
                ids = [r["id"] for r in batches[target].get("items", [])] or [i["id"] for i in st["items"] if i.get("batch_id") == target]
            elif any(i["id"] == target for i in st["items"]):
                ids = [target]
            else:
                raise ValueError("未找到批次或条目：" + target)
        items = {i["id"]: i for i in st["items"] if i["id"] in ids}
        now = time.monotonic()
        states = []
        for iid in ids:
            item = items.get(iid)
            if not item:
                raise ValueError("跟踪的条目已不可见，请核对当前账户和批次：" + iid)
            batch = batches.get(batch_id or item.get("batch_id") or "")
            status, final = get_row(item, batch, first_decision, now, auto_now)
            from ablesci.flow.settings import daily_cap_task
            task = daily_cap_task(st.get("preferences") or {}, st.get("account") or {}, [item])
            if task and task.get("id") == iid:
                item = dict(item, _spending_request=task)
                status, final = "needs_points", True
            states.append((item, status, final))

        finished = bool(states) and all(final for _, _, final in states)
        ending = finished or now - start >= timeout
        rows = []
        for item, status, final in states:
            iid = item["id"]
            if status == "done":
                # Check at first delivery and again before the batch summary, not on every poll.
                if ending or iid not in deliveries:
                    deliveries[iid] = get_result_row(client, item, status)
                delivery = deliveries[iid]
                status = delivery["status"]
                item = dict(item, _delivery=delivery)
                if status == "file_unavailable":
                    item["note"] = delivery["note"]
            else:
                deliveries.pop(iid, None)
            rows.append((item, status, final))
            # a new note with the same status is news too (real 2026-11-10: "lookup returned empty, retry in 5 min"
            # kept the paper `queued`, so nothing was reported until the user asked)
            key = (status, item.get("note") or "", (item.get("_spending_request") or {}).get("key"),
                   (item.get("_delivery") or {}).get("path"))
            if last.get(iid) != key:
                last[iid] = key
                emit(paper_event(item, status, batch_id))
        if ending:
            return rows, finished, batch_id
        time.sleep(interval)


def event_line(ev, as_json):
    if as_json:
        return json_text(ev)
    if ev.get("event") == "paper":
        text = "%s  %-14s %s  %s" % (ev["time"], ev["status"], ev["id"], ev["title"])
        if ev.get("note"):
            text += "  | " + ev["note"]
        if ev.get("path"):
            text += "\n    " + ev["path"]
        if ev.get("next"):
            text += "\n    next: " + ev["next"]
        return text
    return " ".join("%s=%s" % kv for kv in ev.items())


def stream(args, to=None):
    """An emit() that prints one line per event at once (stdout for watch, stderr for get)."""
    def emit(ev):
        print(event_line(ev, args.json), file=to or sys.stdout, flush=True)
    return emit


def cmd_watch(client, args):
    """Event stream for an AI harness: one line per change (JSON with --json) until every paper is final.
    Run it in the background; each line is a chance to act (an error has `next`; a finished paper has `path`)."""
    timeout = max(5, min(args.timeout, 6 * 3600))
    rows, finished, batch_id = track(client, args.id, timeout, stream(args), interval=max(2, args.interval))
    counts = {}
    for _, status, _ in rows:
        counts[status] = counts.get(status, 0) + 1
    need = [item["id"] for item, status, _ in rows if status not in FINAL_OK]
    all_done = bool(rows) and all(status in FINAL_OK for _, status, _ in rows)
    out = dict(event="finished" if all_done else "needs_attention" if finished else "timeout", target=args.id, counts=counts,
               all_done=all_done)
    if not finished:
        out["next"] = "仍在进行，可再次运行 kytdl watch %s" % args.id
    elif need:
        out["needs"] = need
        out["next"] = "按每条 paper 事件中的 next 处理；需要用户确认时立即询问，确认后重新运行 kytdl watch %s --json" % args.id
    return out, OK if out["all_done"] else NEEDS if finished else BUSINESS


def get_result_row(client, item, status):
    row = dict(id=item["id"], title=clip(item.get("title") or item.get("doi"), 80), doi=item.get("doi", ""), status=status,
               reward=item.get("request_reward"), note=clip(item.get("note"), 120))
    if retry := lookups.pending(item):
        row["retry"] = retry
    if status == "done":
        result = client.post("/api/mcp/result", {"id": item["id"]})
        if result.get("local_path"):
            row.update(path=result["local_path"], verification=(result.get("verification") or {}).get("status"), via=result.get("via"))
            if result.get("version"):
                row["version"] = result["version"]
        else:
            row.update(status="file_unavailable", note=FILE_UNAVAILABLE)
    if item.get("_spending_request"):
        row.update(item["_spending_request"], reason="daily_cap_reached")
    return row


def task_options(parser):
    parser.add_argument("--brief", action="store_true", help="follow a persistent task and return compact results with next_actions")
    parser.add_argument("--name", help="project name")
    parser.add_argument("--output", help="new or empty delivery directory")
    parser.add_argument("--budget", type=int, help="total point ceiling including paid downloads")
    parser.add_argument("--max-reward", type=int, help="per-paper bounty ceiling")
    parser.add_argument("--no-paid-download", action="store_true", help="disable paid high-speed fees for the task")
    parser.add_argument("--mode", choices=("local", "free", "auto"))
    parser.add_argument("--version", choices=("published", "any"), dest="paper_version", help="prefer the published version")


def cmd_task(client, args):
    action = getattr(args, "action", "create")
    brief = getattr(args, "brief", False)
    body = dict(action=action, task_id=getattr(args, "target", None))
    if action != "create" and (args.name or args.output or args.mode or args.paper_version or args.no_paid_download):
        raise ValueError("名称、输出目录、模式、版本与付费通道设置仅在创建任务时生效")
    if action not in ("create", "budget") and (args.budget is not None or args.max_reward is not None):
        raise ValueError("请通过 task budget 指定任务及新额度")
    if action != "budget" and getattr(args, "confirmed", False):
        raise ValueError("task 仅在变更额度时使用 --confirmed")
    if action == "create":
        source = getattr(args, "source", None) or args.target
        if not source:
            raise ValueError("请指定文献文件、DOI 或 -")
        kind, payload = read_source(source, allow_text=True)
        if kind == "file":
            name, binary = payload
            body.update(filename=name, base64=base64.b64encode(binary).decode())
        else:
            body.update(text=payload)
        body.update(name=args.name, output=str(Path(args.output).absolute()) if args.output else None,
                    mode=args.mode or "auto", version=args.paper_version or "published",
                    no_paid_download=args.no_paid_download, budget=args.budget, max_reward=args.max_reward)
    elif action == "budget":
        body.update(budget=args.budget, max_reward=args.max_reward, confirmed=args.confirmed)
    elif action == "watch":
        body.update(action="status")
    elif action != "list" and not args.target:
        raise ValueError("请指定任务编号")

    def request():
        return client.post("/api/mcp/task", body, timeout=600)

    result = ensure_running(client, probe=request)
    wait_get = getattr(args, "command", "") == "get" and not args.no_wait
    if (action == "watch" or wait_get) and result.get("ok"):
        body = dict(action="status", task_id=result["task_id"])
        timeout = min(max(args.wait, 0), WAIT_MAX_SECONDS) if wait_get else min(max(args.timeout, 0), 21600)
        deadline = time.monotonic() + timeout
        last = None
        while result.get("running") and time.monotonic() < deadline:
            current = (result["counts"], result["budget"])
            if current != last and not wait_get and not brief:
                event = dict(event="progress", task_id=body["task_id"], counts=result["counts"], done=result["done"],
                             total=result["total"], running=result["running"])
                print(json_text(event) if args.json else str(event), flush=True)
                last = current
            time.sleep(min(max(getattr(args, "interval", 3), 2), max(0, deadline - time.monotonic())))
            result = request()
        if result.get("update_pending"):
            body["action"] = "export"
            result = request()
        result["event"] = "timeout" if result.get("running") else "finished"
    if brief:
        from ablesci.cli.download_summary import brief as summarize
        result = summarize(result)
    if not result.get("ok"):
        result["error"] = result.get("export_error") or "任务未能完成"
        return result, BUSINESS
    return result, NEEDS if result.get("needs_action") else OK


def cmd_get(client, args):
    if (getattr(args, "brief", False) or getattr(args, "no_paid_download", False)
            or any(getattr(args, k, None) is not None for k in ("name", "output", "budget", "max_reward", "mode", "paper_version"))):
        return cmd_task(client, args)
    reply = import_source(client, args, start=True)
    batch_id = reply.get("batch_id")
    existing = set(reply.get("existing_item_ids", []))
    conflicts = reply.get("reference_conflicts", [])
    reviews = reply.get("reference_reviews", [])
    out = reply.get("local_hits", []) + conflicts + reviews
    skipped = reply.get("skipped_duplicates", 0)
    if not (batch_id or existing or out):
        return dict(ok=False, error="没有可获取的文献（空内容或无法识别）"), BUSINESS
    st = client.state() if batch_id or existing else {}
    batches = {b["id"]: b for b in st.get("batches", [])}
    for item in st.get("items", []):
        if item["id"] in existing:
            batch = batches.get(item.get("request_batch_id") or item.get("batch_id"))
            status, _ = get_row(item, batch, {}, time.monotonic())
            out.append(get_result_row(client, item, status))
    if args.no_wait and batch_id:
        needs = any(r["status"] in NEEDS_ACTION for r in out)
        result = dict(ok=not needs, batch_id=batch_id, count=reply.get("count"), skipped_duplicates=skipped,
                      next="kytdl watch %s --json（后台运行：每有变化输出一行；出错的行带 next）" % batch_id)
        if out:
            result["papers"] = out
        if reply.get("needs_local_identity"):
            result["local_lookup_hint"] = LOCAL_LOOKUP_HINT
        return result, NEEDS if needs else OK
    if batch_id:
        wait = max(5, min(args.wait, WAIT_MAX_SECONDS))
        rows, _, _ = track(client, batch_id, wait, stream(args, sys.stderr), auto=takeover_auto(st))
        out.extend(item.get("_delivery") or get_result_row(client, item, status) for item, status, _ in rows)
    need = [r for r in out if r["status"] in NEEDS_ACTION]
    hints = []
    if conflicts:
        hints.append("请核对文献标题和 DOI 后重新获取对应条目。")
    if reply.get("needs_local_identity"):
        hints.append(LOCAL_LOOKUP_HINT)
    if any(r["status"] == "file_unavailable" for r in out):
        hints.append(RECOVER_PDF)
    if any(r["status"] == "oa_failed" for r in out):
        hints.append(NEXT_FOR["oa_failed"])
    if any(r["status"] == "download_failed" for r in out):
        hints.append("download_failed：已有人应助但下载中断，运行 kytdl retry <id> 重试；连续 2 次仍失败再告诉用户")
    if any(r.get("reason") == "daily_cap_reached" for r in out):
        hints.append("daily_cap_reached：立即向用户询问各行 prompt；同意具体新上限后运行 confirmation_command，再继续 watch")
    if batch_id and any(r["status"] == "needs_points" and r.get("reason") != "daily_cap_reached" for r in out):
        hints.append("needs_points：先运行 kytdl confirm %s 看预览，告诉用户要花多少积分；同意后加 --confirmed" % batch_id)
    if any(r["status"] == "needs_check" for r in out):
        hints.append("needs_check：kytdl text <id> --json 读取本地 Markdown，有疑点 kytdl pages <id> 看首页图。先检查 review_blockers；科研通文件用 kytdl verify <id> --doi ... --title-file ... --confirmed（Markdown 证据需 --evidence markdown --sha256 ...）；"
                     "免费全文文件由 AI 比对首页标题/作者：同一篇 kytdl resolve <id> keep --confirmed，不是 request --confirmed（改走科研通）")
    if any(r["status"] in ("waiting_answer", "downloading", "adopting", "screening", "publishing", "requesting") for r in out):
        hints.append("仍在进行的条目会在后台继续；结果出来后用 kytdl inbox 查看并告诉用户")
    return dict(ok=not need, batch_id=batch_id, skipped_duplicates=skipped, papers=out, next=hints), (NEEDS if need else OK)


def parse_rewards(values, ids):
    """Resolve a common amount and per-paper overrides against the selected IDs before any requeue."""
    rewards = {}
    common = None
    for value in values or []:
        key, sep, number = value.partition("=")
        amount = int(number if sep else value)
        if sep:
            key = key.strip()
            if key not in ids:
                raise ValueError("--reward 中的条目不在本次选择内，请核对条目 ID 和 --ids")
            if key in rewards and rewards[key] != amount:
                raise ValueError("同一条目指定了不同的悬赏积分")
            rewards[key] = amount
        else:
            if common is not None and common != amount:
                raise ValueError("统一悬赏只能指定一个金额，逐篇指定请用 --reward ID=N")
            common = amount
    if common is not None:
        for iid in ids:
            rewards.setdefault(iid, common)
    return rewards


def cmd_confirm(client, args):
    """Preview (default) or, with --confirmed, confirm the 科研通 requests of a batch; a paper id whose publish stopped
    on a raised minimum reward is re-queued with --reward first."""
    st = client.state()
    batch_id = args.target
    ids = [i.strip() for i in args.ids.split(",")] if args.ids is not None else None
    if ids is not None and not all(ids):
        raise ValueError("--ids 不可包含空条目，请用逗号分隔条目 ID")
    paper = next((i for i in st["items"] if i["id"] == args.target), None)
    if paper is not None:
        if ids is not None and ids != [paper["id"]]:
            raise ValueError("单篇确认的 --ids 与目标条目不一致")
        if not args.reward:
            return dict(ok=False, error="请用 --reward 指定新的悬赏（例如科研通要求的最低悬赏）"), BUSINESS
        ids = [paper["id"]]
    elif args.reward and ids is None:
        # Bind the amount to exactly the recommended rows shown by the service.
        batch = next((b for b in st.get("batches", []) if b["id"] == batch_id), None)
        if not batch:
            raise ValueError("未找到该导入记录")
        ids = [r["id"] for r in batch["items"] if r["checked"]]
    rewards = parse_rewards(args.reward, ids) if args.reward else None
    if paper is not None:
        reward = rewards[paper["id"]]
        if not args.confirmed:
            return dict(ok=False, error="将撤回该条并以 %s 积分重新求助：告诉用户后加 --confirmed" % reward, id=paper["id"], reward=reward), BUSINESS
        if paper.get("request_confirmed") or (paper.get("stage") == "attention"):
            client.post("/api/mcp/requeue", {"id": paper["id"], "reward": reward, "confirmed": True})
            st = client.state()
            paper = next(i for i in st["items"] if i["id"] == paper["id"])
        batch_id = paper.get("batch_id")
        if not batch_id:
            return dict(ok=False, error="该条目不在任何导入清单中，无法确认"), BUSINESS
    action = "single" if paper is not None else ("confirm" if args.confirmed else "preview")
    preview = client.post("/api/mcp/confirm-preview", {"batch_id": batch_id, "item_ids": ids, "rewards": rewards,
                                                      "cli_action": action, "preview_id": args.preview_id})
    rows = [dict(r, title=r["title"] or r["doi"]) for r in preview["items"]]
    if not args.confirmed:
        return dict(ok=False, error="预览：共 %d 篇、%d 积分（现有 %s）。告诉用户，同意后加 --confirmed" % (len(rows), preview["estimated_points"], preview.get("points_now")),
                    batch_id=batch_id, papers=rows, estimated_points=preview["estimated_points"],
                    preview_id=preview.get("preview_id"), expires_in=preview.get("expires_in")), BUSINESS
    done = client.post("/api/mcp/confirm", {"batch_id": batch_id, "item_ids": [r["id"] for r in rows],
                                            "rewards": {r["id"]: r["reward"] for r in rows},
                                            "confirm_token": preview["confirm_token"], "confirmed": True})
    return dict(ok=True, batch_id=batch_id, confirmed=done.get("confirmed"), estimated_points=done.get("estimated_points"),
                next="kytdl wait %s --until done 或稍后 kytdl inbox" % (ids[0] if ids and len(ids) == 1 else batch_id)), OK


def cmd_inbox(client, args):
    ack = [int(s) for s in args.ack_seq.split(",")] if args.ack_seq else ("last_page" if args.ack else None)
    reply = client.post("/api/mcp/inbox", {"ack": ack, "all": args.all, "before": args.before,
                                          "limit": args.limit, "remember": ack is None})
    rows = [dict(seq=e["seq"], time=e["time"][5:16], kind=e["kind"], message=e["message"], id=e.get("item_id") or e.get("batch_id"))
            for e in reply["entries"]]
    return dict(ok=True, results=rows, unread=reply["unread"], next_before=reply.get("next_before"),
                acknowledged=reply.get("acknowledged", 0)), OK


def read_title(args):
    """--title, or --title-file PATH / - (stdin): cmd.exe splits quoted titles with spaces or colons (report 2026-11-10)."""
    if args.title_file:
        text = sys.stdin.read() if args.title_file == "-" else Path(args.title_file).read_text(encoding="utf-8-sig")
        return " ".join(text.split())
    if args.title:
        return args.title
    raise ValueError("请用 --title 或 --title-file 给出你在 PDF 上读到的标题")


def cmd_verify(client, args):
    pages = [int(p) for p in (args.pages or "1").split(",") if p.strip()]
    reply = client.post("/api/mcp/ai-verify", {"id": args.id, "doi": args.doi, "title": read_title(args), "pages": pages,
                                             "confirmed": args.confirmed, "evidence": args.evidence, "sha256": args.sha256,
                                             "document_version": args.document_version})
    if reply.get("passed") and reply.get("via") != "oa":
        reply = dict(reply, next="后台会自动采纳；kytdl wait %s --until done 或稍后 kytdl inbox" % args.id)
    return dict(reply, ok=reply.get("passed", False)), OK if reply.get("passed") else BUSINESS


def cmd_pages(client, args):
    """Render PDF pages to PNG so the AI can look at them before `kytdl verify`."""
    pages = [int(p) for p in (args.pages or "1").split(",") if p.strip()]
    reply = client.post("/api/mcp/render", {"id": args.id, "pages": pages})
    return dict(ok=True, id=reply["id"], images=[dict(page=p["page"], path=p["path"]) for p in reply["pages"]]), OK


def cmd_text(client, args):
    pages = [int(p.strip()) for p in args.pages.split(",") if p.strip()] if args.pages else None
    return client.post("/api/mcp/text", dict(id=args.id, pages=pages, engine=args.engine)), OK


def cmd_validate_md(client, args):
    from ablesci.papers.md_validation import validate_batch
    result = validate_batch(args.folder, args.references, args.output, engine=args.engine, baseline=args.baseline)
    return result, OK if result["ok"] else BUSINESS


def cmd_benchmark_md(client, args):
    from ablesci.papers.md_benchmark import benchmark
    result = benchmark(args.folder, args.references, args.output, args.runs)
    return result, OK if result["ok"] else BUSINESS


def cmd_challenge_md(client, args):
    from ablesci.papers.md_challenges import challenge
    return challenge(args.output), OK


def cmd_zotero(client, args):
    if args.mode in ("on", "off"):
        rules = ("开启 Zotero 联动：下载前查询本地个人库，下载核对通过后自动入库；需要 Zotero 打开及对应 API 可用。" if args.mode == "on" else
                 "关闭 Zotero 联动：不再查询库存或自动入库，已有文献保持不变。")
        if not args.confirmed:
            return dict(ok=False, rules=rules, next="向用户说明查询和入库两个作用，用户同意后加 --confirmed"), BUSINESS
        body = dict(enabled=args.mode == "on", confirmed=True)
        if args.mode == "on":
            body.update(check=True, save=True)
        if args.collection is not None:
            body["collection"] = args.collection
        return client.post("/api/mcp/zotero-settings", body), OK
    if args.mode == "find" and not args.doi:
        raise ValueError("请指定要查询的 DOI")
    result = client.post("/api/mcp/zotero-find" if args.mode == "find" else "/api/mcp/zotero-status", {"doi": args.doi} if args.mode == "find" else {})
    return result, OK if result.get("ok") else BUSINESS


def cmd_login(client, args):
    """Open the 科研通 login window (the only window the CLI ever opens: captcha / WeChat need the person)."""
    client.post("/api/browser", {"action": "login", "use_saved": True})
    return dict(ok=True, opened=True, next="请用户在弹出的窗口中完成登录（验证码 / 微信），然后运行 kytdl sync"), OK


def cmd_sync(client, args):
    """Read-only sync of the own-requests list now (instead of waiting for the next scheduled check)."""
    client.post("/api/monitor", {"sync_now": True})
    return dict(ok=True, started=True, next="几秒后用 kytdl inbox 或 kytdl status 查看"), OK


def cmd_resolve(client, args):
    """A free full-text file under review: keep it as the result, or send the paper to 科研通 (the file stays on disk).
    Only after the user agreed (the AI showed what the first page says); request spends nothing by itself."""
    if not args.confirmed:
        return dict(ok=False, error="先看首页图（kytdl pages），确认是不是同一篇后加 --confirmed", id=args.id, decision=args.decision), BUSINESS
    reply = client.post("/api/oa-accept" if args.decision == "keep" else "/api/oa-discard", {"id": args.id, "confirmed": True})
    if args.decision == "keep" and (reply or {}).get("needs_evidence"):
        return dict(ok=True, id=args.id, decision="keep", needs_evidence=True,
                    next="文件已保留。任务交付和归档仍需核对首页，使用 kytdl verify 提交实读 DOI、题名和 text 的 SHA256"), NEEDS
    nxt = "kytdl result %s 取路径" % args.id if args.decision == "keep" else "回到求助队列：kytdl confirm <batch_id> 预览积分"
    return dict(ok=True, id=args.id, decision=args.decision, next=nxt), OK


def cmd_retry(client, args):
    """Retry an answered file. Potential high-speed charges are checked against the current spending limits."""
    item = next((i for i in client.state().get("items") or [] if i["id"] == args.id), None)
    if not item:
        return dict(ok=False, error="未找到条目：" + args.id), BUSINESS
    if item.get("pdf") or item.get("stage") not in ("attention", "fulfilled") or not item.get("download_failure"):
        return dict(ok=False, id=args.id, stage=item.get("stage"), error="这篇没有停在下载失败，不需要重试",
                    next="kytdl result %s 看当前状态" % args.id), BUSINESS
    try:
        client.post("/api/browser", {"action": "download", "id": args.id, "mcp_call": True})
    except ApiError as exc:
        return dict(ok=False, id=args.id, error=str(exc), next="有其他网页操作在进行，1–2 分钟后再运行 kytdl retry %s" % args.id), BUSINESS
    return dict(ok=True, id=args.id, retrying=True, next="kytdl watch %s --json 跟进（或稍后 kytdl inbox）" % args.id), OK


def parser():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", help="machine-readable output")
    p = argparse.ArgumentParser(prog="kytdl", description="Local 科研通 literature helper CLI. Never changes 科研通 state itself; "
                                "`ai on --confirmed` lets the app's background flow spend points within the shown limits.")
    from ablesci.server.app_info import APP_VERSION
    p.add_argument("--version", action="version", version="kytdl " + APP_VERSION)
    sub = p.add_subparsers(dest="command", required=True)
    from ablesci.cli import addons
    s = sub.add_parser("addons", parents=[common], help="list optional components or install one explicitly")
    s.add_argument("action", nargs="?", choices=("list", "install"), default="list")
    s.add_argument("addon", nargs="?", choices=("codex", *addons.WORKERS))
    s.set_defaults(run=addons.run)
    research.commands(sub, common, cmd_research)
    sub.add_parser("status", parents=[common]).set_defaults(run=cmd_status)
    s = sub.add_parser("check", parents=[common], help="read-only Crossref/PubMed existence and original citation check; never spends points")
    s.add_argument("target", help="item ID or DOI")
    s.add_argument("--title-file", help="original cited title for a standalone DOI; - reads stdin")
    s.set_defaults(run=cmd_check)
    s = sub.add_parser("import", parents=[common], help="import references (file or - for stdin); starts free-source screening only")
    s.add_argument("source")
    s.set_defaults(run=cmd_import)
    s = sub.add_parser("search", parents=[common], help="search OpenAlex (or PubMed with --source pubmed); no download or import")
    s.add_argument("query")
    s.add_argument("--cursor", default="*")
    s.add_argument("--year-from", type=int)
    s.add_argument("--year-to", type=int)
    s.add_argument("--open-access", action="store_true")
    s.add_argument("--page-size", type=int, default=50)
    s.add_argument("--mode", choices=["keyword", "exact", "semantic"], default="keyword")
    s.add_argument("--source", choices=["openalex", "pubmed"], default="openalex")
    s.set_defaults(run=cmd_search)
    s = sub.add_parser("library", help="search the local PDF library or backfill verified historical PDFs")
    library = s.add_subparsers(dest="library_command", required=True)
    s = library.add_parser("find", parents=[common], help="query by DOI, title, keyword or year")
    s.add_argument("query", nargs="?", default="", help="keyword or DOI")
    s.add_argument("--doi", default="", help="exact DOI")
    s.add_argument("--title", default="", help="title keywords")
    s.add_argument("--year", type=int)
    s.add_argument("--limit", type=int, default=50)
    s.set_defaults(run=cmd_library)
    s = library.add_parser("backfill", parents=[common], help="preview or copy verified historical PDFs into the library")
    mode = s.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", dest="apply", action="store_false", help="preview without writing (default)")
    mode.add_argument("--apply", action="store_true", help="copy eligible PDFs and update the library index")
    s.set_defaults(run=cmd_library, apply=False)
    s = sub.add_parser("oa", parents=[common], help="look up (or with --download fetch) the open-access PDF of a DOI")
    s.add_argument("doi")
    s.add_argument("--download", action="store_true")
    s.set_defaults(run=cmd_oa)
    s = sub.add_parser("batch", parents=[common])
    s.add_argument("id", nargs="?", default="")
    s.set_defaults(run=cmd_batch)
    s = sub.add_parser("events", parents=[common])
    s.add_argument("-n", type=int, default=20)
    s.set_defaults(run=cmd_events)
    s = sub.add_parser("monitor", parents=[common])
    s.add_argument("mode", nargs="?", choices=["on", "off", "status"], default="status")
    s.set_defaults(run=cmd_monitor)
    s = sub.add_parser("wait", parents=[common], help="long poll until a batch/paper reaches a state")
    s.add_argument("id")
    s.add_argument("--until", required=True, help="comma list, e.g. awaiting_confirmation,done or downloaded")
    s.add_argument("--timeout", type=int, default=60, help="seconds, max 600")
    s.set_defaults(run=cmd_wait)
    s = sub.add_parser("open", parents=[common], help="open a downloaded PDF (or --folder) for the person")
    s.add_argument("id")
    s.add_argument("--folder", action="store_true")
    s.set_defaults(run=cmd_open)
    s = sub.add_parser("email", parents=[common], help="optional contact e-mail for free full-text lookups (Unpaywall); '' clears it")
    s.add_argument("address", nargs="?", default=None)
    s.set_defaults(run=cmd_email)
    s = sub.add_parser("doctor", parents=[common], help="check the installation (Python, packages, browser, data folder)")
    s.set_defaults(run=cmd_doctor)
    s = sub.add_parser("stop", parents=[common], help="stop the background service")
    s.set_defaults(run=cmd_stop)
    s = sub.add_parser("autostart", parents=[common], help="start the background service with Windows (on/off/status)")
    s.add_argument("mode", nargs="?", default="status", choices=("status", "on", "off"))
    s.set_defaults(run=cmd_autostart)
    s = sub.add_parser("start", parents=[common], help="start the background service (no window) if it is not running")
    s.set_defaults(run=cmd_start)
    s = sub.add_parser("get", parents=[common], help="AI workflow: import a list (file, - for stdin, or DOIs/text) and wait for results")
    s.add_argument("source", help="file, '-' for stdin, or the references / DOIs themselves")
    s.add_argument("--wait", type=int, default=GET_WAIT_DEFAULT, help="seconds to wait for results, max 600 (the rest continues in the background)")
    s.add_argument("--no-wait", action="store_true", help="return at once; follow with watch or task watch for a task")
    task_options(s)
    s.set_defaults(run=cmd_get, allow_text=True)
    s = sub.add_parser("task", parents=[common], help="create, follow, review and export a persistent literature task")
    s.add_argument("action", choices=("create", "list", "status", "watch", "review", "resume", "budget", "export"))
    s.add_argument("target", nargs="?", help="input for create, otherwise task id")
    task_options(s)
    s.add_argument("--timeout", type=int, default=3600)
    s.add_argument("--interval", type=int, default=5)
    s.add_argument("--confirmed", action="store_true", help="the person agreed to this budget change")
    s.set_defaults(run=cmd_task)
    s = sub.add_parser("watch", parents=[common], help="event stream: one line per change of a batch or paper until all are final (run in the background)")
    s.add_argument("id", help="batch id (from kytdl get --no-wait) or one paper id")
    s.add_argument("--timeout", type=int, default=3600, help="seconds, max 6 hours (default 1 hour)")
    s.add_argument("--interval", type=int, default=3, help="seconds between checks (min 2)")
    s.set_defaults(run=cmd_watch)
    s = sub.add_parser("confirm", parents=[common], help="preview, or with --confirmed confirm, the 科研通 requests of a batch (or re-request one paper with --reward)")
    s.add_argument("target", help="batch id, or a paper id that stopped on a raised minimum reward")
    s.add_argument("--ids", help="comma list of paper ids (default: the recommended rows)")
    s.add_argument("--preview-id", help="use exactly the approved preview, required if there are competing previews")
    s.add_argument("--reward", action="append", help="N for all chosen papers, or ID=N; repeatable")
    s.add_argument("--confirmed", action="store_true", help="the user has seen the preview and agreed")
    s.set_defaults(run=cmd_confirm)
    s = sub.add_parser("inbox", parents=[common], help="results not yet told to the user (--ack marks them as told)")
    a = s.add_mutually_exclusive_group()
    a.add_argument("--ack", action="store_true", help="acknowledge only the last page shown")
    a.add_argument("--ack-seq", help="comma-separated message numbers already relayed")
    s.add_argument("--before", type=int, help="fetch messages older than this sequence number")
    s.add_argument("--limit", type=int, default=100)
    s.add_argument("--all", action="store_true", help="include results already told")
    s.set_defaults(run=cmd_inbox)
    s = sub.add_parser("verify", parents=[common], help="verify an OA PDF locally or report the DOI and title on a website answer")
    s.add_argument("id")
    s.add_argument("--doi", required=True)
    s.add_argument("--title", help="the title as read on the PDF")
    s.add_argument("--title-file", help="read the title from a UTF-8 file, or - for stdin (safer under cmd.exe)")
    s.add_argument("--pages", default="1", help="pages you looked at, e.g. 1,2")
    s.add_argument("--evidence", choices=("pages", "markdown"), default="pages", help="original page images, or local kytdl text evidence")
    s.add_argument("--sha256", help="required for OA or Markdown: hash from kytdl text")
    s.add_argument("--document-version", choices=("acceptedVersion", "submittedVersion"), help="AI reviewed a manuscript's version and will disclose it; does not override a different DOI")
    s.add_argument("--confirmed", action="store_true", help="you really read the PDF or its local Markdown evidence")
    s.set_defaults(run=cmd_verify)
    s = sub.add_parser("pages", parents=[common], help="render PDF pages to PNG files (look at them before kytdl verify)")
    s.add_argument("id")
    s.add_argument("--pages", default="1", help="e.g. 1,2 (first 3 pages at most)")
    s.set_defaults(run=cmd_pages)
    s = sub.add_parser("text", parents=[common], help="export local PDF review Markdown with page numbers and hash; no upload or model download")
    s.add_argument("id")
    s.add_argument("--pages", default=None, help="first three pages by default, e.g. 1,2")
    s.add_argument("--engine", choices=("pymupdf", "pymupdf4llm"), default="pymupdf")
    s.set_defaults(run=cmd_text)
    s = sub.add_parser("validate-md", parents=[common], help="offline PDF folder -> full Markdown -> software review -> AI backlog; no website actions")
    s.add_argument("folder")
    s.add_argument("--references", required=True, help="independently prepared JSON records: file, doi, title, metadata")
    s.add_argument("--output", required=True, help="new output folder outside the source folder")
    s.add_argument("--baseline", help="optional frozen direct-PDF baseline JSON, used only for comparison")
    s.add_argument("--engine", choices=("pymupdf", "pymupdf4llm"), default="pymupdf")
    s.set_defaults(run=cmd_validate_md)
    s = sub.add_parser("benchmark-md", parents=[common], help="paired offline timing: direct PDF, conversion plus Markdown audit, cached Markdown audit")
    s.add_argument("folder")
    s.add_argument("--references", required=True)
    s.add_argument("--output", required=True)
    s.add_argument("--runs", type=int, default=3)
    s.set_defaults(run=cmd_benchmark_md)
    s = sub.add_parser("challenge-md", parents=[common], help="fictional labelled positive/negative cases and title-threshold sweep; offline only")
    s.add_argument("--output", required=True)
    s.set_defaults(run=cmd_challenge_md)
    s = sub.add_parser("zotero", parents=[common], help="local inventory status/find, or explicitly confirmed integration settings; on enables both lookup and post-download save")
    s.add_argument("mode", nargs="?", choices=("status", "find", "on", "off"), default="status")
    s.add_argument("doi", nargs="?")
    s.add_argument("--collection", help="existing collection for post-download save; unchanged if omitted")
    s.add_argument("--confirmed", action="store_true", help="user agreed to the lookup and save settings")
    s.set_defaults(run=cmd_zotero)
    s = sub.add_parser("resolve", parents=[common], help="free full-text file under review: keep it, or request it on 科研通 instead")
    s.add_argument("id")
    s.add_argument("decision", choices=("keep", "request"))
    s.add_argument("--confirmed", action="store_true")
    s.set_defaults(run=cmd_resolve)
    s = sub.add_parser("retry", parents=[common], help="download an answered 科研通 file again after the download stopped")
    s.add_argument("id")
    s.set_defaults(run=cmd_retry)
    s = sub.add_parser("login", parents=[common], help="open the 科研通 login window for the user (captcha / WeChat)")
    s.set_defaults(run=cmd_login)
    s = sub.add_parser("sync", parents=[common], help="read-only sync of the own-requests list now")
    s.set_defaults(run=cmd_sync)
    s = sub.add_parser("ai", parents=[common], help="AI takeover: status | on [--auto-max N] [--daily-cap N] --confirmed | off")
    s.add_argument("mode", nargs="?", choices=["status", "on", "off"], default="status")
    s.add_argument("--auto-max", type=int, help="papers with a reward up to N points are requested without asking (0 = always ask)")
    s.add_argument("--daily-cap", type=int, help="daily spending cap in points")
    s.add_argument("--confirmed", action="store_true", help="the user has seen and agreed to the rules")
    s.set_defaults(run=cmd_ai)
    s = sub.add_parser("result", parents=[common])
    s.add_argument("id")
    s.set_defaults(run=cmd_result)
    return p


def main(argv=None, client=None):
    args = parser().parse_args(argv)
    try:
        data, code = args.run(client or Client(), args)
    except ServiceDown as exc:
        data, code = dict(ok=False, error=str(exc), reason="service_not_running"), DOWN
    except ApiError as exc:
        data, code = dict(ok=False, error=str(exc), reason=exc.reason or "error"), DENIED if exc.permission else BUSINESS
    except (ValueError, KeyError, OSError) as exc:
        data, code = dict(ok=False, error=str(exc) or type(exc).__name__), BUSINESS
    if args.json:
        data.setdefault("ok", code == OK)
        print(json_text(dict(data, exit=code)))
    elif code != OK and data.get("error"):
        print(data["error"], file=sys.stderr)
        extra = {k: v for k, v in data.items() if k not in ("error", "ok")}
        if extra:
            render(extra)
    else:
        full = args.command == "research" and args.action in ("read", "find", "extract", "notes", "tables", "ocr")
        render({k: v for k, v in data.items() if k != "ok"}, full=full)
    return code


def safe_output():
    """Output encoding. A pipe or file (how an AI harness reads kytdl) gets UTF-8, so Chinese text is never garbled
    (report 2026-11-10: GBK pipes showed only replacement characters); an interactive console keeps its own encoding so
    it displays correctly. KYTDL_ENCODING overrides both. Nothing ever crashes on an unencodable character."""
    import os
    forced = os.environ.get("KYTDL_ENCODING", "").strip()
    for stream in (sys.stdout, sys.stderr):
        try:
            tty = stream.isatty()
        except (AttributeError, ValueError):
            tty = False
        try:
            if forced:
                stream.reconfigure(encoding=forced, errors="replace")
            elif not tty:
                stream.reconfigure(encoding="utf-8", errors="replace")
            else:
                stream.reconfigure(errors="replace")
        except (AttributeError, ValueError, LookupError):
            pass


def json_text(data):
    """JSON in the console's own encoding (callers decode with it, e.g. GBK here); a character that encoding cannot
    hold is written as a JSON \\u escape, so the output always parses. Real 2026-11-09: a title with 'ł' crashed it."""
    text = json.dumps(data, ensure_ascii=False)
    encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
    try:
        text.encode(encoding)
        return text
    except (UnicodeEncodeError, LookupError):
        pass
    out = []
    for ch in text:
        try:
            ch.encode(encoding)
            out.append(ch)
        except (UnicodeEncodeError, LookupError):
            out.append(json.dumps(ch)[1:-1])
    return "".join(out)


if __name__ == "__main__":
    safe_output()
    sys.exit(main())
