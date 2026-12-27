"""Publishing a request (single paper): lookup layer, reward, confirm prompts, stop/retry (BrowserAgent mixin, moved unchanged from browser_agent.py in refactor stage 3)."""
from contextlib import contextmanager
import re
import time
from datetime import datetime
from ablesci.flow import intake, task_budget, lookups
from ablesci.website import publish_policy as pp
from ablesci.website import reference_check
from ablesci.flow import settings as app_settings
from ablesci.flow.core import doi_value, now, retracted_dois
from ablesci.papers.metadata import fetch_metadata
from ablesci.flow.pipeline import stage_of, account_publish_gate, publish_retry_waiting
from ablesci.website.agent_common import PreconditionError, RetryScheduled


class PublishMixin:
    def publish_stop(self, item_id, kind, reason, check=None, pause=False, notify_kind="needs_action", gate_acknowledged=False):
        """Nothing is (or no longer can be) submitted: item -> attention with what was read and a screenshot, then stop."""
        if kind == "gate":
            # The site wants an answered request handled first: not an error. Nothing was submitted, the item stays queued;
            # Keep the account paused until the next successful status sync.
            self.store.update_account(account_id=self.accounts.active_id, site_gate=datetime.now().astimezone().isoformat(),
                                      site_gate_sync_issue=None, site_gate_ack_required=False)
            acknowledged = True if gate_acknowledged else self.acknowledge_publish_gate()
            if acknowledged:
                self.store.event("已确认阅读科研通的未处理应助提示。", item_id=item_id, kind="publish")
            elif acknowledged is False:
                self.store.update_account(account_id=self.accounts.active_id, site_gate_ack_required=True)
            self.store.event("求助未提交：" + reason, item_id=item_id, kind="publish", action="focus")
            self.notify_user(notify_kind, f"publish:{item_id}:{kind}", "需先处理应助", reason)
            raise PreconditionError(reason)
        shot = ""
        page = getattr(self, "page", None)
        if page is not None:
            try:
                folder = self.store.root / "screenshots"
                folder.mkdir(exist_ok=True)
                target = folder / f"publish-{item_id}-{datetime.now():%H%M%S}.png"
                page.screenshot(path=str(target), mask=[page.locator("input")])
                shot = str(target.relative_to(self.store.root))
            except Exception:
                shot = ""
        self.store.update(item_id, status="attention", note=reason, publish_blocked=True,
                          publish_check=dict(check or {}, kind=kind, reason=reason, time=now(), screenshot=shot))
        self.store.event("求助未提交：" + reason, item_id=item_id, kind="publish", action="focus")
        if pause:
            self.store.update_preferences(pipeline_enabled=False)
            self.store.event("已暂停自动流程：科研通提示账号受限或次数已达上限。请先在科研通确认原因。", item_id=item_id, kind="publish", action="focus")
        self.notify_user(notify_kind, f"publish:{item_id}:{kind}", "求助需处理" if notify_kind == "needs_action" else "最低悬赏上调，待确认", reason)
        raise ValueError(reason)

    def fill_form_from_verified(self, item_id, layer, doi, ref_title, check):
        """The DOI lookup came back empty: confirm the reference with Crossref / PubMed, close the empty popup and fill the
        form ourselves (DOI, title, official link, type, authors/source). Not confirmed -> stop, nothing is posted."""
        # Compare with the title as the list cited it. A title that was itself looked up from this DOI would make the check
        # circular (a real DOI attached to an invented citation would pass), so then only the DOI's existence is confirmed.
        item = self.store.get(item_id) or {}
        result = reference_check.verify_item(item)
        check["reference_check"] = result
        self.store.update(item_id, reference_check=result)
        if not result["verified"]:
            self.publish_stop(item_id, "unverified_reference",
                              "科研通识别不出该 DOI，Crossref / PubMed 尚无法确认这条引用（%s）。未提交；未核实不等于不存在，请核对引用或稍后重新核查"
                              % "；".join(result["problems"][:3]), check)
        values = reference_check.form_values(result["record"])
        check.update(filled_from="、".join(result["sources"]), form_values=values)
        page = self.page
        manual = layer.locator("a, button, span").filter(has_text=re.compile(r"^\s*信息有误[，,]?\s*手动填写\s*$"))
        if manual.count() == 1:
            manual.first.click()
        else:
            close = layer.locator(".layui-layer-close")
            if close.count() == 1:
                close.first.click()
            else:
                ack = layer.locator(".layui-layer-btn a").filter(has_text=re.compile(r"^\s*(?:确定|知道了|关闭|返回修改)\s*$"))
                if ack.count() != 1:
                    self.publish_stop(item_id, "lookup_confirm", "未找到关闭空识别结果的唯一入口，未填写或提交", check)
                ack.first.click()
        page.wait_for_timeout(500)
        for selector, value in (("#Assist-doi", values["doi"]), ("#Assist-title", values["title"]), ("#Assist-url", values["url"])):
            page.locator(selector).fill(value)
        if values["note"]:
            page.locator("#Assist-note").fill(values["note"])
        # layui draws each radio as the <div> right after the hidden <input>; clicking it also updates #point-low
        page.locator('input[name="Assist[type]"][value="%s"] + div' % values["type_value"]).first.click()
        page.wait_for_timeout(500)
        try:
            chosen = page.locator('input[name="Assist[type]"]:checked').get_attribute("value")
        except Exception:
            chosen = None
        if chosen != values["type_value"]:
            self.publish_stop(item_id, "form_mismatch", "未能在表单中选中文献类型“%s”，未提交" % values["type_label"], dict(check, form_type=chosen))
        how = "DOI 与清单中的标题一致" if result.get("against") == "cited title" else "DOI 存在（清单只给了 DOI，无法比对引用标题）"
        self.store.event("科研通识别不出该 DOI；已用 %s 核实：%s（%s），按核实的信息填写表单。" % (check["filled_from"], how, values["type_label"]),
                         item_id=item_id, kind="publish")
        return values

    def reference_title(self, item, doi, email):
        """The public (OpenAlex/Crossref) title this item is compared against; '' when none can be had."""
        for key in ("metadata_ref", "metadata"):
            title = (item.get(key) or {}).get("title")
            if title:
                return str(title)
        try:
            record = fetch_metadata(doi, self.store.root, email)
            if record.get("status") == "available" and record.get("title"):
                return str(record["title"])
        except Exception:
            pass
        return ""

    def require_verified_reference(self, item, check):
        result = reference_check.verify_item(item)
        check["reference_check"] = result
        # Only defer a fresh preflight, before opening any website form or reserving points.
        prior = item.get("publish_retry") or {}
        retry = None
        if (result.get("retryable") and result.get("state") == "unavailable" and not result["verified"]
                and item.get("request_confirmed") is True and not item.get("publish_blocked")
                and not item.get("publish_action") and prior.get("kind") in (None, "reference")):
            retry = lookups.schedule("reference", prior.get("count", 0))
        with self.store.lock:
            current = self.store.get(item["id"])
            if (not current or stage_of(current) != "queued" or current.get("account_id", "default") != self.accounts.active_id
                    or any(current.get(k) != item.get(k) for k in ("doi", "title", "submitted_reference", "request_confirmed",
                           "request_reward", "publish_blocked", "publish_action", "publish_retry"))):
                raise PreconditionError("核对期间条目或授权已变化，未继续发布")
            fields = dict(reference_check=result)
            if retry:
                fields.update(publish_retry=retry, note="书目接口暂时不可用，将于 %s 自动重试，尚未提交" % retry["next_at"][11:19])
            elif prior.get("kind") == "reference":
                fields.update(publish_retry=None, note="")
            self.store.update(item["id"], **fields)
        if retry:
            raise RetryScheduled(fields["note"])
        if not result["verified"]:
            self.publish_stop(item["id"], "unverified_reference", "Crossref / PubMed 无法确认原始引用（%s），未打开科研通发布页、未提交。核实失败不等于文献不存在，请检查 DOI、标题、作者或稍后重试。" % "；".join(result["problems"][:3]), check)
        return result["record"]["title"]

    def wait_lookup_layer(self, item_id, check):
        """Wait (<= 50 s) for the 智能提取 result layer; known failure wording stops immediately."""
        deadline = time.monotonic() + 50
        for _ in range(50):
            for layer, text in self.visible_layers():
                failure = pp.classify_failure(text)
                if failure:
                    self.publish_stop(item_id, failure["kind"], failure["message"], dict(check, layer_text=text[:500]), pause=failure["pause"])
                if pp.lookup_missing(text):
                    return layer, text
                # Title queries show 相似度; an exact DOI query shows only 标题/DOI/期刊/作者 + three buttons (real page, 2026-10-20).
                if "相似度" in text or ("DOI" in text and "标题" in text and "信息正确" in text):
                    return layer, text
                if re.search(r"未(找到|查到|检索到)|没有找到|查询失败|识别失败|无法识别", text):
                    self.publish_stop(item_id, "lookup_failed", "科研通未能识别该 DOI：" + " ".join(text.split())[:80], dict(check, layer_text=text[:500]))
            self.page.wait_for_timeout(1000)
            if time.monotonic() > deadline:
                break
        self.publish_stop(item_id, "lookup_timeout", "科研通在 50 秒内未返回识别结果，未提交。请打开求助页面查看", check)

    def assert_publish_gate(self, data, account_id):
        blocked = account_publish_gate(data, account_id)
        if blocked["blocked"]:
            raise _PublishGateBlocked(blocked["reason"])

    def publish_gate_layers(self):
        return [layer for layer, text in self.visible_layers() if pp.is_publish_gate_notice(text)]

    def acknowledge_publish_gate(self):
        """Return True after acknowledgement, False for an unsafe visible notice, or None if no notice appeared."""
        label = re.compile(r"^\s*(?:确定|知道了|我知道了|好的|关闭)\s*$")
        for _ in range(4):
            matches = [(layer, text) for layer, text in self.visible_layers()
                       if (pp.classify_failure(text) or {}).get("kind") == "gate"]
            if matches:
                if self.stop.is_set() or len(matches) != 1 or not pp.is_publish_gate_notice(matches[0][1]):
                    return False
                controls = matches[0][0].locator(".layui-layer-btn a, button")
                button = controls.filter(has_text=label)
                if controls.count() != 1 or button.count() != 1:
                    return False
                try:
                    self.assert_mcp_authority()
                    button.first.click(timeout=3000)
                except Exception:
                    return False
                return True
            if self.stop.is_set():
                return None
            self.page.wait_for_timeout(250)
        return None

    @contextmanager
    def native_publish_notices(self):
        """Handle native informational alerts during one submit action; cancel other native dialog actions."""
        page = self.page
        notice = dict(refused=False, acknowledged=False, other=False)

        def handle(dialog):
            if dialog.type == "alert" and pp.is_publish_gate_notice(dialog.message) and not notice["refused"] and not self.stop.is_set():
                notice["refused"] = True
                try:
                    self.assert_mcp_authority()
                    dialog.accept()
                except Exception:
                    dialog.dismiss()
                else:
                    notice["acknowledged"] = True
            else:
                notice["other"] = True
                dialog.dismiss()

        page.on("dialog", handle)
        try:
            yield notice
        finally:
            page.remove_listener("dialog", handle)

    def check_publish_notices(self, native_notice):
        if native_notice.get("refused") or self.publish_gate_layers():
            raise _SiteGateRefused(native_notice.get("acknowledged", False))

    def check_publication(self, original, account_id, attempt):
        """The browser can wait on more than one confirmation after the initial form."""
        with self.store.lock:
            data = self.store.data
            iid = original["id"]
            item = self.assert_site_action(iid, account_id)
            self.assert_publish_gate(data, account_id)
            prefs = data.get("preferences", {})
            account = data.get("account_metrics", {}).get(account_id, {})
            key = app_settings.publish_spend_key(iid)
            reserved = (account.get("spend_pending") or {}).get(key, {})
            reward = attempt["point"]
            if (item.get("publish_action") != attempt or item.get("assist_url")
                    or attempt["generation"] != prefs.get("mcp_action_generation", 0)
                    or reserved.get("point") != reward or reserved.get("day") != datetime.now().astimezone().date().isoformat()
                    or any(item.get(k) != original.get(k) for k in
                           ("account_id", "title", "doi", "submitted_reference", "request_confirmed", "request_reward"))):
                raise PreconditionError("求助授权或待核实金额已变化，已停止")
            problem = (task_budget.block(data, account_id, key, reward)
                       or app_settings.cap_block(prefs, account, 0)
                       or app_settings.balance_reserve_block(data, account_id, key, reward))
            if problem:
                raise PreconditionError(problem)
            self.check_publish_consent(item, prefs, reward)

    def check_publish_consent(self, item, prefs, reward):
        if item.get("task_mode") in ("local", "free"):
            raise PreconditionError("任务只允许免费获取，未发布")
        if item.get("requires_preview") or item.get("resume_required"):
            raise PreconditionError("这篇文献尚未获准发布，请先重新预览确认")
        if item.get("request_auto_confirmed") and (not app_settings.ai_takeover(prefs, self.accounts.active_id)
                or reward > app_settings.smart(prefs)["auto_confirm_max"]):
            raise PreconditionError("免确认额度已调整，未继续操作")
        if item.get("task_id"):
            task = self.store.data.get("tasks", {}).get(item["task_id"], {})
            batch = intake.find_batch(self.store, item["task_id"])
            if task.get("export_error") or (batch and batch.get("initializing")):
                raise PreconditionError("任务交付被暂停，请先核对交付目录")
            if not item.get("request_confirmed"):
                raise PreconditionError("任务尚未确认悬赏，未发布")
        try:
            intake.check_library(self.store, [item])
        except ValueError as exc:
            raise PreconditionError(str(exc)) from exc
        if (intake.classify(item)["retracted"] or doi_value(item.get("doi") or "") in retracted_dois(self.store.data)) and not item.get("reviewed_retraction"):
            raise PreconditionError("文献有撤稿提示，请本人核实并重新预览确认")

    def confirm_quick_tip(self, account_id, native_notice, original, attempt):
        """Confirm '直接提交' only after every check has passed."""
        for _ in range(4):
            self.check_publish_notices(native_notice)
            if native_notice.get("other"):
                raise ValueError("科研通出现无法确认的浏览器提示")
            for layer, text in self.visible_layers():
                if "快捷提示" in text:
                    button = layer.locator(".layui-layer-btn a", has_text="直接提交")
                    if button.count() != 1:
                        return "出现“快捷提示”，但未找到唯一的“直接提交”按钮，未提交"
                    self.check_publication(original, account_id, attempt)
                    button.first.click()
                    return ""
            self.page.wait_for_timeout(500)
        return ""

    def reserve_publication(self, item_id, account_id, reward, close_at, check, balance, *, original=None):
        blocked = ""

        def reserve(data, item):
            nonlocal blocked
            self.assert_site_action(item_id, account_id)
            self.check_publish_consent(item, data.get("preferences", {}), reward)
            attempt["generation"] = data.get("preferences", {}).get("mcp_action_generation", 0)
            if original is not None and original.get("_start_generation", attempt["generation"]) != attempt["generation"]:
                raise PreconditionError("发布前授权已改变，请重新核对")
            if item.get("publish_action") or item.get("assist_url") or stage_of(item) != "queued":
                raise PreconditionError("仅可发布尚未发布、未尝试过的本地求助")
            # The form and any second confirmation dialog can outlive the user's original authorization.
            if original is not None and any(item.get(k) != original.get(k) for k in
                                            ("account_id", "title", "submitted_reference", "doi", "request_confirmed", "request_reward")):
                raise PreconditionError("求助条目或悬赏授权已变更，未提交")
            self.assert_publish_gate(data, account_id)
            prefs = data.get("preferences", {})
            base = item.get("request_reward") or intake.default_reward(prefs, balance)
            if reward > base:
                ok, why = pp.raise_decision(reward, balance, app_settings.raise_settings_for(prefs, account_id, base))
                if not ok:
                    raise PreconditionError("未提交：" + why)
            key = app_settings.publish_spend_key(item_id)
            blocked = task_budget.block(data, account_id, key, reward)
            if blocked:
                return dict(spending_wait=dict(kind="task_budget", points=reward), publish_blocked=True, note=blocked)
            floor = app_settings.balance_reserve_block(data, account_id, key, reward, balance=balance)
            if floor:
                raise PreconditionError("未提交：" + floor)
            blocked = app_settings.reserve_spend(data, account_id, key, reward, datetime.fromisoformat(stamp))
            if blocked:
                return dict(spending_wait=dict(kind="daily_cap", points=reward), note=blocked)
            return dict(publish_action=attempt, publish_check=dict(check, kind="submitting", time=stamp))

        with self.store.site_spending_lock(account_id):
            if self.stop.is_set():
                raise PreconditionError("已停止，未发布")
            stamp = now()
            attempt = dict(status="attempted", point=reward, close_at=close_at, time=stamp)
            self.store.mutate_item(item_id, reserve)
        if blocked:
            raise PreconditionError("未提交：" + blocked)
        return attempt

    def update_publish_attempt(self, item_id, account_id, attempt, *, uncertain=False):
        def update(data, item):
            if item.get("publish_action") != attempt:
                return None
            if uncertain:
                return dict(publish_action=dict(attempt, status="uncertain"))
            app_settings.resolve_spend(data, account_id, app_settings.publish_spend_key(item_id), charged=False)
            return dict(publish_action=None)

        self.store.mutate_item(item_id, update)

    def publish(self, item_id):
        item = self.store.get(item_id)
        if not item or item["source"] == "demo":
            raise PreconditionError("请先导入真实 DOI 或标题。演示数据不能提交到科研通")
        self.assert_account(item)
        account_id = self.accounts.active_id
        if stage_of(item) != "queued" or item.get("publish_action"):
            raise PreconditionError("仅可发布尚未发布、未尝试过的本地求助")
        if publish_retry_waiting(item, datetime.now().astimezone()):
            raise PreconditionError("正在等待书目核验重试，尚未提交")
        snapshot = self.store.snapshot()
        self.assert_publish_gate(snapshot, account_id)
        prefs = snapshot.get("preferences", {})
        item["_start_generation"] = prefs.get("mcp_action_generation", 0)
        doi = doi_value(item.get("doi", ""))
        check = dict(expected_doi=doi, item_title=item.get("title", ""))
        if not doi:
            self.publish_stop(item_id, "no_doi", "无 DOI 的文献不支持自动求助（科研通的智能提取需要 DOI）。请补充 DOI，或在科研通页面自行求助。", check)
        block = pp.auto_publish_block([item.get("title", "")], doi)
        if block:
            self.publish_stop(item_id, "not_auto", block, check)

        ref_title = self.require_verified_reference(item, check)
        check["reference_title"] = ref_title
        current = self.store.snapshot()
        if doi in retracted_dois(current) and not item.get("reviewed_retraction"):
            self.publish_stop(item_id, "retracted", "文献有撤稿提示，请本人核实后重新预览", check)
        try:
            intake.check_library(self.store, [item])
        except ValueError as exc:
            self.publish_stop(item_id, "library_check", str(exc), check)
        block = pp.auto_publish_block([ref_title], doi)
        if block:
            self.publish_stop(item_id, "not_auto", block, check)
        self.assert_publish_gate(self.store.snapshot(), account_id)
        revision = app_settings.points_revision(self.store, account_id)
        self.goto("/assist/create", interactive=False)
        try:
            points = self.read_points()
        except Exception:
            points = None
        if points is not None:
            app_settings.refresh_points(self.store, account_id, points, revision)
        snapshot = self.store.snapshot()
        self.assert_publish_gate(snapshot, account_id)
        current_points = snapshot.get("account_metrics", {}).get(account_id, {}).get("points")
        if type(current_points) is int:
            points = min(points, current_points) if type(points) is int else current_points
        page = self.page
        if pp.page_restricted(page.locator("body").inner_text(timeout=5000)):
            failure = pp.classify_failure("受限")
            self.publish_stop(item_id, failure["kind"], failure["message"], check, pause=True)
        base = item.get("request_reward") or intake.default_reward(prefs, points)
        reserve = pp.raise_settings(prefs)["reserve"]
        if reserve and type(points) is not int:
            self.publish_stop(item_id, "reserve_points", "余额未知，无法核对保留的 %d 积分，请先同步积分再重新确认" % reserve, check)
        if isinstance(points, int) and not isinstance(points, bool) and base > points - reserve:
            self.publish_stop(item_id, "reserve_points", "悬赏 %d 积分将使剩余积分低于保留值（现有 %d，保留 %d），未提交。请调整悬赏或保留积分" % (base, points, reserve), check)

        # 1) 智能提取：只用 DOI
        page.locator("#onekey").fill(doi)
        with self.throttled():
            page.locator("button.onekey-search").click()
        layer, text = self.wait_lookup_layer(item_id, check)
        self.assert_publish_gate(self.store.snapshot(), account_id)
        scraped = pp.parse_lookup_text(text)
        check.update(doi=scraped["doi"], title=scraped["title"], similarity=scraped["similarity"], journal=scraped["journal"],
                     type=scraped["type"], min_reward=scraped["min_reward"], layer_text=scraped["text"][:600])
        seen = list(self.store.snapshot().get("account_metrics", {}).get(self.accounts.active_id, {}).get("min_reward_seen") or [])
        if isinstance(scraped["min_reward"], int):
            self.store.update_account(account_id=self.accounts.active_id, min_reward_seen=(seen + [scraped["min_reward"]])[-10:])
        if pp.min_reward_jump(scraped["min_reward"], seen):
            # A jump alone is ambiguous (a 10-point journal followed by a 50-point publisher is normal), so warn only;
            # the reward-raise setting still decides whether to pay, and explicit "受限" page text still pauses.
            self.store.event("提示：页面要求的最低悬赏变为 %d 积分（此前约 %d）。可能是该出版社要求较高，也可能是账号受限，建议在科研通查看。"
                             % (scraped["min_reward"], min(seen[-5:])), kind="needs_action", item_id=item_id)
            check["min_reward_jump"] = True

        if pp.lookup_undefined(scraped) or pp.lookup_missing(text):
            # 科研通 did not recognise the DOI (user rule, 2026-11-10): no blind retries, and never a request for a
            # reference nobody can confirm. Crossref / PubMed must confirm DOI + title; that record then fills the form.
            values = self.fill_form_from_verified(item_id, layer, doi, ref_title, check)
            ref_title = values["title"]
            scraped.update(doi=doi, type=None, min_reward=None, similarity=None)
        else:
            # 2) 二次核对：DOI 精确一致、标题与公开记录 >= 0.90、相似度 >= 50（任何文献类型都可以；费用由最低悬赏规则把关）
            problems = pp.evaluate_lookup(doi, ref_title, scraped)
            if problems:
                self.publish_stop(item_id, "lookup_mismatch", "弹窗中的识别结果与该文献不符，已停止：" + "；".join(problems), dict(check, problems=problems))
            block = pp.auto_publish_block([scraped["title"]], scraped["doi"])
            if block:
                self.publish_stop(item_id, "not_auto", block, check)

            # 3) 填入表单：只点「信息正确，还需修改」（只填表、不发布）；绝不点「信息正确，直接发布」（会跳过本地核对直接提交）
            buttons = layer.locator("a, button, span").filter(has_text=re.compile(r"^\s*信息正确[，,]\s*还需修改\s*$"))
            if buttons.count() != 1:
                buttons = layer.locator(".layui-layer-btn a", has_text=re.compile(r"^\s*(?:确定|确认|使用|填入|填充|采用)"))
            if buttons.count() != 1:
                self.publish_stop(item_id, "lookup_confirm", "未找到唯一的“信息正确，还需修改”按钮，未提交。请在页面中手动操作", check)
            buttons.first.click()
        page.wait_for_timeout(800)
        got_doi = doi_value(page.locator("#Assist-doi").input_value())
        got_title = page.locator("#Assist-title").input_value()
        if got_doi != doi or pp.title_similarity(got_title, ref_title) < pp.TITLE_MIN:
            self.publish_stop(item_id, "form_mismatch", "表单中的 DOI 或标题与该文献不一致，未提交", dict(check, form_doi=got_doi, form_title=got_title))
        # DOI lookups don't show type / minimum in the popup: read them from the filled form instead.
        try:
            type_value = page.locator('input[name="Assist[type]"]:checked').get_attribute("value")
        except Exception:
            type_value = None
        check["form_type"] = type_value
        if not type_value and not scraped.get("type"):
            # The site's DOI lookup preselects the type (journal "1", book chapter "4" seen on the real page). With no
            # type at all the request would be guesswork, so stop rather than submit an incomplete form.
            self.publish_stop(item_id, "type_unknown", "科研通没有识别出文献类型（表单未选类型），未提交。请在科研通手动求助", check)
        if not pp.is_journal(scraped.get("type"), type_value):
            self.store.event("非期刊文献（%s），按科研通要求的最低悬赏处理。" % (scraped.get("type") or "表单类型 %s" % type_value),
                             item_id=item_id, kind="publish")
        if scraped["min_reward"] is None:
            try:
                low = re.search(r"\d+", page.locator("#point-low").first.inner_text(timeout=3000))
                scraped["min_reward"] = int(low.group()) if low else None
            except Exception:
                pass
        if scraped["min_reward"] is None:
            self.publish_stop(item_id, "lookup_mismatch", "未读取到页面要求的最低悬赏，未提交", check)
        check["min_reward"] = scraped["min_reward"]

        # 4) 悬赏 = max(用户悬赏, 页面最低值)，被提高时按设置处理
        reward, minimum = base, scraped["min_reward"]
        if minimum > base:
            ok, why = pp.raise_decision(minimum, points, app_settings.raise_settings_for(prefs, self.accounts.active_id, base))
            if not ok:
                self.publish_stop(item_id, "min_reward_raised", why + "（当前设置的悬赏为 %d 积分）" % base, dict(check, needed=minimum, base=base), notify_kind="min_bounty")
            reward = minimum
        if isinstance(points, int) and reward > points:
            self.publish_stop(item_id, "points_short", "积分不足：需要悬赏 %d 积分，现有 %d" % (reward, points), dict(check, needed=reward))

        over = app_settings.cap_block(prefs, self.store.snapshot().get("account_metrics", {}).get(self.accounts.active_id, {}), reward)
        if over:
            self.store.update(item_id, spending_wait=dict(kind="daily_cap", points=reward), note=over)
            raise PreconditionError("未提交：" + over)
        page.locator("#Assist-point").fill(str(reward))
        if str(page.locator("#Assist-point").input_value()).strip() != str(reward):
            self.publish_stop(item_id, "form_mismatch", "悬赏积分未能填入表单，未提交", check)
        try:
            close_at = str(page.locator("#Assist-close_at").input_value())[:40]
        except Exception:
            close_at = ""
        check.update(reward=reward, close_at=close_at)

        # 5) 提交
        submit = page.locator("#form-submit-btn")
        if submit.count() != 1:
            self.publish_stop(item_id, "no_submit", "无法唯一确认发布入口，未提交。请在已填写的表单中手动发布", check)
        if self.stop.is_set():
            raise ValueError("已停止，未发布")
        self.assert_mcp_authority()

        attempt = None
        native_notice = {}
        try:
            with self.throttled(), self.native_publish_notices() as native_notice:
                with page.expect_response(lambda r: "check-before-assist-create" in r.url, timeout=30000) as info:
                    attempt = self.reserve_publication(item_id, account_id, reward, close_at, check, points, original=item)
                    self.check_publication(item, account_id, attempt)
                    submit.click()
                    tip_error = self.confirm_quick_tip(account_id, native_notice, item, attempt)
                    if tip_error:
                        raise _TipError(tip_error)
            self.check_publish_notices(native_notice)
            data = info.value.json()
        except _SiteGateRefused as exc:
            self.update_publish_attempt(item_id, account_id, attempt)
            self.publish_stop(item_id, "gate", pp.GATE_FAILURE_MESSAGE, gate_acknowledged=exc.acknowledged)
        except _PublishGateBlocked:
            # A visible quick confirmation was left untouched. No publication took place.
            if attempt is not None:
                self.update_publish_attempt(item_id, account_id, attempt)
            raise
        except _TipError as exc:
            self.update_publish_attempt(item_id, account_id, attempt)
            self.publish_stop(item_id, "quick_tip", str(exc), check)
        except Exception:
            if attempt is None:
                raise
            if native_notice.get("refused") or self.publish_gate_layers():
                self.update_publish_attempt(item_id, account_id, attempt)
                self.publish_stop(item_id, "gate", pp.GATE_FAILURE_MESSAGE, gate_acknowledged=native_notice.get("acknowledged", False))
            self.update_publish_attempt(item_id, account_id, attempt, uncertain=True)
            raise ValueError("发布结果未确认。请在科研通“我的求助”查看，不自动重复提交")
        data = data if isinstance(data, dict) else {}
        code, message = data.get("code"), str(data.get("msg") or "")
        if code == 1:
            self.update_publish_attempt(item_id, account_id, attempt)
            failure = pp.classify_failure(message)
            if failure:
                self.publish_stop(item_id, failure["kind"], failure["message"], dict(check, site_message=message[:200]), pause=failure["pause"])
            self.publish_stop(item_id, "site_refused", "科研通未接受本次提交：" + (message[:120] or "未说明原因") + "（未重试）", dict(check, site_message=message[:200]))
        if code == 2:
            self.update_publish_attempt(item_id, account_id, attempt)
            attempt = self.handle_confirm_prompt(item, account_id, message, reward, points, prefs, check)
            reward = attempt["point"]
        elif code != 0:
            self.update_publish_attempt(item_id, account_id, attempt, uncertain=True)
            raise ValueError("发布结果未确认。请在科研通“我的求助”查看，不自动重复提交")
        try:
            confirmed = self.wait_published()
        except Exception:
            self.update_publish_attempt(item_id, account_id, attempt, uncertain=True)
            raise
        if not confirmed:
            self.update_publish_attempt(item_id, account_id, attempt, uncertain=True)
            raise ValueError("发布结果未确认，下次同步将按标题自动对应，不自动重复提交")
        # Adopt the new request as a website-owned record so later syncs match it by URL.
        check["reward"] = reward
        if not self.complete_publication(item_id, page.url, account_id, check=check):
            self.update_publish_attempt(item_id, account_id, attempt, uncertain=True)
            raise ValueError("发布结果未确认，求助详情与本地记录冲突，请在科研通“我的求助”核实")
        self.store.event("已发布求助，悬赏 %d 积分，等待同步状态。" % reward, item_id=item_id, kind="publish")

    def handle_confirm_prompt(self, item, account_id, message, reward, points, prefs, check):
        """code 2 「确认提示」. Only a pure “最低悬赏被提高” within the person's setting may be accepted; anything else stops."""
        item_id = item["id"]
        page = self.page
        if pp.is_publish_gate_notice(message):
            self.publish_stop(item_id, "gate", pp.GATE_FAILURE_MESSAGE)
        layer, text = None, ""
        for _ in range(8):
            for candidate, content in self.visible_layers():
                if pp.is_publish_gate_notice(content):
                    self.publish_stop(item_id, "gate", pp.GATE_FAILURE_MESSAGE)
                if "确认提示" in content or "仍然提交" in content:
                    layer, text = candidate, content
            if layer is not None:
                break
            page.wait_for_timeout(500)
        full = (message + "\n" + text).strip()
        check = dict(check, confirm_text=full[:400])
        if layer is None:
            self.publish_stop(item_id, "code2_unknown", "科研通要求再次确认，但未出现确认窗口，未提交：" + " ".join(message.split())[:100], check)
        failure = pp.classify_failure(full)
        if failure:
            self.publish_stop(item_id, failure["kind"], failure["message"], check, pause=failure["pause"])
        self.assert_publish_gate(self.store.snapshot(), account_id)
        needed = pp.parse_raise(full)
        if needed is None or needed <= reward:
            self.publish_stop(item_id, "code2_other", "科研通弹出了需用户亲自查看的确认提示（并非单纯的“最低悬赏上调”），未提交：" + " ".join(full.split())[:140], check)
        agreed = item.get("request_reward") or reward
        ok, why = pp.raise_decision(needed, points, app_settings.raise_settings_for(prefs, self.accounts.active_id, agreed))
        if not ok:
            self.publish_stop(item_id, "min_reward_raised", why + "（当前设置的悬赏为 %d 积分）" % reward, dict(check, needed=needed, min_reward=needed, base=reward), notify_kind="min_bounty")
        over = app_settings.cap_block(prefs, self.store.snapshot().get("account_metrics", {}).get(self.accounts.active_id, {}), needed)
        if over:
            self.store.update(item_id, spending_wait=dict(kind="daily_cap", points=needed), note=over)
            raise PreconditionError("未提交：" + over)
        button = layer.locator(".layui-layer-btn a", has_text="仍然提交")
        if button.count() != 1:
            self.publish_stop(item_id, "code2_other", "未找到唯一的“仍然提交”按钮，未提交", check)
        if self.stop.is_set():
            raise ValueError("已停止，未发布")
        with self.throttled():
            attempt = self.reserve_publication(item_id, account_id, needed, check.get("close_at", ""),
                                                dict(check, reward=needed), points, original=item)
            try:
                with self.native_publish_notices() as native_notice:
                    self.check_publication(item, account_id, attempt)
                    button.first.click()
                    self.check_publish_notices(native_notice)
                    if native_notice.get("other"):
                        raise ValueError("科研通出现无法确认的浏览器提示")
            except _SiteGateRefused as exc:
                self.update_publish_attempt(item_id, account_id, attempt)
                self.publish_stop(item_id, "gate", pp.GATE_FAILURE_MESSAGE, gate_acknowledged=exc.acknowledged)
            except Exception:
                self.update_publish_attempt(item_id, account_id, attempt, uncertain=True)
                raise
        self.store.event("科研通将最低悬赏上调至 %d 积分，已按设置自动接受。" % needed, item_id=item_id, kind="publish")
        return attempt



class _SiteGateRefused(PreconditionError):
    def __init__(self, acknowledged):
        self.acknowledged = acknowledged
        super().__init__(pp.GATE_FAILURE_MESSAGE)


class _PublishGateBlocked(PreconditionError):
    pass


class _TipError(Exception):
    pass
