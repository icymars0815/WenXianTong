"""Request pipeline: stage derivation, gate and next-step planning (pure) plus a small scheduler.
The scheduler only enqueues steps that need no user decision, one at a time, through the serial browser agent."""
import threading
import time
from ablesci.system import applog
from datetime import datetime, timedelta

from ablesci.papers import local_library, oa_fetch
from ablesci.flow import settings as app_settings, task_budget, lookups
from ablesci.flow.core import doi_value, now as clock, review_blockers, item_retracted
from ablesci.papers.metadata import verify_with_metadata, fetch_metadata
from ablesci.flow.ratelimit import PublishLimiter
from ablesci.website.rejection_policy import rejection_decision
from ablesci.website import publish_policy as pp

PIPELINE_RULES_VERSION = "2026-10-19-p1"

# Status strings of the 科研通 "我的求助" list (docs/ABLESCI_RULES_FINDINGS.md); any other non-empty status becomes
# stage "attention" (never guessed).
DONE = ("已完结", "已采纳", "已关闭", "关闭")
WAITING = ("求助中",)      # 科研通 "我的求助" filter: 全部/求助中/待确认/已完结/已关闭
FULFILLED = ("待确认",)
GATE_STAGES = ("fulfilled", "downloading", "awaiting_decision")
GATE_TEXT = "需先处理已收到的应助，才能继续求助"


def _time(value):
    try:
        return datetime.fromisoformat(value) if value else None
    except (TypeError, ValueError):
        return None


def _later(a, b):
    """True if timestamp a is after b; unparsable values count as not later."""
    ta, tb = _time(a), _time(b)
    try:
        return bool(ta and tb and ta > tb)
    except TypeError:
        return False


def stage_of(item):
    if item.get("source") == "demo":
        return "demo"
    status, site = item.get("status"), (item.get("website_status") or "").strip()
    actions = [(item.get(k) or {}).get("status") for k in ("publish_action", "adopt_action", "reject_action")]
    published = actions[0] == "confirmed"
    if actions[1] == "confirmed" or site in DONE:
        return "done"
    if status == "attention" or any(a in ("attempted", "uncertain") for a in actions):
        return "attention"
    if site and site not in DONE + WAITING + FULFILLED:
        return "attention"
    if item.get("done_via") in ("oa", "local_library") and item.get("pdf"):
        return "done"
    if status == "oa_review" and item.get("pdf") and item.get("source") == "import":
        return "oa_review"   # open-access file whose identity check was not a full match: waits for the user, blocks nothing
    if status == "downloading":
        return "downloading"
    website = item.get("source") == "website" and item.get("owned") and item.get("assist_url")
    if status == "rejected" and item.get("rejected_at") and website:
        fresh = _later(item.get("website_status_time"), item["rejected_at"])
        return "fulfilled" if fresh and site in FULFILLED else "submitted"
    if item.get("pdf") and website and actions[2] != "confirmed":
        return "awaiting_decision"
    if item.get("rejected_at") and website:
        # After a confirmed rejection wait for a fresh sync before trusting an older "fulfilled" status.
        fresh = _later(item.get("website_status_time"), item["rejected_at"])
        return "fulfilled" if fresh and site in FULFILLED else "submitted"
    if site in FULFILLED:
        return "fulfilled"
    if site in WAITING or published:
        return "submitted"
    if item.get("assist_url") and not site:
        return "attention"   # synced request without a readable status
    return "queued"


def retry_waiting(item, when):
    """True while a download is in automatic retry and its next attempt is not due yet (it blocks nothing else)."""
    if item.get("status") != "retrying":
        return False
    at = _time((item.get("download_retry") or {}).get("next_at"))
    try:
        return bool(at and when and at > when)
    except TypeError:
        return False


def retry_due_items(items, when):
    return [i for i in sorted(items, key=lambda i: i.get("created", "")) if i.get("status") == "retrying"
            and stage_of(i) == "fulfilled" and not retry_waiting(i, when)]


# publish_stop kinds that describe the account or the whole site, not one paper: they keep holding every publish.
ACCOUNT_STOP_KINDS = ("restricted", "daily_limit", "email_unverified", "rules_required")


GENERIC_HOLD_MINUTES = 30


def blocks_all_publishing(item, when=None):
    """An attention item normally blocks only itself. It holds every other publish only when its failure is account-wide:
    a known account-level publish stop, or - for GENERIC_HOLD_MINUTES only - a browser failure without a per-paper publish
    check (login lost, network). The time limit keeps one stale error from stalling the queue (real 2026-11-02)."""
    if stage_of(item) != "attention" or item.get("source") != "import":
        return False
    kind = (item.get("publish_check") or {}).get("kind")
    if kind:
        return kind in ACCOUNT_STOP_KINDS
    if (item.get("publish_action") or {}).get("status") is not None or item.get("request_confirmed") is not True or item.get("publish_blocked"):
        return False
    failed = _time(item.get("updated"))
    try:
        return bool(failed and when and (when - failed).total_seconds() < GENERIC_HOLD_MINUTES * 60)
    except TypeError:
        return False


def publish_retry_waiting(item, when):
    """True while a transient publish problem (e.g. the site lookup returned 'undefined') waits for its next attempt."""
    at = _time((item.get("publish_retry") or {}).get("next_at"))
    try:
        return bool(at and when and at > when)
    except TypeError:
        return False


def item_reward(item, prefs, points):
    from ablesci.flow import intake
    return item.get("request_reward") or intake.default_reward(prefs, points)


def pending_answer(item):
    """A known answer for an owned request still needs a decision, even after a local download failure."""
    if item.get("source") != "website" or not item.get("owned"):
        return False
    status = (item.get("website_status") or "").strip()
    if status in DONE or (item.get("adopt_action") or {}).get("status") == "confirmed":
        return False
    stage = stage_of(item)
    # The listing can still show the answer just rejected. A newer arrival or a new local transfer reopens the gate.
    if item.get("rejected_at") and (status not in FULFILLED or not _later(item.get("website_status_time"), item["rejected_at"])):
        return item.get("status") != "rejected" and (
            stage == "downloading" or bool(item.get("pdf") or item.get("download_file_url")))
    if status in FULFILLED or stage in GATE_STAGES:
        return True
    return stage == "attention" and bool(
        item.get("pdf") or item.get("download_file_url") or item.get("download_attempts") or item.get("download_failure"))


def site_gate_ack_pending(account):
    return bool(account.get("site_gate_ack_required") and account.get("site_gate")
                and not _later(account.get("last_sync_success_time"), account["site_gate"]))


def gate(items, account=None):
    for item in items:
        if pending_answer(item):
            return dict(blocked=True, item_id=item["id"], reason=GATE_TEXT + "（请先处理" + _title(item) + "）")
    account = account or {}
    if account.get("site_gate_sync_issue"):
        return dict(blocked=True, item_id=None, reason=GATE_TEXT + "（" + account["site_gate_sync_issue"] + "）")
    if account.get("site_gate") and not _later(account.get("last_sync_success_time"), account["site_gate"]):
        if site_gate_ack_pending(account):
            reason = "请在科研通确认提示，处理应助后手动同步"
        else:
            reason = account.get("site_gate_sync_issue") or "科研通已拒绝本次提交，请同步最新状态"
        return dict(blocked=True, item_id=None, reason=GATE_TEXT + "（" + reason + "）")
    return dict(blocked=False, item_id=None, reason="")


def account_publish_gate(data, account_id):
    items = (item for item in data["items"] if item.get("account_id", "default") == account_id)
    return gate(items, data.get("account_metrics", {}).get(account_id, {}))

def acquisition_state(item, blocked_gate=None):
    """Describe progress without treating an OA failure or site block as final acquisition failure.

    A closed site record alone does not identify whether it expired unanswered;
    that remains unresolved until the site's outcome is verified.
    """
    stage = stage_of(item)
    status = (item.get("website_status") or "").strip()
    if item.get("pdf"):
        if stage == "done":
            from ablesci.flow.fulfillment import evidence_problem
            if issue := evidence_problem(item):
                return dict(code="file_needs_review", label=issue)
        if stage != "done" and (stage == "oa_review" or (item.get("verification") or {}).get("status") not in (None, "identity_match")):
            return dict(code="file_needs_review", label="文件待核对")
        return dict(code="file_available", label="已获得文件")
    if status in ("已关闭", "关闭"):
        return dict(code="closed_unverified", label="求助已关闭，结果待核实")
    if stage == "done":
        return dict(code="completed_without_file", label="求助已完结，文件未取得")
    if stage in ("fulfilled", "downloading", "awaiting_decision"):
        return dict(code="answer_available", label="已收到应助，待下载或处理")
    if stage == "submitted":
        return dict(code="waiting_answer", label="求助中，等待应助")
    if stage == "attention":
        return dict(code="needs_review", label="状态需核实")
    if item.get("request_confirmed") is True and (blocked_gate or {}).get("blocked"):
        return dict(code="blocked", label="先处理收到的应助，再发这条", blocking_item_id=blocked_gate.get("item_id"))
    if item.get("request_confirmed") is True:
        return dict(code="waiting_to_publish", label="已确认求助，等待发布")
    if (item.get("oa_check") or {}).get("status") in ("not_oa", "failed", "needs_human", "skipped"):
        return dict(code="oa_unavailable", label="没找到免费全文，可以去科研通求助")
    return dict(code="pending", label="待处理")


