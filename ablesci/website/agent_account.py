"""Log-in, account sync and points, matching published requests, prepare/review pages (BrowserAgent mixin, moved unchanged from browser_agent.py in refactor stage 3)."""
import re
from collections import Counter
from datetime import datetime
from urllib.parse import parse_qs, urljoin, urlsplit
from ablesci.flow.core import normalize, site_url, checkin_result, now
from ablesci.flow import settings as app_settings
from ablesci.flow.pipeline import WAITING, FULFILLED, DONE, account_publish_gate
from ablesci.website.agent_common import BASE, PreconditionError


ASSIST_PAGINATION = '.pagination a[href], a[rel~="next"], a[rel~="prev"]'
EMPTY_ASSIST_LIST = re.compile(r"^\s*(?:暂无|没有|无|未找到)\s*(?:求助(?:记录)?|记录|数据)[。！.]?\s*$")


def assist_page_number(url):
    """Accept only pagination for the unfiltered account listing on the configured site."""
    if not isinstance(url, str):
        return None
    try:
        parts = urlsplit(url)
        query = parse_qs(parts.query, keep_blank_values=True, strict_parsing=True)
    except ValueError:
        return None
    if parts._replace(query="", fragment="").geturl() != BASE + "/my/assist-my" or set(query) - {"page", "per-page"}:
        return None
    if any(len(values) != 1 or not re.fullmatch(r"[1-9][0-9]{0,6}", values[0]) for values in query.values()):
        return None
    return int(query.get("page", ["1"])[0])


def assist_id(url):
    if not site_url(url, "/assist/detail"):
        return None
    return parse_qs(urlsplit(url).query)["id"][0]