def step(action, item=None, label="", requires_user=False, reason=""):
    return dict(action=action, item_id=item["id"] if item else None, label=label, requires_user=requires_user, reason=reason)


def _title(item):
    return "《" + (item.get("title") or item.get("doi") or "?")[:40] + "》"


def rules_ok(prefs, key):
    return bool(prefs.get(key)) and prefs.get("pipeline_rules_version") == PIPELINE_RULES_VERSION


def _auto_adopt_ok(item, prefs):
    v = item.get("verification") or {}
    return (not item_retracted(item) and not review_blockers(v) and rules_ok(prefs, "pipeline_auto_adopt") and v.get("status") == "identity_match" and bool(v.get("sha256"))
            and (v.get("bibliography") or {}).get("status") == "match" and not item.get("adopt_action")
            and rejection_decision(item, prefs)["eligible"])


def ai_adopt_ok(item):
    """AI-assisted adoption (user 2026-11-05 / 2026-11-09): the local check was not a full match, but the AI read the
    PDF itself and submitted the DOI and title it saw (McpApi.do_ai_verify). Only valid for the exact file it read
    (sha256), an exact DOI match, and never when the bibliographic check says the paper is a different one."""
    v, a = item.get("verification") or {}, item.get("ai_verification") or {}
    target = doi_value(item.get("doi") or "")
    blocked = set(review_blockers(v))
    if a.get("document_version") in ("acceptedVersion", "submittedVersion"):
        blocked.discard("publication_version")
    if a.get("reviewed_title_critical") is True:
        blocked.discard("title_critical_difference")
    return (not item_retracted(item) and not blocked and a.get("status") == "passed" and bool(v.get("sha256")) and a.get("sha256") == v.get("sha256") and bool(target)
            and doi_value(a.get("doi") or "") == target and (v.get("bibliography") or {}).get("status") != "mismatch"
            and v.get("status") in ("identity_match", "review", "conflict") and not item.get("adopt_action"))


def local_match_ok(item):
    """AI takeover accepts a file whose local check stopped at "review" when the evidence is still strong (real cases
    2026-11-10: Carlson 2005 had a 100% title and a full bibliographic match but no DOI printed on its first pages):
    the checked file (sha256), no other DOI on the first pages, and either
      (a) title >= 90% and the bibliographic check (title, authors, abstract) fully matches, or
      (b) the target DOI is on the first pages, the bibliographic title matches and nothing contradicts it.
    Anything weaker (another DOI, a preprint, a differing abstract, an unreadable page) goes to the AI for review."""
    v, b = item.get("verification") or {}, (item.get("verification") or {}).get("bibliography") or {}
    target = doi_value(item.get("doi") or "")
    dois = {doi_value(d or "") for d in v.get("primary_dois") or []}
    if item_retracted(item) or review_blockers(v) or v.get("status") != "review" or not v.get("sha256") or not target or (dois - {target}) or item.get("adopt_action"):
        return False
    if (v.get("title_score") or 0) >= pp.TITLE_MIN * 100 and b.get("status") == "match":
        return True
    return (target in dois and b.get("title_status") == "match" and b.get("status") != "mismatch"
            and b.get("author_status") in ("match", "partial") and b.get("abstract_status") not in ("mismatch", "difference"))


def oa_auto_keep_ok(item):
    """AI takeover keeps a free full-text file whose check stopped at "review" only for missing details: the target DOI is
    on the first pages, the title matches, and nothing (other DOI, authors, abstract, bibliography) points elsewhere;
    or the same strong local evidence as local_match_ok."""
    v = item.get("verification") or {}
    b = v.get("bibliography") or {}
    if (item_retracted(item) or review_blockers(v) or not v.get("sha256") or (item.get("oa_check") or {}).get("file_unavailable")
            or any(b.get(k) in ("mismatch", "difference") for k in ("status", "title_status", "author_status", "abstract_status"))):
        return False
    target = doi_value(item.get("doi") or "")
    if stage_of(item) != "oa_review":
        return False
    strict = (bool(target) and v.get("status") == "review"
              and {doi_value(d or "") for d in v.get("primary_dois") or []} == {target}
              and (v.get("title_score") or 0) >= pp.TITLE_MIN * 100 and b.get("title_status") == "match")
    return strict or local_match_ok(item)


def _review_oa_copy(item, path, root, body):
    """Bind an explicit reading of an OA paper to the actual PDF, retaining the original checks."""
    from ablesci.flow.core import is_retracted
    from ablesci.papers import pdf_review
    from ablesci.website.reference_check import title_agrees

    v = item.get("verification") or {}
    b = v.get("bibliography") or {}
    doi = doi_value(item.get("doi") or "")
    title = " ".join(str(body.get("title") or "").split())
    digest = v.get("sha256")
    if (body.get("confirmed") is not True or body.get("evidence", "pages") not in ("pages", "markdown")
            or not isinstance(body.get("pages"), list) or 1 not in body["pages"]
            or body.get("document_version") or not digest or body.get("sha256") != digest):
        raise ValueError("请核对免费 PDF 首页并提交当前文件的 --sha256 和 --confirmed")
    if (not title or len(title) > 500 or not doi or doi_value(str(body.get("doi") or "")) != doi
            or doi_value(item.get("expected_doi") or doi) != doi or v.get("primary_dois") != [doi]):
        raise ValueError("请核对首页题名和唯一的目标 DOI")
    if (v.get("status") != "review" or review_blockers(v) or is_retracted(item.get("metadata_ref") or {}) is True
            or any(b.get(k) in ("mismatch", "difference") for k in ("status", "title_status", "author_status", "abstract_status"))):
        raise ValueError("书目、版本或文件存在其他疑点，不可用题名和 DOI 覆盖")
    references = [item.get("expected_title"), item.get("title"), (item.get("submitted_reference") or {}).get("title"),
                  (item.get("metadata_ref") or {}).get("title"), b.get("reference_title")]
    if any(ref and not title_agrees(ref, title) for ref in references):
        raise ValueError("所读题名与原始书目不符")
    # With DOI-only input during a metadata outage, also require the PDF's own full title.
    if not any(references):
        import pymupdf
        with pymupdf.open(path) as document:
            embedded = (document.metadata or {}).get("title")
        if not embedded or not title_agrees(title, embedded):
            raise ValueError("缺少可比对的完整题名，请核对出版记录")
    checked = pdf_review.verify_via_markdown(path, title, doi, root)
    if checked.get("sha256") != digest or checked["status"] != "identity_match" or review_blockers(checked):
        raise ValueError("PDF 内容、首页题名、DOI 或完整性复核未通过")
    return dict(status="passed", source="oa_review", time=clock(), sha256=digest, title=title, doi=doi,
                pages=[1], evidence=body.get("evidence", "pages"), title_score=checked["title_score"] / 100)


PREPRINT_PREFIXES = ("10.1101/", "10.21203/", "10.2139/ssrn", "10.48550/arxiv", "10.20944/preprints", "10.31219/osf", "10.22541/au",
                     "10.31234/osf", "10.26434/chemrxiv", "10.1002/essoar")
AI_REVIEW_ESCALATE_MINUTES = 15


def preprint_doi(item):
    """The first-page DOI that marks this file as a preprint of the target (bioRxiv, medRxiv, Research Square, SSRN, ...)."""
    target = doi_value(item.get("doi") or "")
    for d in (item.get("verification") or {}).get("primary_dois") or []:
        d = doi_value(d or "")
        if d and d != target and d.startswith(PREPRINT_PREFIXES):
            return d
    return ""


def automatic_pending(item, prefs, active):
    """Report a pending action only when the same item can enter the automatic decision path."""
    if (item.get("account_id", "default") != active or not app_settings.ai_takeover(prefs, active)
            or item.get("resume_required") or item.get("requires_preview") or item_retracted(item)):
        return False
    if stage_of(item) == "oa_review":
        return oa_auto_keep_ok(item)
    if (stage_of(item) != "awaiting_decision" or item.get("request_confirmed") is not True
            or not item.get("request_mcp_auto_publish") or item.get("publish_blocked")):
        return False
    forced = dict(prefs, pipeline_auto_adopt=True, pipeline_rules_version=PIPELINE_RULES_VERSION, rejection_mode="manual")
    return _auto_adopt_ok(item, forced) or ai_adopt_ok(item) or local_match_ok(item)