class AccountMixin:
    def login(self, _, credentials=None):
        self.ensure(interactive=True)
        with self.throttled():
            self.open_page(BASE + "/site/login")
        if not credentials:
            self.store.event("已打开独立浏览器，可自行登录，也可在软件中输入账号密码自动登录。")
            return
        if "/site/login" not in self.page.url:
            self.store.update_account(account_id=self.accounts.active_id, last_login_time=now())
            self.store.event("独立浏览器已有登录状态，可同步本人求助。")
            return
        self.page.get_by_role("combobox", name="登录邮箱（必填）").fill(credentials["email"])
        self.page.get_by_role("textbox", name="登录密码（必填）").fill(credentials["password"])
        self.page.get_by_role("button", name="登录", exact=True).click()
        try:
            self.page.wait_for_url(lambda url: "/site/login" not in str(url), timeout=45000)
        except Exception:
            body = self.page.locator("body").inner_text()
            if "邮箱或密码错误" in body:
                raise ValueError("登录失败：邮箱或密码错误。请核对后重试。")
            raise ValueError("登录未完成，请查看独立浏览器中的验证码、验证提示或网络状态。软件不会自动重试密码。")
        if "/site/" in self.page.url:
            raise ValueError("登录需要额外确认，请在独立浏览器中完成后再同步")
        self.store.update_account(account_id=self.accounts.active_id, last_login_time=now())
        self.store.event("账号密码登录成功，登录状态仅保留在本机独立浏览器中。可同步本人求助。")

    def signin(self, _):
        self.goto("/")
        with self.throttled():
            response = self.context.request.get(BASE + "/user/sign", timeout=30000)
        if not response.ok:
            raise ValueError("签到未正常返回，请查看科研通页面。未自动重试")
        try:
            result = response.json()
        except Exception:
            raise ValueError("签到未返回有效结果，请检查登录状态或验证提示")
        status = checkin_result(result)
        account_id = self.accounts.active_id
        revision = app_settings.points_revision(self.store, account_id)
        self.goto("/")
        balance = re.search(r"当前拥有\s*(\d+)\s*积分", self.page.locator("body").inner_text())
        fields = {"last_checkin_result": status, "last_checkin_time": now()}
        if balance:
            points = int(balance.group(1))
            app_settings.refresh_points(self.store, account_id, points, revision)
        self.store.update_account(account_id=account_id, **fields)
        self.store.event(status + (f"，页面显示 {points} 积分。" if balance else "。"))

    def read_points(self, *, page=None):
        if page is None:
            page = self.page
        text = page.locator("body").inner_text(timeout=5000)
        match = re.search(r"(?:当前拥有|您当前有|当前有|我的积分)[\s:：]*(\d+)\s*(?:积分)?", text)
        return int(match.group(1)) if match else None

    def read_assist_page(self):
        rows = {}
        unreadable, empty = False, False
        for row in self.page.locator("table tr").all():
            link = row.locator('a[href*="/assist/detail?id="]')
            cells = row.locator("td")
            count = link.count()
            if not count:
                if cells.count():
                    if EMPTY_ASSIST_LIST.fullmatch(row.inner_text()):
                        empty = True
                    else:
                        unreadable = True
                continue
            title = link.first.inner_text().strip()
            url = urljoin(BASE, link.first.get_attribute("href") or "")
            request_id = assist_id(url)
            if request_id is None:
                unreadable = True
                continue
            state = cells.last.inner_text().strip()
            if count != 1 or not title or state not in WAITING + FULFILLED + DONE or request_id in rows:
                unreadable = True
            rows[request_id] = (title, url, state)
        return rows, not unreadable and bool(rows) != empty

    def read_assist_listing(self, account_id, *, follow_pages):
        path = "/my/assist-my"
        first_url = BASE + path
        current_url = first_url
        visited = {1}
        remaining = {}
        rows = {}
        partial = "科研通求助列表有分页，本次未能核实全部页面。请在“我的求助”核对待确认应助并重新同步。"
        unreadable = "本次未能识别完整的科研通求助列表。请打开科研通“我的求助”核对待确认应助并重新同步。"
        while True:
            page_rows, valid = self.read_assist_page()
            overlap = rows.keys() & page_rows.keys()
            rows.update(page_rows)
            if not valid or overlap:
                return rows, unreadable
            for link in self.page.locator(ASSIST_PAGINATION).all():
                if not link.is_visible():
                    continue
                if not follow_pages:
                    return rows, partial
                href = link.get_attribute("href")
                if not isinstance(href, str) or not href.strip():
                    return rows, partial
                if href.strip().startswith("#"):
                    return rows, partial
                target = urljoin(current_url, href)
                number = assist_page_number(target)
                if number is None:
                    return rows, partial
                if number not in visited:
                    remaining[number] = target
            if not remaining:
                complete = len(visited) == max(visited)
                return rows, "" if complete else partial
            if self.stop.is_set() or self.accounts.active_id != account_id:
                return rows, partial
            current_page = min(remaining)
            current_url = remaining.pop(current_page)
            self.goto(current_url)
            if assist_page_number(self.page.url) != current_page:
                return rows, partial
            self.page.locator("table").wait_for()
            visited.add(current_page)

    def sync(self, _):
        # Record the attempt first so a failing sync is not retried on every scheduler tick.
        account_id = self.accounts.active_id
        started = datetime.now().astimezone().isoformat()
        self.store.update_account(account_id=account_id, last_sync_time=started)
        revision = app_settings.points_revision(self.store, account_id)
        self.goto("/my/assist-my")
        self.page.locator("table").wait_for()
        try:
            points = self.read_points()
        except Exception:
            points = None
        balance_synced = points is not None and app_settings.refresh_points(self.store, account_id, points, revision)
        follow_pages = account_publish_gate(self.store.snapshot(), account_id)["blocked"]
        rows, coverage_issue = self.read_assist_listing(account_id, follow_pages=follow_pages)

        registered = {assist_id(i.get("assist_url") or ""): i["id"] for i in self.store.snapshot()["items"]
                      if i.get("account_id", "default") == account_id and i.get("assist_url")}
        unknown_titles = Counter(normalize(title) for request_id, (title, _, _) in rows.items() if request_id not in registered)
        for request_id, (title, url, state) in rows.items():
            mine = registered.get(request_id)
            if not mine and unknown_titles[normalize(title)] == 1:
                # Only an unbound row and a unique same-title local action can confirm the attempted publication.
                mine = self.match_published(title, url, account_id)
                if mine and not self.complete_publication(mine, url, account_id, balance_synced=balance_synced):
                    mine = None
            item_id = mine or self.store.add(title, "", "website", account_id=account_id, assist_url=url, owned=True, website_status=state)
            self.store.update(item_id, website_status=state, website_status_time=now())
            # The answer's arrival time is stamped once (deadline base for auto-adopt / 2-hour takeover); a new answer after
            # a rejection (status back to waiting) gets a fresh stamp.
            current = self.store.get(item_id) or {}
            if state in FULFILLED and not current.get("fulfilled_at"):
                self.store.update(item_id, fulfilled_at=now())
            elif state in WAITING and current.get("fulfilled_at"):
                self.store.update(item_id, fulfilled_at=None)
            self.resolve_handover(item_id, state)
        if not balance_synced:
            # "我的求助" can omit the balance. Refresh it separately for the spending checks.
            try:
                revision = app_settings.points_revision(self.store, account_id)
                self.goto("/assist/create", interactive=False)
                points = self.read_points()
            except Exception:
                points = None
            balance_synced = points is not None and app_settings.refresh_points(self.store, account_id, points, revision)
        if coverage_issue:
            self.store.update_account(account_id=account_id, site_gate_sync_issue=coverage_issue)
        else:
            self.store.update_account(account_id=account_id, last_sync_success_time=started, site_gate_sync_issue=None)
        self.store.event(f"已同步 {len(rows)} 条求助，未打开登录窗口。" + (f"当前积分 {points}。" if balance_synced else ""))

    def complete_publication(self, item_id, url, account_id, *, check=None, balance_synced=False):
        """Attach the website request and settle its reward in the same durable queue update."""
        def complete(data, item):
            action = item.get("publish_action") or {}
            if (item.get("account_id", "default") != account_id or item.get("assist_url")
                    or action.get("status") not in ("attempted", "uncertain", "confirmed")):
                return None
            request_id = assist_id(url)
            if request_id is None or any(
                other.get("account_id", "default") == account_id and other.get("assist_url")
                and assist_id(other["assist_url"]) == request_id for other in data["items"]
            ):
                return None
            app_settings.settle_publish_spend(data, item, account_id, deduct_balance=not balance_synced)
            reward = action.get("point")
            fields = dict(source="website", owned=True, assist_url=url, status="published",
                          publish_action=dict(action, status="confirmed"), publish_blocked=False,
                          publish_retry=None, spending_wait=None, note="已发布，等待应助。")
            if type(reward) is int and reward > 0:
                fields["request_reward"] = reward
            report = check if check is not None else item.get("publish_check")
            if report:
                fields["publish_check"] = dict(report, kind="published", time=now())
            return fields

        return self.store.mutate_item(item_id, complete)

    def resolve_handover(self, item_id, state):
        """After the human handled a blocked adopt/reject on the site, the synced status tells what they did."""
        item = self.store.get(item_id)
        if not item or not item.get("handover") or item.get("status") != "attention" or state in FULFILLED:
            return
        if state in DONE:
            self.store.update(item_id, status="adopted", handover=dict(item["handover"], resolved=now(), outcome="adopted_on_site"))
            self.store.event("已同步：《%s》已在科研通处理（已完结）。" % (item.get("title") or "")[:40], item_id=item_id, kind="adopt")
        elif state in WAITING:
            archived = dict(pdf=item.get("pdf", ""), verification=item.get("verification"), download_file_url=item.get("download_file_url", ""),
                            rejected_at=now(), by="human_on_site")
            self.store.update(item_id, status="rejected", pdf="", verification=None, download_file_url="", rejected_at=archived["rejected_at"],
                              rejected_files=list(item.get("rejected_files", [])) + [archived],
                              handover=dict(item["handover"], resolved=now(), outcome="rejected_on_site"))
            self.store.event("已同步：《%s》已在科研通驳回，求助重新等待应助，本地文件已归档保留。" % (item.get("title") or "")[:40], item_id=item_id, kind="reject")

    def match_published(self, title, url, account_id=None):
        """Return the sole local publication attempt that can own an unbound listing row."""
        key = normalize(title)
        if not key:
            return None
        if account_id is None:
            account_id = self.accounts.active_id
        mine = [item for item in self.store.snapshot()["items"] if item.get("account_id", "default") == account_id]
        if any(item.get("assist_url") and assist_id(item["assist_url"]) == assist_id(url) for item in mine):
            return None
        candidates = [item["id"] for item in mine if item.get("source") == "import" and not item.get("assist_url")
                      and (item.get("publish_action") or {}).get("status") in ("attempted", "uncertain", "confirmed")
                      and normalize(item.get("title", "")) == key]
        return candidates[0] if len(candidates) == 1 else None

    def wait_published(self, timeout_s=25):
        """After a code-0 submit the site shows a success layer with 查看求助详情 instead of always navigating."""
        page = self.page
        for _ in range(timeout_s * 2):
            if site_url(str(page.url), "/assist/detail"):
                return True
            for layer, text in self.visible_layers():
                if "查看求助详情" in text:
                    button = layer.locator("a, button, span").filter(has_text=re.compile(r"^\s*查看求助详情\s*$"))
                    if button.count() >= 1:
                        try:
                            button.first.click()
                        except Exception:
                            pass
            page.wait_for_timeout(500)
        return site_url(str(page.url), "/assist/detail")

    def prepare(self, item_id):
        item = self.store.get(item_id)
        if not item or item["source"] == "demo":
            raise PreconditionError("请先导入真实 DOI 或标题。演示数据不能提交到科研通")
        self.assert_account(item)
        self.goto("/assist/create", interactive=True)
        if item["doi"]:
            self.page.locator('[id="Assist-doi"]').fill(item["doi"])
        if item["title"]:
            self.page.locator('[id="Assist-title"]').fill(item["title"])
        self.store.update(item_id, status="prepared", note="已填入现有信息。请在求助页面提取并核对文献信息后自行发布，软件未提交。")
        self.store.event("已填写求助表单，尚未发布。")

    def review(self, item_id):
        item = self.store.get(item_id)
        if not item or not site_url(item.get("assist_url", ""), "/assist/detail"):
            raise PreconditionError("该条尚无已同步的求助链接，请先同步本人记录")
        self.assert_account(item)
        self.goto(item["assist_url"], interactive=True)
        self.store.event("已打开求助详情。请结合核对结果自行采纳或驳回，软件未执行这两类操作。")