def ai_review_task(item, when=None):
    """Under AI takeover: the file this paper is waiting on needs the AI to look at it (the strong local rules could not
    decide). Returns dict(kind, since, minutes, escalate, next, hint) or None. Used by the inbox notice, `kytdl status`
    (needs_user), needs-attention and `kytdl watch`, so every place gives the same task (real gap, 2026-11-10)."""
    stage = stage_of(item)
    if stage == "awaiting_decision" and item.get("source") == "website" and item.get("request_confirmed") is True:
        forced = dict(pipeline_auto_adopt=True, pipeline_rules_version=PIPELINE_RULES_VERSION)
        if ai_adopt_ok(item) or local_match_ok(item) or _auto_adopt_ok(item, forced):
            return None
        iid = item["id"]
        nxt = ("kytdl pages %s --pages 1 -> 看图 -> 对得上: kytdl verify %s --doi <首页DOI> --title-file <标题文件> --confirmed；"
               "对不上或读不出: 告诉用户（驳回只由用户决定）" % (iid, iid))
    elif stage == "oa_review":
        if oa_auto_keep_ok(item):
            return None
        iid = item["id"]
        nxt = ("kytdl pages %s --pages 1 -> 看图 -> 标题/作者对得上: kytdl resolve %s keep --confirmed（保留）；"
               "不是这篇: kytdl resolve %s request --confirmed（改走科研通）；读不出才告诉用户" % (iid, iid, iid))
    elif (stage == "attention" and item.get("source") == "website" and item.get("download_failure") and not item.get("pdf")
          and item.get("request_confirmed") is True):
        # the answer is there but the download stopped: the AI retries it instead of leaving it stuck (real 2026-11-10)
        failure = item["download_failure"]
        when = when or datetime.now().astimezone()
        since = _time(failure.get("time"))
        minutes = int((when - since).total_seconds() // 60) if since else None
        return dict(kind="pending_ai_review", stage="download_failed", since=failure.get("time"), minutes=minutes,
                    escalate=minutes is not None and minutes >= AI_REVIEW_ESCALATE_MINUTES, preprint_doi="",
                    next="kytdl retry %s（重新下载；同一文件高速费只扣一次）；连续 2 次仍失败再告诉用户" % item["id"],
                    hint="下载未完成：%s%s" % (failure.get("label") or "", ("（%s）" % failure["cause"][:120]) if failure.get("cause") else ""))
    else:
        return None
    since = _time(item.get("checked_at"))
    when = when or datetime.now().astimezone()
    minutes = int((when - since).total_seconds() // 60) if since else None
    v = item.get("verification") or {}
    hint = "核对结果：%s（标题相似度 %s）" % (v.get("status"), v.get("title_score"))
    blockers = review_blockers(v)
    if blockers:
        hint = "需明确处理：%s；%s" % ("、".join(blockers), v.get("reason") or "禁止自动完成")
        if set(blockers) <= {"publication_version", "title_critical_difference"}:
            nxt = ("kytdl text %s --json，再 kytdl pages %s 看原图；由 AI 核对是否同篇及版本。DOI/标题与目标相同且可采用时，"
                   "verify 提交原图读到的完整标题（含关键数字/否定词）；如为稿件版本加 --document-version acceptedVersion 或 submittedVersion，并向用户说明版本；DOI 不同不能据标题直接确认。" % (item["id"], item["id"]))
        else:
            nxt = "kytdl text %s --json 查看提取材料，再 kytdl pages %s 看原图；把撤稿或补充材料等问题告诉用户，由用户决定；不得仅凭 DOI/标题自动采纳" % (item["id"], item["id"])
    else:
        nxt = "kytdl text %s --json 获取本地 Markdown 辅助材料；" % item["id"] + nxt
    pre = preprint_doi(item)
    if pre:
        hint = "首页 DOI %s 是预印本：内容可能与正式发表版不同，保留前请告诉用户" % pre
    if stage == "oa_review" and (item.get("oa_check") or {}).get("file_unavailable"):
        hint = item.get("note") or "免费全文文件无法通过完整性检查"
        nxt = "请先恢复原 PDF 再核对，或用 kytdl resolve %s request --confirmed 改走求助流程" % item["id"]
    return dict(kind="pending_ai_review", stage=stage, since=item.get("checked_at"), minutes=minutes,
                escalate=minutes is not None and minutes >= AI_REVIEW_ESCALATE_MINUTES, next=nxt, hint=hint, preprint_doi=pre)


VERSION_NOTE = dict(submittedVersion="（注意：这是投稿版，不是出版社正式版）", acceptedVersion="（注意：这是录用稿，不是出版社排版版）")
NO_SESSION_NOTE = "无免费全文。登录科研通后可求助"


def has_session(account, items, profile_cookie=False):
    """Best-effort evidence of a 科研通 login (no network call): a known balance, a past sync/check-in, a successful
    login action, an existing cookie database in the account's browser profile, or items synced from the site."""
    account = account or {}
    return (isinstance(account.get("points"), int) or bool(account.get("last_sync_time")) or bool(account.get("last_checkin_result"))
            or bool(account.get("last_login_time")) or bool(profile_cookie)
            or any(i.get("source") == "website" for i in items))


def oa_pending(item, prefs):
    """Local open-access lookup still to do for this item (public APIs only; no 科研通 session, no points)."""
    return (prefs.get("oa_first", True) and stage_of(item) == "queued" and item.get("source") == "import"
            and bool(item.get("doi")) and not item.get("oa_check") and not item.get("pdf"))


def next_local_step(items, prefs):
    """Local steps are independent of every 科研通-side wait (attention, awaiting decision, downloading, gate)."""
    prefs = prefs or {}
    for item in sorted((i for i in items if i.get("source") != "demo"), key=lambda i: i.get("created", "")):
        if oa_pending(item, prefs):
            return step("oa_fetch", item, "查找免费全文 PDF", False, "先查找合法的免费全文，不消耗积分：" + _title(item))
    return None


def next_step(items, account, prefs, now, session=True, local=True):
    """Pure planner. items: this account's items; account: metrics dict (points, last_sync_time); now: datetime.
    session=False (no 科研通 login evidence): only local open-access work is planned; site steps become wait_user.
    local=True also plans the local oa_fetch step (compat / UI); the scheduler passes local=False and evaluates
    next_local_step independently, while items still awaiting their OA lookup are never prepared or published."""
    items = sorted((i for i in items if i.get("source") != "demo"), key=lambda i: i.get("created", ""))
    stages = [(i, stage_of(i)) for i in items]
    of = lambda name: [i for i, s in stages if s == name]
    account, prefs = account or {}, prefs or {}
    points = account.get("points")
    # An item in attention blocks only itself and publishing; downloads, sync and decisions for the others carry on.
    bad = of("attention")
    attention_step = (lambda: step("wait_user", bad[0], "需处理", True, _title(bad[0]) + "出错或状态无法识别：" + str(bad[0].get("note") or bad[0].get("website_status") or "请在科研通查看")[:120])) if bad else None
    busy = of("downloading")
    if busy:
        return step("wait", busy[0], "等待下载完成", False, _title(busy[0]) + "下载中")
    for item in of("awaiting_decision"):
        if _auto_adopt_ok(item, prefs):
            return step("adopt", item, "自动采纳完全匹配的应助", False, "DOI、标题、作者与摘要均匹配")
    pending = of("awaiting_decision")
    ready = [i for i in of("fulfilled") if not retry_waiting(i, now)] if session else []
    if ready:
        return step("download", ready[0], "下载应助文件", False, _title(ready[0]) + "已有应助文件")
    if pending:
        return step("wait_user", pending[0], "待采纳或驳回", True, "请采纳或驳回" + _title(pending[0]) + "，处理完已收到的应助后可继续发布求助")
    if local:
        # The actual scheduler also runs this independently while site actions are blocked.
        found = next_local_step(items, prefs)
        if found:
            return found
    awaiting_oa = {i["id"] for i in of("queued") if oa_pending(i, prefs)}
    if not session:
        queued_now = [i for i in of("queued") if i["id"] not in awaiting_oa]
        waiting_site = of("fulfilled") + of("submitted") + [i for i in queued_now if (i.get("oa_check") or {}).get("status") != "needs_human" and i.get("request_confirmed") is True]
        if waiting_site:
            return step("wait_user", waiting_site[0], "未登录科研通（可选）", True,
                        NO_SESSION_NOTE if waiting_site[0] in queued_now else "未检测到科研通登录状态，登录并同步后继续")
    try:
        minutes = int(prefs.get("pipeline_sync_minutes", 10))
    except (TypeError, ValueError):
        minutes = 10
    last_sync = _time(account.get("last_sync_time"))
    try:
        due = last_sync is None or (now - last_sync).total_seconds() >= minutes * 60
    except TypeError:
        due = True
    pending_ack = site_gate_ack_pending(account)
    if of("submitted") and due and not pending_ack:
        return step("sync", None, "同步求助状态", False, "距上次同步已超过 %d 分钟" % minutes)
    account_wide = [i for i in bad if blocks_all_publishing(i, now)]
    if account_wide:
        return step("wait_user", account_wide[0], "需处理", True, _title(account_wide[0]) + "的问题影响整个账户，已暂停其余发布："
                    + str(account_wide[0].get("note") or "请在科研通查看")[:120])
    held = [i for i in of("queued") if (i.get("oa_check") or {}).get("status") == "needs_human" and i.get("request_confirmed") is not True]
    # publish_blocked: an earlier publish attempt stopped on a check and the person took it over -> never auto-published again
    queued = [i for i in of("queued") if i not in held and i["id"] not in awaiting_oa and i.get("request_confirmed") is True and not i.get("publish_blocked")
              and not i.get("resume_required") and not i.get("requires_preview") and i.get("task_mode") not in ("local", "free")
              and not publish_retry_waiting(i, now)]
    unconfirmed = [i for i in of("queued") if i.get("request_confirmed") is not True and i.get("batch_id") and i["id"] not in awaiting_oa]
    if not queued and held:
        return step("wait_user", held[0], "需人工验证", True, "免费全文页面需人工验证：请打开验证窗口，或改走科研通 " + _title(held[0]))
    if queued:
        item = queued[0]
        reward = item_reward(item, prefs, points)
        blocked = gate(items, account)
        if blocked["blocked"]:
            holder = next((i for i in items if i["id"] == blocked["item_id"]), None)
            if holder is None:
                if not pending_ack and (due or (account.get("site_gate") and not _later(account.get("last_sync_time"), account.get("site_gate")))):
                    return step("sync", None, "同步求助状态", False, blocked["reason"])
                return step("wait_user", item, "需先处理已收到的应助", True, blocked["reason"])
            if retry_waiting(holder, now):
                return step("wait", holder, "等待重试下载应助", False, blocked["reason"])
            return step("wait_user", holder, "需先处理已收到的应助", True, blocked["reason"])
        over = app_settings.cap_block(prefs, account, app_settings.pending_cost(item, reward), now)
        if over:
            return step("wait_user", item, "已达每日花费上限", True, over)
        if not rules_ok(prefs, "pipeline_auto_publish"):
            if item.get("status") == "prepared":
                return step("wait_user", item, "等待发布", True, "表单已填写，请在求助页面确认并发布" + _title(item))
            return step("prepare", item, "填写求助表单（不发布）", True, "自动求助未开启，表单填写后由用户自行发布")
        return step("publish", item, "发布求助", False, "当前没有待处理应助，按授权发布" + _title(item))
    if bad:
        # Per-paper problems no longer hold the other requests; they are reported once nothing else can run.
        return attention_step()
    if unconfirmed:
        return step("wait_user", unconfirmed[0], "待确认求助清单", True, "确认清单中勾选并确认后，才会向科研通求助：" + _title(unconfirmed[0]))
    retrying = [i for i in of("queued") if i.get("request_confirmed") is True and publish_retry_waiting(i, now)]
    if retrying:
        return step("wait", retrying[0], "等待重试核验", False, _title(retrying[0]) + "书目查询暂时失败，将于 "
                    + str(retrying[0]["publish_retry"]["next_at"])[11:16] + " 自动重试")
    return step("idle", None, "暂无待办", False, "")


class Pipeline:
    """Daemon scheduler. Enabled flag lives in preferences but is always reset to False on construction."""
    INTERVAL = 30
    LIBRARY_RETRY_SECONDS = 300
    PASSIVE = {"wait", "wait_user", "idle"}

    def __init__(self, store, accounts, agent, interval=None, start=True, publish_limiter=None):
        from ablesci.flow import intake
        self.store, self.accounts, self.agent = store, accounts, agent
        intake.recover_missing_batches(store)
        self.publish_limiter = publish_limiter or PublishLimiter.for_store(store)
        self.interval = interval or self.INTERVAL
        self.last_tick = None
        self.oa_running = None
        self.oa_thread = None
        self._oa_lock = threading.Lock()
        self.library_thread = None
        self.delivery_thread = None
        self._library_retry = {}
        self.stopped = threading.Event()
        self.woken = threading.Event()
        self.kick_enabled = False   # set by the real entry point only; isolated test servers never wake the loop early
        prefs = store.snapshot().get("preferences", {})
        was_on = bool(prefs.get("pipeline_enabled"))
        takeover = app_settings.ai_takeover(prefs, prefs.get("mcp_actions_account", "default"))
        store.update_preferences(pipeline_enabled=False)
        # Restart must not silently resume site writes while the UI says automation is off -- unless the person handed
        # the work to an AI (settings.ai_takeover): then confirmed papers keep going, with every spending guard intact.
        if self.pause_mcp(all_accounts=True, keep_takeover=True):
            store.event("重启后已暂停 MCP 后台续办，确认记录保留。请主动恢复已确认的文献。", kind="needs_action")
        if was_on and not takeover:   # the switch is reset on every start; tell the person once that it was on before the restart
            store.update_preferences(pipeline_restart_notice=True)
        self.thread = threading.Thread(target=self.run, daemon=True)
        if start:
            self.thread.start()

    def enabled(self):
        return bool(self.store.snapshot().get("preferences", {}).get("pipeline_enabled"))

    def kick(self):
        """Run the next scheduling pass now instead of after the interval (e.g. right after an MCP confirmation)."""
        if self.kick_enabled:
            self.woken.set()
    def pause_mcp(self, all_accounts=False, keep_takeover=False):
        """Retain confirmations/rewards, but require an explicit resume of background work.
        keep_takeover (restart only): papers of an account under AI takeover are not paused and the authority
        generation is kept, so their background work and download retries carry on after the restart."""
        active = self.accounts.active_id
        paused = []
        def pause(data):
            prefs = data.setdefault("preferences", {})
            owner = prefs.get("mcp_actions_account", "default")
            kept = keep_takeover and app_settings.ai_takeover(prefs, owner)
            if not kept:
                prefs["mcp_action_generation"] = prefs.get("mcp_action_generation", 0) + 1
            for item in data.get("items", []):
                if kept and item.get("account_id", "default") == owner:
                    continue
                if all_accounts or item.get("account_id", "default") == active:
                    if item.get("request_mcp_auto_publish"):
                        item["request_mcp_auto_publish"] = False
                        paused.append(item["id"])
        self.store.mutate(pause)
        return paused

    def execute_mcp(self, planned):
        return self.execute(dict(planned, mcp_authorized=True))

    def run(self):
        while True:
            self.woken.wait(self.interval)
            self.woken.clear()
            if self.stopped.is_set():
                return
            self.watchdog()
            try:
                self.screen_step()
                self.ai_auto_keep_oa()
                self.ai_auto_confirm()
                self.resume_spending_waits()
                self.notify_spending_limit()
                self.tick()
                self.tick_mcp_authorized()
            except Exception as exc:
                applog.record(self.store, "pipeline", "tick", exc)
            try:
                self.notify_zotero_readiness()
                self.zotero_step()
            except Exception as exc:
                applog.record(self.store, "zotero", "step", exc)
            try:
                self.library_step()
            except Exception as exc:
                applog.record(self.store, "library", "step", exc)
            self.delivery_step()

    def delivery_step(self):
        from ablesci.flow import tasks
        if self.delivery_thread and self.delivery_thread.is_alive():
            return
        with self.store.lock:
            if not self.store.data.get("tasks"):
                return
        self.delivery_thread = threading.Thread(target=tasks.background, daemon=True,
                                                args=(self.store, self.accounts.active_id, getattr(self, "notifier", None)))
        self.delivery_thread.start()

    def library_step(self):
        """Archive newly verified acquisitions outside the site scheduler."""
        if self.library_thread and self.library_thread.is_alive():
            return None
        cutoff = time.monotonic()
        pending = [i["id"] for i in self.store.snapshot()["items"] if i.get("library_archive_pending")]
        pending_ids = set(pending)
        self._library_retry = {iid: retry for iid, retry in self._library_retry.items() if iid in pending_ids}
        ids = [iid for iid in pending if self._library_retry.get(iid, 0) <= cutoff]
        if ids:
            self.library_thread = threading.Thread(target=self._archive_pending, args=(ids,), daemon=True)
            self.library_thread.start()
        return ids

    def _archive_pending(self, ids):
        for iid in ids:
            item = self.store.get(iid) or {}
            if not item.get("library_archive_pending"):
                continue
            conflict = False
            try:
                archived = local_library.archive(self.store.root, item)
            except (OSError, ValueError) as exc:
                archived = None
                conflict = isinstance(exc, local_library.ArchiveConflict)
                applog.record(self.store, "library", "archive", exc, item_id=iid)
            if archived is None:
                if iid not in self._library_retry:
                    self.store.event("本地文献库归档未完成：" + (item.get("title") or "")[:40], item_id=iid, kind="library")
                # A missing or changed source can recover. A known archive conflict requires manual resolution.
                if not conflict:
                    self._library_retry[iid] = time.monotonic() + self.LIBRARY_RETRY_SECONDS
                    continue
            with self.store.lock:
                current = self.store.get(iid) or {}
                if current.get("library_archive_pending") and local_library.tracking_key(current) == local_library.tracking_key(item):
                    self.store.update(iid, library_archive_pending=False)
            self._library_retry.pop(iid, None)

    # ---- optional Zotero integration (zotero_bridge): local only, never blocks anything else ----
    zotero_offers = None   # Lazily created for an enabled connector.
    file_base = ""
    zotero_thread = None

    def _zotero_config(self):
        with self.store.lock:
            return app_settings.zotero_settings(self.store.data.get("preferences"))

    def zotero_check(self, item_id):
        """Before a 科研通 request: is this DOI already in the user's Zotero library? Stored as item.zotero_check."""
        cfg = self._zotero_config()
        if not cfg["check"]:
            return None
        item = self.store.get(item_id) or {}
        old = item.get("zotero_check") or {}
        checked = _time(old.get("time"))
        try:
            age = (datetime.now().astimezone() - checked).total_seconds() if checked else None
        except TypeError:
            age = None
        if not item.get("doi") or (old and age is not None and age < (60 if old.get("status") == "unavailable" else 300)):
            return None
        zotero_bridge = app_settings.zotero_module()
        if zotero_bridge is None:
            return None
        try:
            found = zotero_bridge.find(item["doi"])
        except zotero_bridge.ZoteroUnavailable as exc:
            result = dict(status="unavailable", reason=str(exc)[:120], time=clock())
            self.store.update(item_id, zotero_check=result)
            return result
        result = dict(found, status="checked", time=clock())
        self.store.update(item_id, zotero_check=result)
        if found["found"]:
            self.store.event("Zotero 文献库中已有该文献%s：%s" % ("（含 PDF）" if found["has_pdf"] else "（无 PDF）", (item.get("title") or item["doi"])[:40]),
                             item_id=item_id, kind="zotero")
        return result

    def notify_zotero_readiness(self):
        notifier = getattr(self, "notifier", None)
        if notifier is None or not self._zotero_config()["check"]:
            return
        zotero_bridge = app_settings.zotero_module()
        items, _, prefs, _ = self._view()
        health = (zotero_bridge.readiness(prefs) if zotero_bridge else
                  dict(state="unavailable", prompt="Zotero 扩展不可用，未核对库存。", next="可关闭联动或补齐扩展。"))
        prefix = "account:zotero:%s:" % self.accounts.active_id
        key = prefix + "unavailable"
        if health["state"] == "ready":
            notifier.resolve_inbox(prefix)
            notifier.reset(key, "needs_action")
        elif any(stage_of(i) == "queued" for i in items):
            notifier.notify("needs_action", key, "Zotero 库存尚未核实", health["prompt"] + " " + health["next"])

    def zotero_step(self):
        """Send the next verified PDF to Zotero (one at a time, in its own thread)."""
        cfg = self._zotero_config()
        if not cfg["save"] or not self.file_base:
            return None
        if self.zotero_thread and self.zotero_thread.is_alive():
            return None
        zotero_bridge = app_settings.zotero_module()
        if zotero_bridge is None:
            return None
        items, _, _, _ = self._view()
        todo = zotero_bridge.save_candidates(items)
        if not todo or not zotero_bridge.status()["running"]:   # cached probe: no churn while Zotero is closed
            return None
        self.zotero_thread = threading.Thread(target=self.zotero_save, args=(todo[0]["id"],), daemon=True)
        self.zotero_thread.start()
        return todo[0]["id"]

    def zotero_save(self, item_id):
        cfg = self._zotero_config()
        if not cfg["save"]:
            return
        zotero_bridge = app_settings.zotero_module()
        if zotero_bridge is None:
            return
        if self.zotero_offers is None:
            self.zotero_offers = zotero_bridge.FileOffers()
        item = self.store.get(item_id) or {}
        state = dict(item.get("zotero") or {})
        state["attempts"] = int(state.get("attempts") or 0) + 1
        path = (self.store.root / item.get("pdf", "")).resolve()
        if not item.get("pdf") or not path.is_relative_to(self.store.root.resolve()) or not path.is_file():
            self.store.update(item_id, zotero=dict(state, status="skipped", reason="本地 PDF 不存在"))
            return
        try:
            known = zotero_bridge.find(item.get("doi") or "")
            if known["found"] and known["has_pdf"]:
                self.store.update(item_id, zotero=dict(state, status="exists", key=known["key"], time=clock()))
                return
        except zotero_bridge.ZoteroUnavailable:
            pass   # the duplicate check needs the local API; saving still works through the connector
        try:
            result = zotero_bridge.save(item, path, lambda: self.file_base + "/zotero-file/" + self.zotero_offers.offer(path), cfg["collection"])
        except zotero_bridge.ZoteroUnavailable:
            state["attempts"] -= 1   # Zotero not running: not a failed attempt, try again later
            self.store.update(item_id, zotero=dict(state, status="waiting", reason="Zotero 未运行"))
            return
        except zotero_bridge.PartialSave as exc:
            self.store.update(item_id, zotero=dict(state, status="partial", reason=str(exc)[:160], time=clock()))
            self.store.event("已在 Zotero 建立条目，但 PDF 未能附上，请在 Zotero 中手动添加：" + (item.get("title") or "")[:40], item_id=item_id, kind="zotero")
            return
        except ValueError as exc:
            self.store.update(item_id, zotero=dict(state, status="failed", reason=str(exc)[:160], time=clock()))
            if state["attempts"] >= zotero_bridge.SAVE_ATTEMPTS:
                self.store.event("存入 Zotero 未成功（已重试 %d 次）：%s" % (state["attempts"], str(exc)[:80]), item_id=item_id, kind="zotero")
            return
        self.store.update(item_id, zotero=dict(state, **result))
        where = "分类“%s”" % result["collection"] if result.get("collection") else "Zotero 当前选中的分类" + ("（未找到分类“%s”）" % cfg["collection"] if cfg["collection"] else "")
        self.store.event("已存入 Zotero（标签 KYTDL，%s）：%s" % (where, (item.get("title") or "")[:40]), item_id=item_id, kind="zotero")

    # ---- AI takeover (settings.ai_takeover; docs/AI_TAKEOVER_20261109.md) ----
    def resume_spending_waits(self):
        """Resume a known answered file held only by the daily fee guard, without re-publishing it."""
        items, account, prefs, _ = self._view()
        if not app_settings.ai_takeover(prefs, self.accounts.active_id):
            return []
        resumed = []
        for item in items:
            wait = item.get("spending_wait") or {}
            if (wait.get("kind") == "task_budget" or wait.get("operation") != "download" or item.get("request_confirmed") is not True
                    or item.get("source") != "website" or not item.get("owned") or item.get("pdf")
                    or item.get("website_status") not in FULFILLED or item.get("status") != "attention"
                    or any((item.get(k) or {}).get("status") in ("attempted", "uncertain") for k in ("publish_action", "adopt_action", "reject_action"))
                    or app_settings.cap_block(prefs, account, app_settings.incremental_pending_cost(item, account))):
                continue
            self.store.update(item["id"], status="published", download_failure=None, download_retry=None,
                              spending_wait=None, note="用户调整额度或跨日后，已恢复已应助文件的下载")
            resumed.append(item["id"])
        return resumed

    def notify_spending_limit(self):
        items, account, prefs, _ = self._view()
        notifier = getattr(self, "notifier", None)
        if not app_settings.ai_takeover(prefs, self.accounts.active_id) or notifier is None:
            return None
        task = app_settings.daily_cap_task(prefs, account, items)
        prefix = "account:daily_cap:%s:" % self.accounts.active_id
        key = prefix + task["key"] if task and task["requires_user"] else None
        notifier.resolve_inbox(prefix, keep=key)
        if key:
            notifier.notify("min_bounty", key, "需要用户确认继续花费",
                            task["prompt"] + " " + task["next"] + (" 确认后：" + task["confirmation_command"] if task["confirmation_command"] else ""))
        return task

    def ai_auto_keep_oa(self):
        """Under AI takeover a free full-text file that matches the paper is kept as the result without asking
        (oa_auto_keep_ok); anything that might be another paper stays under review for the AI / person."""
        items, account, prefs, session = self._view()
        if not app_settings.ai_takeover(prefs, self.accounts.active_id):
            return []
        kept = []
        for item in items:
            if item.get("account_id", "default") != self.accounts.active_id or not oa_auto_keep_ok(item):
                continue
            if not self.oa_accept(item["id"], automatic=True):
                continue
            extra = VERSION_NOTE.get((item.get("oa_check") or {}).get("version") or "", "")
            notifier = getattr(self, "notifier", None)
            if notifier:
                try:
                    notifier.notify("oa_ok", item["id"], "免费全文已下载",
                                    "《%s》已下载免费全文并核对 DOI 与标题一致%s。" % ((item.get("title") or item.get("doi") or "?")[:40], extra))
                except Exception:
                    pass
            kept.append(item["id"])
        return kept

    def ai_auto_confirm(self, when=None):
        """Under AI takeover with a per-paper no-ask amount: once a batch screened after that amount was set finishes its
        free-source screening, the papers it recommends for 科研通 whose reward is within the amount are confirmed
        (the same intake.confirm as the confirmation table, with its reserve check). Dearer ones wait for the person
        (asked through the AI, one notice per batch). Each batch is looked at once. Returns the confirmed ids."""
        from ablesci.flow import intake
        items, account, prefs, session = self._view()
        active = self.accounts.active_id
        cfg = app_settings.smart(prefs)
        limit, since = cfg["auto_confirm_max"], _time(cfg["auto_confirm_since"])
        if self.store.action_block(active) or not app_settings.ai_takeover(prefs, active) or not limit or since is None or not session:
            return []
        snap = self.store.snapshot()
        generation = prefs.get("mcp_action_generation", 0)
        by_id = {i["id"]: i for i in items}
        points = account.get("points")
        default = intake.default_reward(prefs, points)
        done = []
        for batch in snap.get("batches", []):
            screened = _time(batch.get("screening_done_at"))
            retry_ids = batch.get("auto_retry", [])
            if (batch.get("account_id", "default") != active or screened is None or batch.get("initializing")
                    or (not retry_ids and (batch.get("confirmed_at") or batch.get("prompted") or batch.get("ai_auto")))):
                continue
            try:
                if screened < since:
                    continue
            except TypeError:
                continue
            # Belt and braces next to Store.add: never auto-confirm a DOI this account already has outside the queue.
            elsewhere = {doi_value(i.get("doi") or "") for i in items if i.get("doi") and stage_of(i) != "queued"}
            current = self.store.snapshot()
            wanted = [iid for iid in (retry_ids or batch.get("item_ids", [])) if iid in by_id
                      and intake.classify(by_id[iid])["checked"] and not by_id[iid].get("requires_preview")
                      and not by_id[iid].get("recovery_of") and doi_value(by_id[iid].get("doi") or "") not in elsewhere]
            rewards = {iid: by_id[iid].get("request_reward") or default for iid in wanted}
            cheap, selected, waits = [], {}, {}
            problem = ""
            total = 0
            for iid in wanted:
                reward = rewards[iid]
                if type(reward) is not int or reward > limit:
                    continue
                owner = by_id[iid].get("task_id")
                subtotal = selected.get(owner, 0)
                blocked = task_budget.block(current, active, "publish:" + iid, reward, subtotal, confirming=True)
                if blocked:
                    problem = blocked
                    continue
                kind, blocked = app_settings.confirmation_block(current, active, total + reward, when=when)
                if blocked:
                    problem = blocked
                    waits[iid] = dict(kind=kind, points=reward, reason=blocked)
                    continue
                selected[owner] = subtotal + reward
                total += reward
                cheap.append(iid)
            ask = [iid for iid in wanted if iid not in cheap]
            if cheap:
                try:
                    intake.confirm(self.store, batch["id"], cheap, {iid: rewards[iid] for iid in cheap}, points, session, active,
                                   authority=(self.accounts, generation, cfg), background=True, when=when)
                except ValueError as exc:
                    problem, ask, cheap = str(exc), ask + cheap, []
            with self.store.lock:
                live = self.store.data.get("preferences", {})
                if (self.accounts.active_id != active or generation != live.get("mcp_action_generation", 0)
                        or not app_settings.ai_takeover(live, active) or cfg != app_settings.smart(live)):
                    break
                if retry_ids and not cheap and all(by_id[iid].get("confirmation_wait") == waits.get(iid) for iid in retry_ids if iid in by_id):
                    continue
                with self.store.transaction() as data:
                    for target in data["items"]:
                        if target["id"] in waits and not target.get("request_confirmed"):
                            target["confirmation_wait"] = waits[target["id"]]
                    intake.mark(self.store, batch["id"], active, auto_retry=[key for key, w in waits.items() if w["kind"] == "daily_cap"],
                                ai_auto=dict(time=clock(), confirmed=cheap, ask=ask, limit=limit, problem=problem[:200]))
            if cheap:
                self.store.event("AI 接管：%d 篇（每篇不超过 %d 积分）已自动确认求助。" % (len(cheap), limit), kind="intake", batch_id=batch["id"])
            if ask:
                text = (problem + "。" if problem else "") + "%d 篇需要你确认积分（超过免确认额度 %d 积分，或积分不够），请让 AI 预览后确认。" % (len(ask), limit)
                self.store.event(text, kind="needs_action", batch_id=batch["id"], action="open-batch")
                notifier = getattr(self, "notifier", None)
                if notifier:
                    try:
                        notifier.notify("min_bounty", "batch:" + batch["id"], "需要你确认积分", text)
                    except Exception:
                        pass
            done += cheap
        if done:
            self.kick()
        return done

    def tick_mcp_authorized(self, when=None):
        """Continue only explicitly confirmed MCP requests, even if global auto mode is off.
        Under AI takeover every confirmed paper of the account counts (also ones confirmed in the app), and a fulfilled
        request the person published on the site itself is downloaded (never adopted unless it fully matches)."""
        if self.agent.busy or not self.agent.commands.empty():
            return None
        items, account, prefs, session = self._view()
        if self.store.action_block(self.accounts.active_id):
            return None
        if not prefs.get("mcp_website_actions") or prefs.get("mcp_actions_account", "default") != self.accounts.active_id:
            return None
        if any(stage_of(i) == "downloading" for i in items):
            return None
        takeover = app_settings.ai_takeover(prefs, self.accounts.active_id)
        live = ("queued", "submitted", "fulfilled", "awaiting_decision")
        if takeover:
            adopted = [i["id"] for i in items if i.get("request_confirmed") is True and i.get("request_mcp_auto_publish") is not True
                       and stage_of(i) in live and not i.get("publish_blocked") and not i.get("resume_required")
                       and not i.get("requires_preview")]
            if adopted:
                with self.store.transaction() as data:
                    latest = data.get("preferences", {})
                    if (latest.get("mcp_action_generation", 0) != prefs.get("mcp_action_generation", 0)
                            or not app_settings.ai_takeover(latest, self.accounts.active_id)):
                        return None
                    for target in data["items"]:
                        if target["id"] in adopted and target.get("request_confirmed") and not target.get("resume_required"):
                            target["request_mcp_auto_publish"] = True
                    self.store.save()
            if adopted:
                items, account, prefs, session = self._view()
        current_time = when or datetime.now().astimezone()
        if takeover and session:
            own = [i for i in items if stage_of(i) == "fulfilled" and i.get("source") == "website" and i.get("owned")
                   and i.get("request_confirmed") is not True and not retry_waiting(i, current_time)]
            if own:
                # 科研通 deletes an answered file some hours after completion: the oldest answer goes first.
                target = sorted(own, key=lambda i: i.get("fulfilled_at") or i.get("created", ""))[0]
                planned = step("download", target, "下载应助文件", False, _title(target) + "已有应助文件")
                return planned if self.execute(dict(planned, mcp_authorized=True, mcp_auto=False)) else None
        targets = [i for i in items if i.get("request_mcp_auto_publish") is True and i.get("request_confirmed") is True
                   and stage_of(i) in live and not i.get("resume_required") and not i.get("requires_preview")]
        if not targets:
            return None
        settings = dict(prefs, pipeline_auto_publish=True, pipeline_rules_version=PIPELINE_RULES_VERSION,
                        pipeline_auto_adopt=True, rejection_mode="manual")
        order = {"fulfilled": 0, "awaiting_decision": 1, "submitted": 2, "queued": 3}
        for target in sorted(targets, key=lambda i: (order.get(stage_of(i), 9), i.get("created", ""))):
            # An unrelated answer must not mask an authorized answer that is ready to process.
            state = stage_of(target)
            if state == "fulfilled" and session and not retry_waiting(target, current_time):
                planned = step("download", target, "下载应助文件", False, _title(target) + "已有应助文件")
                return planned if self.execute_mcp(planned) else None
            if state == "awaiting_decision" and (_auto_adopt_ok(target, settings) or (takeover and (ai_adopt_ok(target) or local_match_ok(target)))):
                planned = step("adopt", target, "自动采纳完全匹配的应助", False,
                               "已通过身份和书目核验" if _auto_adopt_ok(target, settings) else
                               "AI 读取 PDF 后确认 DOI 与标题一致" if ai_adopt_ok(target) else "本地核对：标题与书目吻合")
                return planned if self.execute_mcp(planned) else None
            # Keep every account answer in view, even when this call cannot act on that particular answer.
            relevant = [i for i in items if stage_of(i) != "queued" or i["id"] == target["id"]]
            planned = next_step(relevant, account, settings, current_time, session=session, local=False)
            action = planned.get("action")
            if action in ("publish", "download", "adopt") and planned.get("item_id") == target["id"]:
                return planned if self.execute_mcp(planned) else None
            if action == "sync":
                return planned if self.execute_mcp(planned) else None
        return None

    def close(self):
        self.stopped.set()
        self.woken.set()

    def watchdog(self):
        """Restart the browser worker thread if it died (it logs and records an event itself)."""
        try:
            revive = getattr(self.agent, "revive", None)
            return bool(revive and revive() is True)
        except Exception as exc:
            applog.record(self.store, "pipeline", "watchdog", exc)
            return False

    def _view(self):
        snapshot = self.store.snapshot()
        active = self.accounts.active_id
        items = [i for i in snapshot["items"] if i.get("source") != "demo" and i.get("account_id", "default") == active]
        account = snapshot.get("account_metrics", {}).get(active, {})
        return items, account, snapshot.get("preferences", {}), has_session(account, items, self.accounts.has_cookie_file())

    def plan(self, when=None, local=True):
        items, account, prefs, session = self._view()
        return items, account, prefs, next_step(items, account, prefs, when or datetime.now().astimezone(), session=session, local=local)

    def local_plan(self):
        items, _, prefs, _ = self._view()
        return next_local_step(items, prefs)

    # ---- open-access path: runs in its own worker thread, never in the Playwright BrowserAgent thread ----
    def oa_start(self, item_id, human=False, **options):
        with self._oa_lock:
            if self.oa_running:
                raise ValueError("已有免费全文任务在运行，请稍后再试")
            self.oa_running = item_id
        self.oa_thread = threading.Thread(target=self._oa_worker, args=(item_id, human, options), daemon=True)
        self.oa_thread.start()

    def _oa_worker(self, item_id, human, options=None):
        try:
            self.oa_run(item_id, human, **(options or {}))
        except Exception as exc:
            applog.record(self.store, "oa", "worker", exc, item_id=item_id)
            # Leave a terminal OA result rather than repeatedly rescheduling a crashing worker.
            try:
                item = self.store.get(item_id) or {}
                if (not item.get("oa_check") or item["oa_check"].get("retry_at")) and not item.get("pdf"):
                    self.store.update(item_id, oa_check=dict(status="failed", attempts=[], time=clock()),
                                      note="免费全文筛选发生异常，可重试或选择科研通求助。")
            except Exception as recovery_exc:
                applog.record(self.store, "oa", "worker_recovery", recovery_exc, item_id=item_id)
        finally:
            self.oa_running = None
            try:
                if not self.stopped.is_set():
                    self.screen_step()
            except Exception:
                pass

    def oa_run(self, item_id, human=False, lookup_only=False, only_url=None):
        from ablesci.flow import intake
        store = self.store
        item = store.get(item_id)
        if not item:
            return
        if not human and intake.use_local_result(store, item):
            return
        prefs = store.snapshot().get("preferences", {})
        email, core_key = prefs.get("oa_contact_email", ""), prefs.get("core_api_key", "")
        item = self.fill_from_metadata(item_id, email) or item
        try:
            self.zotero_check(item_id)
        except Exception as exc:
            applog.record(self.store, "zotero", "check", exc, item_id=item_id)
        dest = store.root / "oa" / (item_id + ".pdf")
        dest.parent.mkdir(exist_ok=True)
        profile = store.root / "oa-browser-profile"
        old = item.get("oa_check") or {}
        try:
            if human:
                res = oa_fetch.human_fetch(old.get("manual_url"), dest, profile)
                version = next((link.get("version") for link in old.get("links", [])
                                if link.get("url") == old.get("manual_url")), None)
                res = dict(old, version=version, status=res["status"], source=res.get("source"), attempts=(old.get("attempts") or []) + res["attempts"])
            elif lookup_only:
                res = oa_fetch.lookup_only(item["doi"], email, core_api_key=core_key, cache_root=store.root)
            else:
                extra = {}
                if item.get("task_version") == "published":
                    extra["prefer_published"] = True
                if only_url:
                    chosen = [l for l in old.get("links") or [] if l.get("url") == only_url]
                    if not chosen:
                        raise ValueError("该链接不在已找到的免费全文来源中")
                    extra["candidates"] = chosen
                res = oa_fetch.fetch_open_access(item["doi"], dest, email, challenge_mode=app_settings.oa_challenge_mode(prefs, self.accounts.active_id),
                                                 profile_dir=profile, core_api_key=core_key,
                                                 cache_root=None if old.get("retry_at") or item.get("oa_fresh_lookup") else store.root, **extra)
        except Exception as exc:
            applog.record(self.store, "oa", "human_fetch" if human else "fetch", exc, item_id=item_id)
            res = dict(old, status="needs_human" if human else "failed", attempts=old.get("attempts") or [])
        check = dict(status=res["status"], oa_status=res.get("oa_status"), is_oa=res.get("is_oa"), license=res.get("license"),
                     source=res.get("source"), attempts=(res.get("attempts") or [])[-40:], manual_url=res.get("manual_url"), time=clock(),
                     links=res.get("links") or old.get("links") or [], landing_url=res.get("landing_url") or old.get("landing_url"),
                     version=res.get("version") if res["status"] == "downloaded" else res.get("version") or old.get("version"),
                     cached=bool(res.get("cached")), fetched_at=res.get("fetched_at") or old.get("fetched_at"))
        title = (item.get("title") or item.get("doi") or "")[:40]
        if res["status"] != "downloaded":
            fields = dict(oa_check=check)
            if item.get("batch_id") and not item.get("request_confirmed") and res["status"] == "failed":
                count = old.get("retry_count", 1) if old.get("retry_at") else 0
                retry = lookups.schedule("oa", count)
                if (retry and lookups.transient_oa(check["attempts"]) and not res.get("challenge")
                        and not human and not lookup_only and not only_url):
                    check.update(retry_at=retry["next_at"], retry_count=retry["count"])
                    note = "免费来源暂时不可用，将于 %s 自动重试" % retry["next_at"][11:19]
                else:
                    note = "免费来源查询失败，可稍后重试，已暂停自动求助"
                store.update(item_id, oa_check=check, note=note, oa_fresh_lookup=False)
                store.event(note + "：" + title, item_id=item_id, kind="oa")
                return
            snapshot = store.snapshot()
            mine = [i for i in snapshot["items"] if i.get("account_id", "default") == self.accounts.active_id]
            if item.get("task_mode") == "free" and res["status"] in ("not_oa", "failed"):
                store.update(item_id, oa_check=check, note="未取得免费全文，任务已禁止付费求助")
                store.event("未取得免费全文，已停在免费模式：" + title, item_id=item_id, kind="oa")
                return
            if res["status"] in ("not_oa", "failed") and not has_session(snapshot.get("account_metrics", {}).get(self.accounts.active_id, {}), mine, self.accounts.has_cookie_file()):
                fields["note"] = NO_SESSION_NOTE if res["status"] == "not_oa" else "免费全文下载未成功。登录科研通后可求助"
            store.update(item_id, **fields)
            store.event({"not_oa": "未找到免费全文，将向科研通求助：", "needs_human": "免费全文页面需人工验证：", "found": "已找到免费全文链接：",
                         "failed": "免费全文下载未成功，将向科研通求助："}.get(res["status"], "免费全文结果：") + title, item_id=item_id, kind="oa", action="oa-human" if res["status"] == "needs_human" else "")
            return
        try:
            verification = verify_with_metadata(dest, item.get("expected_title", item["title"]), item.get("expected_doi", item["doi"]), store.root, email=email)
        except Exception as exc:
            applog.record(self.store, "oa", "verify", exc, item_id=item_id)
            verification = dict(status="invalid", reason="免费全文 PDF 无法完成本地核对，请手动检查")
        rel = str(dest.relative_to(store.root))
        if verification.get("status") == "identity_match":
            store.update(item_id, pdf=rel, verification=verification, oa_check=check, done_via="oa", status="checked")
            store.event("已下载并核对免费全文（未消耗积分）：" + title, item_id=item_id, kind="oa")
        else:
            # Non-blocking "oa_review": the user keeps the file as done, or sends the item to 科研通 (file stays on disk).
            store.update(item_id, pdf=rel, verification=verification, oa_check=check, status="oa_review", checked_at=clock(),
                         note="免费全文 PDF 已下载，但核对未完全匹配。请在待审核中选择“保留为完成”，或改走科研通")
            store.event("免费全文 PDF 已下载，但核对未完全匹配，待审核（不影响其他条目）：" + title, item_id=item_id, kind="oa", action="focus")

    def fill_from_metadata(self, item_id, email=""):
        """DOI-only imports get their title/authors from OpenAlex/Crossref before verification (and a trimmed public record for
        later title comparison). Public lookup only: the DOI is the only thing sent. Returns the refreshed item or None."""
        item = self.store.get(item_id)
        if not item or not item.get("doi") or item.get("cited_text"):
            return None
        given = (item.get("title") or "").strip()
        if given and not pp.looks_like_citation(given):
            return None   # a plain title is used as given; no lookup needed
        try:
            record = fetch_metadata(item["doi"], self.store.root, email)
        except Exception:
            return None
        if not isinstance(record, dict) or record.get("status") != "available" or not record.get("title"):
            return None
        if given:
            # A whole citation given as the title: keep the citation as cited_text, use the clean title for every check.
            clean = pp.clean_cited_title(given, record["title"])
            if not clean:
                return None
            self.store.update(item_id, title=clean[:1000], cited_text=given[:2000],
                              metadata_ref=dict(title=record["title"], authors=record.get("authors", [])[:50], year=record.get("year"),
                                                sources=record.get("sources", []), retraction=record.get("retraction"), fetched_at=record.get("fetched_at", "")))
            self.store.event("清单给的是整条引用，已取出其中的标题：" + clean[:60], item_id=item_id, kind="oa")
            return self.store.get(item_id)
        changes = dict(title=str(record["title"]).strip()[:1000], title_from_metadata=True,
                       metadata_ref=dict(title=record["title"], authors=record.get("authors", [])[:50], year=record.get("year"),
                                         sources=record.get("sources", []), retraction=record.get("retraction"), fetched_at=record.get("fetched_at", "")))
        if not item.get("authors") and record.get("authors"):
            changes["authors"] = record["authors"][:300]
        self.store.update(item_id, **changes)
        self.store.event("已按 DOI 从公开书目补全标题：" + changes["title"][:60], item_id=item_id, kind="oa")
        return self.store.get(item_id)

    # ---- intake batches: automatic free-source screening, one item at a time ----
    def screen_step(self):
        """Start the next screening lookup of the oldest unscreened batch; finish the batch when none is left."""
        from ablesci.flow import intake
        with self._oa_lock:
            if self.oa_running:
                return None
        prefs = self.store.snapshot().get("preferences", {})
        target = intake.next_screening(self.store, prefs.get("oa_first", True) is not False, getattr(self, "notifier", None))
        if target:
            try:
                self.oa_start(target)
            except ValueError:
                return None
        return target

    def oa_skip(self, item_id):
        item = self.store.get(item_id)
        old = (item or {}).get("oa_check") or {}
        if old.get("status") != "needs_human":
            raise ValueError("该条目没有待人工验证的免费全文任务")
        self.store.update(item_id, oa_check=dict(old, status="skipped", time=clock()))
        self.store.event("已放弃人工验证，改走科研通：" + (item.get("title") or "")[:40])

    def _oa_review_item(self, item_id):
        item = self.store.get(item_id)
        if not item or stage_of(item) != "oa_review":
            raise ValueError("该条目没有待审核的免费全文文件")
        return item

    def oa_accept(self, item_id, *, automatic=False, review=None):
        """Accept the reviewed copy only while the file and its evidence still agree."""
        from ablesci.flow import intake
        item = self.store.get(item_id) if review is not None else self._oa_review_item(item_id)
        if review is not None and (automatic or not item or item.get("source") != "import"
                or item.get("account_id", "default") != self.accounts.active_id
                or (item.get("oa_check") or {}).get("status") != "downloaded"
                or not (stage_of(item) == "oa_review" or (stage_of(item) == "done" and item.get("done_via") == "oa"))):
            raise ValueError("仅支持当前账户待核对或已保留的免费全文")
        path = intake.completed_pdf_path(self.store, item)
        fields = {}
        if review is not None and path:
            evidence = _review_oa_copy(item, path, self.store.root, review)
            fields.update(ai_verification=evidence, title=item.get("title") or evidence["title"])
        with self.store.lock:
            current = self.store.get(item_id)
            if not current or current != item or current.get("account_id", "default") != self.accounts.active_id:
                if automatic:
                    return False
                raise ValueError("免费全文任务已变化，请重新核对")
            if automatic and (not oa_auto_keep_ok(current) or current.get("account_id", "default") != self.accounts.active_id
                              or not app_settings.ai_takeover(self.store.data.get("preferences"), self.accounts.active_id)):
                return False
            check = dict(current.get("oa_check") or {})
            if path is None:
                note = "免费全文 PDF 缺失、不可读或与核验记录不符，未保留为完成"
                if not check.get("file_unavailable"):
                    self.store.update(item_id, oa_check=dict(check, file_unavailable=True), note=note)
                if automatic:
                    return False
                raise ValueError(note)
            check.pop("file_unavailable", None)
            extra = VERSION_NOTE.get(check.get("version") or "", "")
            note = "已自动保留核对通过的免费全文" + extra if automatic else "已确认保留免费全文文件"
            self.store.update(item_id, done_via="oa", status="checked", note=note, oa_check=check, oa_auto_kept=automatic, **fields)
        self.store.event(note + "：" + (item.get("title") or "")[:40])
        return True

    def oa_discard(self, item_id):
        """User sends the item to 科研通: the file stays on disk but is listed in oa_rejected_files."""
        item = self._oa_review_item(item_id)
        old = item.get("oa_check") or {}
        archived = dict(pdf=item["pdf"], verification=item.get("verification"), source=old.get("source"), time=clock())
        self.store.update(item_id, pdf="", verification=None, status="ready", note="",
                          oa_check=dict(old, status="skipped", time=clock()),
                          oa_rejected_files=list(item.get("oa_rejected_files", [])) + [archived])
        self.store.event("未采用免费全文文件（文件保留在本机），改向科研通求助：" + (item.get("title") or "")[:40])

    def execute(self, planned):
        if planned["requires_user"] or planned["action"] in self.PASSIVE:
            return False
        if planned["action"] in ("publish", "prepare", "adopt", "reject", "download") and self.store.action_block(self.accounts.active_id):
            return False
        if planned["action"] in ("publish", "prepare"):
            target = self.store.get(planned["item_id"])
            if not target or stage_of(target) != "queued" or target.get("request_confirmed") is not True:
                return False
            from ablesci.flow import intake
            if intake.use_local_result(self.store, target):
                return False
        if planned["action"] == "oa_fetch":
            self.oa_start(planned["item_id"])
            return True
        if planned["action"] == "publish":
            if account_publish_gate(self.store.snapshot(), self.accounts.active_id)["blocked"]:
                return False
            if self.publish_limiter.wait_seconds() > 0:
                return False   # publish spacing (>= 60 s) or the hourly cap: the pipeline just waits
        if planned.get("mcp_authorized"):
            self.agent.enqueue(planned["action"], planned["item_id"],
                               {"mcp_scope": {"account_id": self.accounts.active_id,
                                              "item_id": planned["item_id"], "auto": planned.get("mcp_auto", True),
                                              "generation": self.store.snapshot().get("preferences", {}).get("mcp_action_generation", 0)}})
        else:
            self.agent.enqueue(planned["action"], planned["item_id"])
        if planned["action"] == "publish":
            self.publish_limiter.record()
        return True

    def tick(self, when=None):
        """One scheduling pass; returns the step that was enqueued, else None.
        The local open-access step is evaluated on its own every tick: no 科研通-side wait (attention, awaiting
        decision, downloading) or busy browser holds it back. It still runs single-concurrency, in its own thread."""
        if not self.enabled():
            return None
        self.last_tick = clock()
        started = None
        local = None if self.oa_running else self.local_plan()
        if local:
            try:
                self.oa_start(local["item_id"])
                started = local
            except ValueError:
                pass
        if self.agent.busy or not self.agent.commands.empty():
            return started
        planned = self.plan(when, local=False)[3]
        try:
            return planned if self.execute(planned) else started
        except ValueError:
            return started
