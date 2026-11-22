"""浏览器会话发布模式（不申请任何开发者应用）。

适用人群：不想/不会去 Google Cloud、Meta、TikTok 开发者后台建 OAuth 应用的人。
代价：依赖网页 UI，平台改版后需要调选择器（所以选择器全部放在 config.yaml，
改配置即可，不用改代码）；速度比 API 慢；有被平台风控识别的可能。

使用：
    python login_platforms.py          # 弹浏览器，登录一次（youtube / tiktok）
    python run_daily.py                # config.yaml 里 publish.mode = browser
"""
from __future__ import annotations

import re
import time
import urllib.error
import urllib.request
from pathlib import Path

from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout

from .base import Publisher, build_text, is_promo_link, pick_promo
from ..model import PublishResult, VideoItem


def pick_visibility_index(candidates: list[str], labels: list[str]) -> int:
    """在可见性候选里挑出该点的那个，返回下标（-1 = 没找到）。

    单独抽成纯函数是为了能写回归测试 —— 这是本项目最贵的坑之一：

    Studio 的可见性三个标签是「私享 / 不公开列出 / 公开」，而
    **「不公开列出」含子串「公开」**，并且在 DOM 里排在「公开」前面。
    所以 `tp-yt-paper-radio-button:has-text('公开')` + `.first`
    命中的是「不公开列出」→ 视频被设成「不公开列出」，3 条素材全中招。

    正确做法是**前缀匹配**：三者互不为前缀，`startswith` 能干净区分。
    另外「公开」还要显式排除「不公开…」以防将来标签改名。
    """
    for lb in labels:
        for i, t in enumerate(candidates):
            t = (t or "").strip()
            if not t.startswith(lb):
                continue
            if lb in ("公开", "Public") and t.startswith("不公开"):
                continue
            return i
    return -1


def pin_badge_present(text: str) -> bool:
    """一条评论/线程的文本里有没有「已置顶」徽标。

    做成纯函数是为了能写回归测试 —— 置顶的判据只能是**线上徽标**，
    不能是「点到了菜单项」。实测 2026-10-12：评论的操作菜单展开正常
    （`置顶 / 修改 / 删除` 三个都在）、「置顶」也点得到，但点下去
    YouTube 立刻弹「因为频道历史记录不足，你的频道失去了使用高级功能
    的权限」—— 旧代码却照样报「评论已置顶 ✅」，又是一次假成功。
    """
    return bool(re.search(r"Pin|置顶", text or ""))


def find_comment_with_link(thread_texts, needle: str) -> int:
    """在**评论区**的线程文本里找含推广链接的那一条，返回下标（-1 = 没有）。

    ⚠️ 只能拿评论区线程文本进来，**绝不能拿整页 body**：
    视频简介里本来就带着另一条推广链接，拿 body 当判据的话
    「评论根本没发出去」也会被判为成功 → 台账误记 ok=True
    （实测 2026-10-12 差点栽这个，见 probe_yt_link_location.py）。

    ⚠️ 匹配必须**忽略空白**：平台渲染评论时长链接会被软换行拆断，
    直接 `needle in text` 会因为中间多一个 \\n 而误判「没发出去」。
    """
    want = re.sub(r"\s+", "", needle or "")
    if not want:
        return -1
    for i, t in enumerate(thread_texts or []):
        if want in re.sub(r"\s+", "", t or ""):
            return i
    return -1


class WebPublisher(Publisher):
    """公共部分：每个平台一个独立的持久化浏览器 profile。"""

    name = ""
    upload_url = ""
    home_url = ""

    def __init__(self, cfg, logger):
        super().__init__(cfg, logger)
        b = cfg.browser_sessions if hasattr(cfg, "browser_sessions") else None
        base_dir = (b.get("dir", "data/sessions") if b else "data/sessions")
        self.dir = Path(cfg._root) / base_dir / self.name
        self.dir.mkdir(parents=True, exist_ok=True)
        self.headless = bool(b.get("headless", False)) if b else False
        self.wait_minutes = int(b.get("wait_minutes", 10)) if b else 10
        self.ua = (b.get("user_agent", "") if b else "") or ""
        self._pw = None
        self.ctx = None
        self.page = None
        self.snap_dir = Path(cfg._root) / "logs" / "snapshots"
        self.snap_dir.mkdir(parents=True, exist_ok=True)

    # ---------------- lifecycle ----------------
    def start(self):
        self._pw = sync_playwright().start()
        args = ["--disable-blink-features=AutomationControlled"]
        kwargs = dict(
            user_data_dir=str(self.dir),
            headless=self.headless,
            viewport={"width": 1440, "height": 900},
            args=args,
        )
        # headless 模式下 Chromium 的 UA 里带 "HeadlessChrome"，
        # YouTube Studio 会据此判定「不受支持的浏览器」，直接给你一个提示页，
        # 视频列表和上传界面都加载不出来 —— 定时任务（headless）会因此全线失败。
        # 这里显式覆盖成真实 Chrome 的 UA。非 headless 时也一并覆盖，保持一致。
        ua = (self.ua or "").strip()
        if ua:
            kwargs["user_agent"] = ua
        self.ctx = self._pw.chromium.launch_persistent_context(**kwargs)
        self.page = self.ctx.pages[0] if self.ctx.pages else self.ctx.new_page()
        self.page.set_default_timeout(60000)
        return self

    def close(self):
        try:
            if self.ctx:
                self.ctx.close()
        finally:
            if self._pw:
                self._pw.stop()

    def is_configured(self):
        # 网页模式不需要任何 API 凭据，只看有没有登录会话
        return True, ""

    def _snapshot(self, tag: str):
        try:
            self.page.screenshot(path=str(self.snap_dir / f"{self.name}_{tag}.png"),
                                 full_page=False)
            (self.snap_dir / f"{self.name}_{tag}.html").write_text(
                self.page.content(), encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass

    def _comment_ledger(self):
        from ..comments import CommentLedger
        return CommentLedger(Path(self.cfg._root) / "data" / "comment_ledger.json")

    # ---------------- login ----------------
    def _logged_in(self) -> bool:
        raise NotImplementedError

    def ensure_login(self) -> bool:
        self.page.goto(self.home_url, wait_until="domcontentloaded")
        time.sleep(3)
        if self._logged_in():
            self.log.info("%s 会话有效 ✅", self.name)
            return True
        if self.headless:
            self.log.warning("%s 未登录 → 请跑 `python login_platforms.py`（会开可见浏览器）", self.name)
            return False
        self.log.warning("=" * 60)
        self.log.warning("%s 需要登录：请在弹出的浏览器里登录，最多等 %d 分钟",
                         self.name, self.wait_minutes)
        self.log.warning("=" * 60)
        # 只轮询 Cookie / 登录态，绝不重新导航 ——
        # 否则会把用户正在填的账号、验证码一起冲掉，永远登不进去。
        deadline = time.time() + self.wait_minutes * 60
        while time.time() < deadline:
            time.sleep(3)
            try:
                if self._logged_in():
                    self.log.info("%s 登录成功 ✅", self.name)
                    return True
            except Exception as e:  # noqa: BLE001
                self.log.error("%s 浏览器窗口已关闭，停止等待登录（%s）",
                               self.name, type(e).__name__)
                return False
        return False

    # ---------------- publish ----------------
    def _upload(self, video: VideoItem, title: str, desc: str) -> tuple[str, str]:
        raise NotImplementedError

    # ---------------- 评论区推广链接（2026-10-12） ----------------
    def _comment_cfg(self) -> dict:
        c = self.cfg.publish.get("comment", {}) or {}
        return c if hasattr(c, "get") else {}

    def comment_enabled(self) -> bool:
        return bool(self._comment_cfg().get("enabled", False))

    def comment_text(self, video: VideoItem) -> str:
        """评论内容：该平台**专属**的短剧推广链接。

        必须是 ab_short 推广链接 —— 只有这种链接的点击才算分成。
        拿不到链接就返回空串，调用方直接放弃发评论（宁可不发，也不发一条没用的评论）。
        """
        link, _text = pick_promo(video, self.name)
        if not link or not is_promo_link(link):
            return ""
        tmpl = str(self._comment_cfg().get("template", "{link}"))
        try:
            return tmpl.format(link=link).strip()
        except Exception:  # noqa: BLE001
            return link

    def comment_on(self, video: VideoItem, post_id: str, post_url: str) -> tuple[bool, str]:
        """发布成功后去视频页发评论（子类实现）。返回 (成功?, 说明)。"""
        return False, "该平台未实现评论"

    def publish(self, video: VideoItem) -> PublishResult:
        bad = self._guard(video)
        if bad:
            return bad
        title, desc = build_text(video, self.cfg, self.name)
        if self.cfg.run.get("dry_run"):
            return self.dry(video, title, desc)

        try:
            self.start()
            if not self.ensure_login():
                return PublishResult(self.name, False, error="未登录，请先跑 login_platforms.py")
            post_id, post_url = self._upload(video, title, desc)
            res = PublishResult(self.name, True, post_id=post_id, post_url=post_url)
            # ---- 发布成功后：评论区放推广链接（失败不影响发布结果）----
            if self.comment_enabled():
                try:
                    ok, note = self.comment_on(video, post_id, post_url)
                    res.comment = ("ok" if ok else f"failed: {note}")
                    self.log.info("  %s 评论%s：%s", self.name,
                                  "✅" if ok else "⚠️", note)
                except Exception as e:  # noqa: BLE001
                    self._snapshot("comment_error")
                    res.comment = f"failed: {type(e).__name__}: {str(e)[:160]}"
                    self.log.warning("  %s 评论失败（不影响发布）：%s", self.name,
                                     type(e).__name__)
            return res
        except Exception as e:  # noqa: BLE001
            self._snapshot("error")
            return PublishResult(self.name, False,
                                 error=f"{type(e).__name__}: {str(e)[:280]}（截图见 logs/snapshots）")
        finally:
            self.close()

    def _try_click(self, selectors) -> bool:
        """优先用 Playwright selector，失败退到 JS 注入（穿透 shadow DOM）。"""
        for sel in selectors:
            try:
                loc = self.page.locator(sel).first
                if loc.count() and loc.is_visible():
                    loc.click()
                    return True
            except Exception:  # noqa: BLE001
                continue
        # fallback：用 JS 按 innerText 模糊匹配（YouTube Studio 按钮在 shadow DOM 里）
        for label in selectors:
            # 把 selector 里可能的文本提取出来（如 "button:has-text('发布')" → "发布"）
            m = __import__("re").search(r"text=['\"]([^'\"]+)['\"]", label)
            if not m:
                continue
            txt = m.group(1)
            try:
                clicked = self.page.evaluate(
                    """(txt) => {
                        const walk = (root) => {
                            for (const el of root.querySelectorAll('*')) {
                                if ((el.innerText||'').trim() === txt) {
                                    el.click(); return true;
                                }
                                if (el.shadowRoot) {
                                    const r = walk(el.shadowRoot);
                                    if (r) return true;
                                }
                            }
                            return false;
                        };
                        return walk(document);
                    }""", txt)
                if clicked:
                    return True
            except Exception:  # noqa: BLE001
                continue
        return False

    def _try_fill(self, selectors, text) -> bool:
        """往文案框填字。

        2026-11-14 修复：旧实现 `loc.type(text, delay=15)` 逐字敲 600+ 字，
        每个字符一次 CDP 往返，慢环境下整段超过 Playwright 默认 30s 操作超时
        → 异常被吞、返回 False，**但文字其实已经落进框里**（失败快照可见完整
        文案 + 字数计数）。上层据此误判「没找到文案输入框」并拒绝发布。
        修法：每个操作显式放宽 timeout；是否真填成功以上层 `_caption_ok()`
        回读为准，不再只凭这个返回值判死。
        """
        for sel in selectors:
            try:
                loc = self.page.locator(sel).first
                if loc.count() and loc.is_visible():
                    loc.click(timeout=20000)
                    loc.fill("", timeout=20000)
                    loc.type(text, delay=15, timeout=180000)
                    return True
            except Exception as e:  # noqa: BLE001
                self.log.warning("  文案框候选 %s 填入异常：%s: %s",
                                 sel, type(e).__name__, str(e)[:120])
                continue
        return False

    # 文案框（Draft.js）的候选选择器，填和回读共用同一份，避免两边不一致
    CAPTION_SELECTORS = (
        "div[data-e2e='caption_container'] div[contenteditable='true']",
        ".public-DraftEditor-content",
        "div[contenteditable='true'][role='combobox']",
        ".notranslate[contenteditable='true']",
        "div[contenteditable='true']",
        "textarea[name='description']",
    )

    def _read_caption(self) -> str:
        """回读文案框里**实际**落进去的文字。

        ⚠️⚠️ 为什么必须回读（2026-09-24 血的教训）：
        `_try_fill` 用 `loc.type(text, delay=15)` 往 Draft.js 编辑器里**逐字敲**，
        而 Draft.js 在输入过程中会重渲染 —— **字符会被吞掉**。
        实测 task364033 发出去之后，线上文案是
        `千秋岁好 #shots 千秋岁 …`（`#shorts` 掉了一个 s，后面大段丢失），
        而且**一个推广链接都没有** → 视频白发，分成算不到。
        当时日志只留了一句「没找到文案输入框」，**根本看不出来文案坏了**。
        所以：填完必须回读、比对，不合格就**别点发布**。
        """
        for sel in self.CAPTION_SELECTORS:
            try:
                loc = self.page.locator(sel).first
                if loc.count():
                    txt = loc.inner_text() or ""
                    if txt.strip():
                        return txt.strip()
            except Exception:  # noqa: BLE001
                continue
        return ""

    def _caption_ok(self, intended: str, link: str) -> tuple[bool, str]:
        """回读校验：文案有没有真的落进去、推广链接在不在。

        判据（两条都要过）：
          1. 推广链接**必须**出现在回读文本里 —— 没链接这条视频就白发；
          2. 回读长度 ≥ 期望长度的 80% —— 抓「逐字敲被吞掉」这类大段丢失。
        """
        back = self._read_caption()
        if not back:
            return False, "文案框回读为空（没填进去）"
        if link and link not in back:
            return False, f"回读文案里没有推广链接（回读 {len(back)} 字）"
        n_int = len(re.sub(r"\s+", "", intended))
        n_back = len(re.sub(r"\s+", "", back))
        if n_int and n_back < n_int * 0.8:
            return False, (f"回读只有 {n_back} 字，期望约 {n_int} 字 —— "
                           f"疑似逐字输入被吞字，拒绝发布")
        return True, ""

    # ---- react-joyride 引导层（会盖住整页，必须点掉）----
    # 踩过的坑（2026-09-24，TikTok Studio）：上传完会弹「全新编辑功能已上线」引导框，
    # 它是 `react-joyride__tooltip` + `role="alertdialog" aria-modal="true"` 的遮罩。
    # 不点掉，后面的 fill / click 全部因为「元素被遮挡」卡满 30 秒 actionability 超时，
    # 最后报「找不到 Post 按钮」—— 而截图里表单明明已经加载好、发布按钮就在左下角。
    _TOUR_DISMISS_LABELS = (
        "知道了", "我知道了", "Got it", "OK", "知道了！",
        "跳过", "Skip", "Skip tour", "下一步", "Next", "开始", "Get started",
    )

    def _dismiss_tour_overlay(self, rounds: int = 8) -> int:
        """点掉 react-joyride 引导层；返回点掉的次数。

        引导常常是多步的，所以要循环点，直到 tooltip 消失。
        最后再兜底把 joyride 的 DOM 直接摘掉 —— 它纯粹是遮罩，
        摘掉不影响页面任何功能（点按钮点不动只是因为它在上面挡着）。
        """
        cleared = 0
        for _ in range(rounds):
            try:
                if not self.page.locator(
                        ".react-joyride__tooltip, .react-joyride__overlay").count():
                    break
            except Exception:  # noqa: BLE001
                break
            sel = [f"button:has-text('{t}')" for t in self._TOUR_DISMISS_LABELS]
            sel += [".react-joyride__tooltip button", "[data-action='skip']",
                    "[data-action='close']", ".tutorial-tooltip__footer button"]
            if not self._try_click(sel):
                break
            cleared += 1
            self.page.wait_for_timeout(700)

        # 兜底：摘掉遮罩节点（只摘 joyride 自己的，不碰业务 DOM）
        try:
            self.page.evaluate(
                """() => {
                    let n = 0;
                    document.querySelectorAll(
                        '.react-joyride__overlay, .react-joyride__tooltip, #react-joyride-portal'
                    ).forEach(e => { e.remove(); n++; });
                    return n;
                }"""
            )
        except Exception:  # noqa: BLE001
            pass
        if cleared:
            self.log.info("  点掉引导遮罩 %d 次", cleared)
        return cleared


# ---- YouTube Studio 上传对话框状态读取 ----
# 对话框是 Web Component，内容在自己的 shadow root 里，普通 querySelector 取不到，
# 所以这里递归遍历 childNodes + shadowRoot 把所有文本拼起来再解析。
#
# 为什么要挑对话框：页面上**可能同时挂着多个** ytcp-uploads-dialog ——
# 频道里如果还留着卡住的历史草稿，Studio 会把这些草稿的对话框一并渲染出来，
# 而 document.querySelector 返回的是第一个，很可能正是那条"正在上传 22%"的僵尸。
# 实测踩过：新上传明明已经传完，状态读出来却一直是「正在上传」，白等十几分钟。
# 所以这里按 hint（视频文件名/标题）挑，挑不到就退到最后一个。
YT_UPLOAD_STATE = """(hint) => {
    const hosts = [];
    const visit = (root) => {
        for (const d of root.querySelectorAll('ytcp-uploads-dialog')) hosts.push(d);
        for (const el of root.querySelectorAll('*')) if (el.shadowRoot) visit(el.shadowRoot);
    };
    visit(document);
    if (!hosts.length) return {open: false, dialogs: 0};
    const readText = (host) => {
        let t = '';
        const walk = (root) => {
            for (const n of root.childNodes) {
                if (n.nodeType === 3) t += n.textContent + ' ';
                else if (n.nodeType === 1) { walk(n); if (n.shadowRoot) walk(n.shadowRoot); }
            }
        };
        walk(host);
        return t.replace(/\\s+/g, ' ');
    };
    const texts = hosts.map(readText);
    let idx = hosts.length - 1;
    if (hint) {
        const i = texts.findIndex(t => t.indexOf(hint) >= 0);
        if (i >= 0) idx = i;
    }
    const txt = texts[idx];
    const host = hosts[idx];
    const out = {open: true, dialogs: hosts.length, picked: idx, text: txt.slice(0, 600)};

    // ⚠️ 进度**只能**看真正的进度组件（ytcp-video-upload-progress），不能用整段文本。
    // 缩略图编辑器里有个隐藏占位符，文案正好是「正在上传…」（vis=false，0x0）。
    // 用整段文本判 /正在上传/ 会永远为真 —— 实测「进度一直 -1%（处理中）、
    // 白等十几分钟」就是这么来的：视频 8 秒就传完了，代码却以为还在传。
    let prog = '';
    const findProg = (root) => {
        for (const el of root.querySelectorAll('ytcp-video-upload-progress')) {
            const r = el.getBoundingClientRect();
            if (r.width > 0 && r.height > 0) {
                prog = (el.textContent || '').replace(/\\s+/g, ' ');
                return;
            }
        }
        for (const el of root.querySelectorAll('*')) if (el.shadowRoot) findProg(el.shadowRoot);
    };
    findProg(host);
    out.progressText = prog.slice(0, 200);
    const mp = prog.match(/已完成\\s*(\\d+)\\s*%/);
    out.percent = mp ? parseInt(mp[1], 10) : -1;
    // ⚠️⚠️ 头号坑：只要进度组件还写着「正在上传」，就**一律**算还在传。
    // 实测翻车现场（截图 logs/snapshots/youtube_yt_published.png）：
    //   对话框标题栏残留着上一条视频留下的「已保存为私享视频」，
    //   而底部明明写着「正在上传，已完成 39% 剩余时间：2分钟」。
    //   旧代码 `out.done = !!out.savedAs || ...` → done 立刻为真 →
    //   uploading 被 !done 掐死 → _wait_upload_finished 以为传完了 →
    //   在 39% 时就去选可见性、点按钮 → 最后点成「保存」→ 只留一条私享草稿。
    //   3 条素材全中招，台账却记成 success（假成功）。
    // 所以 done 必须建立在「没有活跃上传」之上，savedAs 单独不足以判定完成。
    out.activeUpload = /正在上传/.test(prog) || /正在处理|处理中/.test(prog);
    out.savedAs = (txt.match(/已保存为[^\\s]*视频/) || [''])[0];
    out.done = !out.activeUpload && (
        out.percent >= 100 || !!out.savedAs ||
        /上传已完成|已完成上传|检查完成|处理完成|发布完成/.test(txt));
    out.processing = /正在处理|处理中/.test(prog);
    out.uploading = out.activeUpload && out.percent < 100;
    // 底部状态栏是否还在「处理中 / 检查中」。发布前先等它结束：
    // 视频没处理完就点发布会弹「我们仍在检查你的内容」拦截框，
    // 而那个框的默认按钮是「返回」——很容易点空、发布不了，只留草稿。
    out.settled = !/处理中|正在检查|即将开始检查|还剩\\s*\\d+\\s*分钟/.test(txt);
    out.kids = /为儿童打造/.test(txt);
    out.step = (txt.match(/详细信息|视频元素|初步检查|公开范围/) || [''])[0];
    // 对话框里「视频链接」那一栏，链接建好后会出现
    // https://youtu.be/<id> 或 https://youtube.com/shorts/<id>。
    // 拿到它就能直接确认发布成功，不必依赖（可能是缓存的）内容页列表。
    out.videoId = '';
    const findLink = (root) => {
        for (const a of root.querySelectorAll('a[href]')) {
            const h = a.getAttribute('href') || '';
            const m = h.match(/(?:youtu\\.be\\/|\\/shorts\\/|[?&]v=)([\\w-]{11})/);
            if (m) { out.videoId = m[1]; return; }
        }
        for (const el of root.querySelectorAll('*')) if (el.shadowRoot) findLink(el.shadowRoot);
    };
    findLink(host);
    if (!out.videoId) {
        const m2 = txt.match(/(?:youtu\\.be\\/|\\/shorts\\/|[?&]v=)([\\w-]{11})/);
        if (m2) out.videoId = m2[1];
    }
    // 发布成功后 Studio 会弹「视频发布时间 / 分享链接」那个框（带 视频链接 + 关闭）。
    // 它出现 = 真的发布成功了，是最可靠的信号。
    out.shareDialog = /视频发布时间|分享链接/.test(txt);
    // 标题当前值：真实元素是 `div#textbox[contenteditable]`，不是 `#text-input`
    out.title = '';
    const findTitle = (root) => {
        for (const el of root.querySelectorAll('#title-textarea #textbox, #title-textarea [contenteditable]')) {
            out.title = (el.textContent || '').trim();
            return;
        }
        for (const el of root.querySelectorAll('*')) if (el.shadowRoot) findTitle(el.shadowRoot);
    };
    findTitle(host);
    out.buttons = [];
    const findBtns = (root) => {
        for (const b of root.querySelectorAll('ytcp-button')) {
            const t = (b.textContent || '').trim();
            if (t && t.length < 20) {
                out.buttons.push({id: b.id || '', text: t,
                    disabled: b.hasAttribute('disabled') ||
                              b.getAttribute('aria-disabled') === 'true'});
            }
            if (b.shadowRoot) findBtns(b.shadowRoot);
        }
    };
    findBtns(host);
    return out;
}"""

# 在内容页里找标题匹配的视频，返回 {id, title}
YT_FIND_VIDEO = """(needle) => {
    const out = [];
    const walk = (root) => {
        for (const row of root.querySelectorAll('ytcp-video-row')) {
            const link = row.querySelector('a[href*="/video/"]');
            const m = link ? (link.getAttribute('href') || '').match(/\\/video\\/([\\w-]+)/) : null;
            let title = '';
            const t = row.querySelector('#video-title');
            if (t) title = (t.innerText || '').trim();
            if (title && m) out.push({id: m[1], title: title.split('\\n')[0]});
        }
        for (const el of root.querySelectorAll('*')) if (el.shadowRoot) walk(el.shadowRoot);
    };
    walk(document);
    const n = needle.toLowerCase();
    return out.filter(v => v.title.toLowerCase().includes(n));
}"""


class YouTubeWebPublisher(WebPublisher):
    name = "youtube"
    home_url = "https://studio.youtube.com"
    # 直接打开上传对话框的入口。
    # 别用「点 #create-icon → 点菜单里的『上传视频』」那套：菜单在 shadow DOM 里、
    # 命中不稳定，实测经常点空，对话框根本没开，后面的 set_input_files 就超时。
    # https://www.youtube.com/upload 会直接跳进 Studio 并弹出上传对话框（实测稳定）。
    upload_url = "https://www.youtube.com/upload"

    def __init__(self, cfg, logger):
        super().__init__(cfg, logger)
        # YouTube 以「频道历史记录不足」收回置顶权限时置位（会话级缓存，
        # 避免同一批次里每条都去撞同一堵墙）。评论本身照发。
        self._yt_pin_blocked = False

    def _logged_in(self) -> bool:
        if "accounts.google.com" in (self.page.url or ""):
            return False
        names = {c.get("name") for c in self.ctx.cookies()}
        return bool(names & {"LOGIN_INFO", "SAPISID", "APISID", "HSID"})

    def _open_upload_dialog(self) -> str:
        """打开**当前频道**的上传对话框，返回解析到的频道 ID。

        ⚠️ 不要用 `https://www.youtube.com/upload`！
        它进的是账号**默认频道**的上传对话框。这个 Google 账号下有多个频道
        （Studio 会调 get_creator_channels），默认频道未必是你要发的那个 ——
        实测后果：视频确实建好了（有 videoId），但在目标频道的内容页里怎么都
        找不到，看起来像「发布失败」，其实是**发到别的频道去了**。

        正确做法：先到当前频道的 Studio（`/channel/UC/...` 会重定向成真实频道 ID），
        再用 `?d=ud` 参数打开该频道自己的上传对话框。
        """
        p = self.page
        p.goto("https://studio.youtube.com/channel/UC/videos/upload",
               wait_until="domcontentloaded")
        p.wait_for_timeout(6000)
        m = re.search(r"/channel/(UC[\w-]+)/", p.url or "")
        cid = m.group(1) if m else ""
        if cid:
            p.goto(f"https://studio.youtube.com/channel/{cid}/videos/upload?d=ud",
                   wait_until="domcontentloaded")
            p.wait_for_timeout(7000)
        self.log.info("  上传目标频道：%s", cid or "（未能解析，用默认）")
        return cid

    # ---------------- 内部工具 ----------------
    def _state(self) -> dict:
        """读取上传对话框状态。self._hint 用于在多个对话框里挑出属于本次上传的那个。"""
        try:
            return self.page.evaluate(YT_UPLOAD_STATE, getattr(self, "_hint", "") or "")
        except Exception:  # noqa: BLE001
            return {"open": False}

    def _click_in_dialog(self, ids: list[str], texts: list[str]) -> bool:
        """点对话框里的按钮。

        ⚠️ 不要给选择器加 `ytcp-uploads-dialog ` 前缀：那个宿主元素的
        getBoundingClientRect().height 是 0，Playwright 会判定它「不可见」，
        连带里面的子元素也可能被判成不可见，点了没反应。
        直接按 id 找（这些 id 全页唯一），Playwright 的 CSS 本来就能穿透 shadow DOM。
        """
        for i in ids:
            for sel in (i, f"ytcp-uploads-dialog {i}"):
                try:
                    loc = self.page.locator(sel).first
                    if loc.count() and loc.is_visible() and loc.is_enabled():
                        loc.click()
                        return True
                except Exception:  # noqa: BLE001
                    continue
        for t in texts:
            try:
                loc = self.page.locator(f"ytcp-button:has-text('{t}')").first
                if loc.count() and loc.is_visible() and loc.is_enabled():
                    loc.click()
                    return True
            except Exception:  # noqa: BLE001
                continue
        return False

    def _wait_upload_finished(self, timeout_sec: int = 2400) -> bool:
        """等视频真正传完。

        **这一步是之前失败的根因**：旧代码塞完文件就去点「发布」，
        可那时进度才 22%，点发布毫无效果，而代码却因为「点到了某个按钮」判定成功，
        浏览器一关，上传中断，频道里只留下一条卡住的草稿。

        判定「传完」= 连续两次（间隔 3s）都看不到「正在上传」。
        为什么要连续两次：刚 set_files 的头几秒进度文案还没渲染出来，
        只看一次会立刻误判成「传完了」。
        """
        deadline = time.time() + timeout_sec
        start = time.time()
        last = None
        calm = 0
        seen_busy = False
        while time.time() < deadline:
            st = self._state()
            if not st.get("open"):
                return True
            txt = st.get("text", "")
            # 对话框自己给出「完成」字样的，直接采信
            if re.search(r"上传已完成|已完成上传|检查完成|处理完成|发布完成", txt):
                self.log.info("  上传已完成 ✅（对话框明确提示）")
                return True
            cur = (st.get("percent"), st.get("uploading"))
            if cur != last:
                self.log.info("  上传进度：%s%%%s", st.get("percent"),
                              "（处理中）" if st.get("processing") else "")
                last = cur
            if st.get("uploading"):
                seen_busy = True
                calm = 0
            else:
                calm += 1
                # 必须「见过忙」或者已经等了 25 秒，才认「静默 = 传完」。
                # 否则对话框刚挂上、进度文案还没渲染的那几秒会被误判成已完成 ——
                # 这正是旧版「22% 就点发布」的翻版，不能再犯。
                if calm >= 2 and (seen_busy or time.time() - start > 25):
                    return True
            self.page.wait_for_timeout(3000)
        return False

    def _fill_first(self, selectors, text: str, timeout: int = 10000) -> bool:
        """按候选选择器依次尝试填入，交给 Playwright 自己等元素可交互。

        不要自己先 is_visible() 判断再填：上传对话框宿主元素高度为 0，
        这种前置判断会误判成「不可见」而跳过本来能用的元素。
        """
        for sel in selectors:
            try:
                loc = self.page.locator(sel).first
                loc.wait_for(state="visible", timeout=timeout)
                loc.click()
                loc.fill(text)
                return True
            except Exception:  # noqa: BLE001
                continue
        return False

    def _answer_kids_question(self):
        """「是否为儿童打造」是必答题，不答发布会失败。默认选「不是」。"""
        for sel in ["tp-yt-paper-radio-button[name='VIDEO_MADE_FOR_KIDS_NOT_MFK']",
                    "ytcp-radio-button[name='VIDEO_MADE_FOR_KIDS_NOT_MFK']",
                    "tp-yt-paper-radio-button:has-text('不是，不是为儿童打造')",
                    "tp-yt-paper-radio-button:has-text('Not made for kids')"]:
            try:
                loc = self.page.locator(sel).first
                if loc.count() and loc.is_visible():
                    loc.click()
                    self.log.info("  已回答「是否为儿童打造」→ 不是")
                    self.page.wait_for_timeout(1200)
                    return True
            except Exception:  # noqa: BLE001
                continue
        return False

    # 上传对话框里的「每日上传数上限」提示文案。
    # 2026-10-25 实证：频道当天已发 9 条后被这条挡住，表现是
    # **标题/描述输入框根本不渲染**、儿童必答题不出现、发布按钮不可用，
    # 而可见性选择器只能抓到「是否为儿童打造」的单选组 ——
    # 于是被误报成「可见性没能切到公开」，看着像 UI 坏了，实际是配额用尽。
    # 认出来要**立刻放弃整个平台**（后面每条都会同样失败，白等一小时）。
    _QUOTA_MARKERS = ("已达到每日上传数上限", "每日上传数上限",
                      "daily upload limit", "upload limit reached",
                      "You have reached the maximum number of uploads")

    def _quota_exhausted(self) -> bool:
        """对话框里有没有「每日上传数上限」提示。"""
        for sel in ["ytcp-uploads-dialog .error-short",
                    "ytcp-uploads-dialog .error-details",
                    "ytcp-uploads-dialog yt-formatted-string.error-details",
                    "ytcp-uploads-dialog #error-message"]:
            try:
                loc = self.page.locator(sel)
                n = min(loc.count(), 5)
                for i in range(n):
                    txt = (loc.nth(i).inner_text(timeout=1500) or "").strip()
                    if txt and any(m.lower() in txt.lower() for m in self._QUOTA_MARKERS):
                        return True
            except Exception:  # noqa: BLE001
                continue
        # 兜底：整块对话框文本里找一次（选择器变了也能兜住）
        try:
            txt = self.page.locator("ytcp-uploads-dialog").first.inner_text(timeout=2500) or ""
            if any(m.lower() in txt.lower() for m in self._QUOTA_MARKERS):
                return True
        except Exception:  # noqa: BLE001
            pass
        return False

    def _verify_published(self, title: str, timeout_sec: int = 150) -> str:
        """到内容页确认视频真的出现了，返回 video_id（空 = 没找到）。

        ⚠️ 必须「硬刷新 + 轮询」，不能只 goto 一次：
        发完之后 Studio 会自己跳到内容页，但那份列表是**缓存**的，刚发的视频不在里面；
        在 SPA 里再 goto 同一个路由也不会重新拉数据 —— 于是「搜不到」被误判成
        「发布失败」。实测：私享视频发完会弹「只有你可以看到此视频。」（确实建好了），
        但列表要过一会儿才出现。

        注意：这个校验现在是**兜底**。主判据是上传对话框里「视频链接」给出的
        youtu.be id（见 _upload），那个更直接、不受列表缓存影响。
        """
        needles = []
        for n in (title[:40], title.split("#")[0], title[:12]):
            n = (n or "").strip()
            if n and n not in needles:
                needles.append(n)
        deadline = time.time() + timeout_sec
        attempt = 0
        while time.time() < deadline:
            attempt += 1
            try:
                self.page.goto("https://studio.youtube.com/channel/UC/videos/upload",
                               wait_until="domcontentloaded")
                self.page.wait_for_timeout(6000)
                # 硬刷新一次：SPA 内部路由切换不会重新拉数据
                self.page.reload(wait_until="domcontentloaded")
                self.page.wait_for_timeout(9000)
                for n in needles:
                    hits = self.page.evaluate(YT_FIND_VIDEO, n)
                    if hits:
                        self.log.info("  ✅ 内容页已确认：%s (%s)",
                                      hits[0]["title"][:60], hits[0]["id"])
                        return hits[0]["id"]
            except Exception as e:  # noqa: BLE001
                self.log.debug("校验重试：%s", e)
            self.log.info("  内容页还没出现（第 %d 次尝试），6s 后再试…", attempt)
            time.sleep(6)
        self._snapshot("verify_not_found")
        self.log.warning("  ⚠️ 内容页没找到刚发的视频（标题：%s）", title[:60])
        return ""

    # ---------------- 主流程 ----------------
    def _upload(self, video: VideoItem, title: str, desc: str) -> tuple[str, str]:
        p = self.page
        # 用文件名当「挑对话框」的暗号：频道里若有历史草稿，页面上会同时挂着好几个
        # ytcp-uploads-dialog，旧代码固定读第一个，读到的常是别的草稿（卡在「处理中」），
        # 于是 _wait_upload_finished 永远等不到结束。YT_UPLOAD_STATE 会优先选文案里
        # 含这个暗号的那个对话框。
        self._hint = video.path.name
        # 必须打开「当前频道」的上传对话框，不能用 youtube.com/upload（那是默认频道）
        self._channel_id = self._open_upload_dialog()

        # 对话框没自动弹出来的话，点「选择文件」兜一下
        if not self._state().get("open"):
            self._try_click(["#select-files-button", "button:has-text('选择文件')",
                             "ytcp-button:has-text('选择文件')"])
            p.wait_for_timeout(2500)

        # ---- 提交文件 ----
        # Studio 的 <input type=file> 是**隐藏**的（aria-hidden、tabindex=-1），
        # 真正的入口是「选择文件」按钮 —— 直接 set_input_files 会一直等元素「可见」
        # 然后超时（实测：121 次 resolve 到 hidden 后放弃）。正路是走 file chooser 事件。
        p.wait_for_selector("input[type=file]", state="attached", timeout=60000)
        submitted = False
        try:
            with p.expect_file_chooser(timeout=25000) as fc:
                if not self._try_click(["#select-files-button",
                                        "ytcp-button#select-files-button",
                                        "button:has-text('选择文件')",
                                        "button:has-text('Select files')"]):
                    raise RuntimeError("找不到「选择文件」按钮")
            fc.value.set_files(str(video.path))
            submitted = True
        except Exception as e:  # noqa: BLE001
            self.log.warning("  file chooser 方式失败（%s），改用隐藏 input 兜底", e)
        if not submitted:
            # 兜底：把隐藏 input 临时显示出来再塞文件
            p.evaluate("""() => {
                const i = document.querySelector('input[type=file]');
                if (i) i.style.cssText =
                    'display:block;position:fixed;left:0;top:0;width:10px;height:10px;opacity:0.01';
            }""")
            p.locator("input[type=file]").first.set_input_files(str(video.path))

        self.log.info("  文件已提交（%.1f MB），等待上传完成……", video.path.stat().st_size / 1e6)
        # state="attached"：对话框宿主元素高度为 0，用默认的 visible 会一直等不到
        p.wait_for_selector("ytcp-uploads-dialog", state="attached", timeout=60000)
        p.wait_for_timeout(4000)

        # ---- 填标题 / 描述（趁上传的时间填）----
        # ⚠️ 选择器是实测出来的，别改回 `#text-input`：
        # 标题/描述的真实可编辑元素是 `ytcp-social-suggestion-input` 里的
        # `div#textbox[contenteditable=true]`，**没有** `#text-input` 这个 id
        # （页面上唯一叫 text-input 的是筛选栏里的搜索框，很容易误伤）。
        filled_t = self._fill_first(
            ["#title-textarea #textbox", "#title-textarea [contenteditable]",
             "ytcp-social-suggestions-textbox#title-textarea #textbox"], title[:100])
        self.log.info("  标题%s：%s", "已填" if filled_t else "填写失败", title[:70])

        filled_d = self._fill_first(
            ["#description-textarea #textbox", "#description-textarea [contenteditable]",
             "ytcp-social-suggestions-textbox#description-textarea #textbox"], desc[:4900])
        self.log.info("  描述%s（%d 字，含推广链接：%s）",
                      "已填" if filled_d else "填写失败", len(desc),
                      "是" if "ab_short" in desc else "否")

        # ---- 等上传真正完成（关键）----
        if not self._wait_upload_finished():
            # 留快照：2026-10-01 TikTok 那次白等 40 分钟却看不出原因，
            # 最后只能翻别人留下的 html 猜。这里别再留第二份「没有快照的超时」。
            self._snapshot("yt_upload_timeout")
            raise RuntimeError("等待上传完成超时，放弃发布（避免留下卡住的草稿）")
        self.log.info("  上传已完成 ✅")

        # ---- 等 YouTube 的处理/检查跑完再发布（关键）----
        self._wait_checks_settled()

        # 2026-11-05 实证：当日上传配额用尽时，标题/描述输入框不渲染、儿童必答题
        # 不出现、发布按钮不可用，可见性选择器只能抓到「是否为儿童打造」单选组，
        # 于是被误报成「可见性没切到公开」，还白等 9 分钟。_quota_exhausted()
        # 早就写好了却从未接线 —— 这里补上：认出来立刻放弃，别再逐条重试整个平台。
        if self._quota_exhausted():
            self._snapshot("yt_quota_exhausted")
            raise RuntimeError(
                "YouTube 当日上传配额已用尽（已达到每日上传数上限）—— "
                "等平台重置后再补，不要重发")

        # ---- 逐步点「继续」，一直走到最后一步（公开范围）----
        # _has_publish_button() 现在要求按钮**可点**（enabled），
        # 所以这里能正确区分「还在详细信息步」和「已经到最后一步」。
        reached = False
        for _ in range(8):
            st = self._state()
            if not st.get("open"):
                reached = True
                break
            self._answer_kids_question()
            if self._has_publish_button():
                reached = True
                break
            if not self._click_in_dialog(["#next-button"],
                                         ["继续", "下一步", "Next", "Continue"]):
                break
            p.wait_for_timeout(2500)
        self.log.info("  已到最后一步（发布按钮可用）：%s", reached)

        # ---- 可见性：公开 ----
        vis = str(self.opts.get("privacy", "public")).lower()
        labels = {"public": ["公开", "Public"],
                  "unlisted": ["不公开列出", "Unlisted"],
                  "private": ["私享", "Private"]}.get(vis, ["公开", "Public"])
        vis_ok = self._set_visibility(labels)
        if not vis_ok and vis == "public":
            # 宁可中止也不要静默存成草稿（那正是「假成功」的来源）
            self._snapshot("yt_visibility_failed")
            if self._quota_exhausted():
                raise RuntimeError(
                    "YouTube 当日上传配额已用尽（已达到每日上传数上限）—— "
                    "等平台重置后再补，不要重发")
            raise RuntimeError(
                "可见性没能切到「公开」（可能选成了不公开列出/私享）—— 中止，避免又存成草稿")

        self._dismiss_checks_modal()
        self._clear_checks_modal(rounds=6, gap=2000)   # 选完「公开」这个框可能才弹出来
        self._answer_kids_question()
        p.wait_for_timeout(1200)

        # ---- 先抓「视频链接」：对话框关掉之后就看不到了 ----
        # 上传完成后 YouTube 会创建视频条目并在这里给出 https://youtu.be/<id>，
        # 拿到它 = 铁证（比事后翻内容页列表可靠，列表是缓存的）。
        dialog_vid = ""
        for _ in range(8):                  # 最多等约 24s
            st = self._state()
            if st.get("videoId"):
                dialog_vid = st["videoId"]
                break
            if not st.get("open"):
                break
            p.wait_for_timeout(3000)
        if dialog_vid:
            self.log.info("  ✅ 对话框已给出视频链接：https://youtu.be/%s", dialog_vid)
        else:
            self.log.info("  对话框暂未给出视频链接（继续走，事后回内容页确认）")

        # ---- 发布 ----
        self._dismiss_checks_modal()          # 「仍在检查」弹窗会挡住发布按钮
        if not self._has_publish_button():
            self._snapshot("yt_no_publish_button")
            raise RuntimeError("没能走到最后一步（发布/保存按钮始终不可用），已中止")
        # ⚠️ 候选文案里**不要**放「保存 / Save」：可见性选错时会退化成「保存」，
        # 于是静默存成草稿还被记成 success —— 这正是假成功的来源。
        # 走到这里可见性已确认是「公开」，按钮必然是「发布」。
        clicked = self._click_in_dialog(["#publish-button", "#done-button"],
                                        ["发布", "Publish"])
        if not clicked:
            self._snapshot("yt_no_publish_button")
            raise RuntimeError("找不到「发布」按钮，已中止（截图见 logs/snapshots）")
        self.log.info("  已点击发布，等待发布结果……")
        # ⚠️ 这个「我们仍在检查你的内容」拦截框是在**点完发布之后**才弹出来的
        # （截图 logs/snapshots/youtube_yt_published.png），默认聚焦还是「返回」。
        # 而且要**循环重试**：它渲染出来有一两秒延迟，只查一次必然扑空
        # —— 第一版就是这么错的（查一次没看到就 break，等于没处理）。
        self._clear_checks_modal(rounds=16, gap=2500)

        # 兜底：如果刚才那一下其实只是点掉了弹窗（发布没真正发生），再点一次。
        # 判据：对话框还开着、还没出现分享框、发布按钮仍可点。
        st_now = self._state()
        if st_now.get("open") and not st_now.get("shareDialog") and self._has_publish_button():
            if self._click_in_dialog(["#publish-button", "#done-button"],
                                     ["发布", "Publish"]):
                self.log.info("  再点一次发布按钮（兜底，防弹窗吃掉第一次点击）")
                self._clear_checks_modal(rounds=12, gap=2500)

        # ---- 成功信号 1（最可靠）：Studio 弹出「视频发布时间 / 分享链接」框 ----
        # 发布成功后会弹这个框，里面直接给出 视频链接（youtube.com/shorts/<id>）。
        # 拿到 id 就是铁证 —— 不要等「上传对话框关闭」：这个分享框会盖在上面，
        # 而 ytcp-uploads-dialog 仍留在 DOM 里，于是旧代码以为「一直不关」，
        # 把已经成功发布的结果误判成失败（实测踩过）。
        closed = False
        share_seen = False
        for _ in range(40):                 # 最多等约 2 分钟
            p.wait_for_timeout(3000)
            st = self._state()
            if st.get("videoId") and not dialog_vid:
                dialog_vid = st["videoId"]
            if st.get("shareDialog"):
                share_seen = True
            if dialog_vid:
                break
            if not st.get("open"):
                closed = True
                break

        if dialog_vid:
            p.wait_for_timeout(1500)
            self._snapshot("yt_published")
            # ⚠️ 拿到 videoId ≠ 发布成功。可见性选错时会存成草稿，
            # 对话框照样给链接 —— 之前就是这样把草稿记成 success 的。
            # 所以再加一道「外部能不能看到」的终局校验。
            if self._verify_public(dialog_vid):
                self.log.info("  ✅ 发布成功且已公开：https://youtu.be/%s", dialog_vid)
                return dialog_vid, f"https://youtu.be/{dialog_vid}"
            raise RuntimeError(
                f"拿到 videoId={dialog_vid} 但外部仍不可见（多半还是草稿/私享）"
                " —— 不记为成功，避免又一次假成功")

        if share_seen or closed:
            # 分享框出现 / 对话框关掉了，但没读到链接 —— 回内容页兜底确认
            self.log.info("  发布动作已完成（分享框=%s 对话框关闭=%s），回内容页确认 id…",
                          share_seen, closed)
            p.wait_for_timeout(4000)
            self._snapshot("yt_published")
            vid = self._verify_published(title)
            if vid and self._verify_public(vid):
                return vid, f"https://youtu.be/{vid}"
            raise RuntimeError("发布动作完成了，但没能确认视频真的公开可见 —— 不记为成功")

        self._snapshot("yt_publish_stuck")
        raise RuntimeError("点了发布但没有任何成功迹象（分享框没出现、对话框没关）—— 视为失败")

    def _wait_checks_settled(self, timeout_sec: int = 420) -> bool:
        """等「处理中 / 检查中 / 还剩 N 分钟」这些字样消失，再继续发布。

        为什么：视频刚上传完时 YouTube 还在后台处理+跑检查，此时点发布会弹
        「我们仍在检查你的内容」拦截框（截图 logs/snapshots/youtube_yt_published.png），
        而它默认聚焦「返回」—— 与其每次跟这个弹窗搏斗，不如先等处理结束。
        有上限：等不到也照样往下走，弹窗由 _dismiss_checks_modal() 兜底。
        """
        deadline = time.time() + timeout_sec
        start = time.time()
        while time.time() < deadline:
            st = self._state()
            if not st.get("open"):
                return True
            if st.get("settled", True):
                # 只在**真的等过**的时候才报「已完成」，否则这句日志会误导
                # （实测这个状态位通常一进来就是 true，真正的兜底是 _clear_checks_modal）
                if time.time() - start >= 5:
                    self.log.info("  处理/检查已完成（等待 %.0fs）", time.time() - start)
                return True
            self.page.wait_for_timeout(5000)
        self.log.warning("  等处理完成超时（%ds），继续走（弹窗会兜底处理）", timeout_sec)
        return False

    def _verify_public(self, video_id: str, timeout_sec: int = 300) -> bool:
        """终局校验：外部到底能不能看到这条视频（oEmbed）。

        oEmbed 返回码语义（实测确认）：
          200 = 公开可见   ← 只有这个才算发布成功
          403 = 视频存在但外部看不到（私享 / 不公开列出 / 还没真发布）
          400 = 这个 id 不存在
        这是唯一**不依赖 Studio 界面、也不会被列表缓存骗到**的判据。
        教训：台账里记 success、页面上也给了 youtu.be 链接，
        但 oEmbed 一查是 403 —— 视频其实还躺在草稿里。

        ⏱ 超时给到 300s：实测发布后 oEmbed 要 ~3 分钟才翻成 200，
        给太短会把**已经成功**的发布误判成失败 → 下一轮重发 → 账号上出现重复视频。
        宁可多等，也不要误判。
        """
        url = ("https://www.youtube.com/oembed?url="
               f"https://www.youtube.com/watch?v={video_id}&format=json")
        deadline = time.time() + timeout_sec
        last = ""
        while True:
            try:
                req = urllib.request.Request(url, headers={"User-Agent": self.ua})
                with urllib.request.urlopen(req, timeout=20) as r:
                    if r.status == 200:
                        return True
                    last = f"HTTP {r.status}"
            except urllib.error.HTTPError as e:
                last = f"HTTP {e.code}"
                if e.code == 400:
                    break                     # id 根本不存在，等下去没意义
            except Exception as e:  # noqa: BLE001
                last = type(e).__name__
            if time.time() >= deadline:
                break
            self.page.wait_for_timeout(6000)
        self.log.warning("  oEmbed 校验未通过：%s（id=%s）", last or "超时", video_id)
        return False

    def _set_visibility(self, labels: list[str]) -> bool:
        """把上传对话框最后一步的可见性切到 labels[0]（如「公开」），并回读确认。

        ⚠️⚠️ 不要用 `:has-text('公开')`！「**不**公开列出」这个标签**含子串「公开」**，
        而且在 DOM 里排在「公开」前面，`.first` 命中的是它 ——
        实测后果：3 条视频全被设成「不公开列出/私享」，页面上还残留
        「已保存为私享视频」，最后点成「保存」→ 只留草稿（见
        logs/snapshots/youtube_yt_published.png，那是翻车现场截图）。

        改法：**前缀匹配**。「公开 / 不公开列出 / 私享」三者互不为前缀，
        startsWith 能干净区分；再单独排除「公开」误命中「不公开…」的情况。
        点完必须回读 aria-checked —— 旧代码只看 is_visible()，
        点空了也照样打「已设为公开」，属于典型的静默失败。
        """
        radios = self.page.locator("tp-yt-paper-radio-button")
        try:
            n = radios.count()
        except Exception:  # noqa: BLE001
            n = 0
        found: list[tuple[int, str]] = []
        for i in range(n):
            try:
                el = radios.nth(i)
                if not el.is_visible():
                    continue
                t = (el.inner_text() or "").strip()
            except Exception:  # noqa: BLE001
                continue
            found.append((i, t))
        self.log.info("  可见性候选：%s", [(i, t[:16]) for i, t in found])

        idx = pick_visibility_index([t for _, t in found], labels)
        if idx < 0:
            self.log.warning("  候选里没有匹配 %s 的项 —— 可见性没能切换", labels)
            return False
        i, t = found[idx]

        for attempt in range(3):
            try:
                radios.nth(i).click(timeout=5000)
            except Exception as e:  # noqa: BLE001
                self.log.info("    点击 %r 失败（第%d次）：%s", t[:16], attempt + 1,
                              type(e).__name__)
                self.page.wait_for_timeout(1200)
                continue
            self.page.wait_for_timeout(1500)
            try:
                checked = radios.nth(i).get_attribute("aria-checked")
            except Exception:  # noqa: BLE001
                checked = None
            self.log.info("  可见性 → %s（aria-checked=%s）", t[:16], checked)
            if checked == "true":
                return True
            self.page.wait_for_timeout(1000)
        return False

    def _dismiss_checks_modal(self) -> bool:
        """点掉「我们仍在检查你的内容」拦截弹窗（选「仍然发布」）。

        YouTube 在视频检查还没跑完时点发布会弹这个框（截图
        logs/snapshots/youtube_yt_published.png）：
        左「仍然发布」、右「返回」，**默认聚焦的是「返回」**（按回车就放弃发布）。
        不点掉它，真正的发布不会发生 → 只存成草稿、外部永远看不到。
        ⚠️ 只匹配「仍然发布」，**不要**用「发布」——那会命中主按钮，提前点掉。
        """
        for txt in ("仍然发布", "仍要发布", "Publish anyway"):
            try:
                loc = self.page.get_by_role("button", name=txt)
                if loc.count():
                    el = loc.first
                    if el.is_visible():
                        el.click(timeout=4000)
                        self.log.info("  已点掉「仍在检查」弹窗：%s", txt)
                        self.page.wait_for_timeout(1500)
                        return True
            except Exception:  # noqa: BLE001
                continue
        # JS 兜底：按钮在多层 shadow DOM 里时 get_by_role 可能抓不到。
        # 找到文案后**往上找可点的祖先**（ytcp-button/button），跨 shadow 边界。
        try:
            hit = self.page.evaluate("""() => {
                const targets = ['仍然发布', '仍要发布', 'Publish anyway'];
                const clickIt = (el) => {
                    let n = el;
                    for (let i = 0; i < 6 && n; i++) {
                        const tag = (n.tagName || '').toLowerCase();
                        if (tag === 'ytcp-button' || tag === 'button' ||
                            tag === 'tp-yt-paper-button') { n.click(); return true; }
                        n = (n.parentNode && n.parentNode.host) ? n.parentNode.host
                                                               : n.parentElement;
                    }
                    el.click();
                    return true;
                };
                const walk = (root) => {
                    for (const el of root.querySelectorAll('*')) {
                        const t = (el.textContent || '').trim();
                        if (targets.includes(t)) {
                            const r = el.getBoundingClientRect();
                            if (r.width > 0 && r.height > 0) return clickIt(el);
                        }
                        if (el.shadowRoot && walk(el.shadowRoot)) return true;
                    }
                    return false;
                };
                return walk(document);
            }""")
            if hit:
                self.log.info("  已点掉「仍在检查」弹窗（JS 兜底）")
                self.page.wait_for_timeout(1500)
                return True
        except Exception:  # noqa: BLE001
            pass
        return False

    def _clear_checks_modal(self, rounds: int = 12, gap: int = 2500) -> int:
        """反复清「仍在检查」拦截框，直到连续几轮都看不到为止。

        为什么必须循环：这个框是**异步**弹出来的，点完发布后要一两秒才渲染。
        只查一次必然扑空 —— 第一版就是 `if not dismiss(): break`，
        等于压根没处理，发布自然永远不生效。返回实际点掉了几次。
        """
        cleared = 0
        absent = 0
        for _ in range(rounds):
            self.page.wait_for_timeout(gap)
            if self._dismiss_checks_modal():
                cleared += 1
                absent = 0
            else:
                absent += 1
                if absent >= 3:          # 连续 3 轮没看到，认为已经清干净
                    break
        if cleared:
            self.log.info("  共点掉「仍在检查」弹窗 %d 次", cleared)
        return cleared

    def _has_publish_button(self) -> bool:
        """最后一步才真正可点的「发布 / 保存」按钮。

        ⚠️ 必须判 is_enabled()。#done-button 从第一步（详细信息）起就存在于 DOM 里，
        is_visible() 也为真，只是 disabled。旧写法只看可见性，于是在第一步就认定
        「已经到最后一步」，跳出循环直接去点发布 —— 当然点不动，最后报
        「找不到发布按钮」。实测就是这个坑。
        """
        for sel in ("#publish-button", "#done-button"):
            try:
                loc = self.page.locator(sel).first
                if loc.count() and loc.is_visible() and loc.is_enabled():
                    return True
            except Exception:  # noqa: BLE001
                continue
        return False

    # ---------------- 评论区推广链接（2026-10-12） ----------------
    # 平台官方建议：「短剧推广链接可放于推广平台视频评论区置顶」。
    # 之前只写简介 —— 简介里的链接观众基本点不到（要展开、且不一定可点），
    # 于是「有观看量、没点击、没分成」。
    COMMENT_BOX = (
        "ytd-comment-simplebox-renderer #placeholder-area",
        "#simple-box",
        "ytd-comment-simplebox-renderer",
        "#placeholder-area",
    )
    COMMENT_EDITOR = (
        "ytd-commentbox #contenteditable-root",
        "#contenteditable-root",
        "div[contenteditable='true']",
    )
    COMMENT_SUBMIT = (
        "ytd-commentbox #submit-button",
        "#submit-button",
        "ytd-button-renderer#submit-button button",
    )

    # 把评论区滚进视口 —— YouTube 评论区是**懒加载**的：只有 #comments
    # 真的进入视口，`ytd-comment-simplebox-renderer` 才会渲染。
    # 实测（2026-10-12 探针）：纯 `mouse.wheel` / `scrollBy` 会滚过头或
    # 停在评论区之外（simplebox=0），必须 `scrollIntoView('#comments')` 才出来。
    YT_SCROLL_TO_COMMENTS = r"""
    () => {
      const c = document.querySelector('#comments')
            || document.querySelector('ytd-comments');
      if (c) { c.scrollIntoView({block: 'start'}); return true; }
      window.scrollBy(0, 1200); return false;
    }
    """

    def _yt_open_comments(self) -> bool:
        """滚到评论区并展开评论框。判据只看「评论输入框在不在」。"""
        p = self.page
        try:
            p.mouse.move(600, 400)      # 先把鼠标放到页面中间，wheel 才生效
        except Exception:  # noqa: BLE001
            pass
        # 第一步：慢慢往下滚，等 #comments 被懒加载出来
        for _ in range(10):
            try:
                if p.locator("#comments").count() or p.locator("ytd-comments").count():
                    break
            except Exception:  # noqa: BLE001
                pass
            try:
                p.mouse.wheel(0, 900)
            except Exception:  # noqa: BLE001
                pass
            p.wait_for_timeout(700)
        # 第二步：直接把评论区滚进视口（simplebox 只有在视口内才渲染）
        # 复用同一个会话连发多条时，光 scrollIntoView 有时不够 ——
        # 加键盘 End / PageDown 兜底，并多等几次。
        for i in range(5):
            try:
                p.evaluate(self.YT_SCROLL_TO_COMMENTS)
            except Exception:  # noqa: BLE001
                pass
            try:
                p.keyboard.press("End" if i % 2 else "PageDown")
            except Exception:  # noqa: BLE001
                pass
            p.wait_for_timeout(1200)
            try:
                if (p.locator(self.COMMENT_BOX[0]).count()
                        or p.locator("#simple-box").count()
                        or p.locator("ytd-commentbox").count()):
                    break
            except Exception:  # noqa: BLE001
                pass
        return self._try_click(list(self.COMMENT_BOX))

    def _yt_comment_present(self, needle: str, tries: int = 8) -> bool:
        """滚到评论区，检查评论列表里是否真的出现了 needle（推广链接）。

        这是「线上复核」的实现 —— 项目铁律：成功判据必须去线上数，
        不能信「点了发送按钮」。TikTok 侧就因此踩过「假成功」（台账写 ok=True，
        评论其实没落地），YouTube 侧同样要防。

        ⚠️ 匹配必须**忽略空白**：YouTube 渲染评论时长链接会被软换行拆断，
        直接 `needle in body` 会因为中间多一个 \n 而误判「没发出去」。

        ⚠️ 更严重的坑：只能搜**评论区**（`ytd-comment-thread-renderer` /
        `ytd-comment-view-model`），**绝对不能搜 document.body** ——
        视频简介里本来就带着另一条推广链接，搜 body 的话评论没发出去
        也可能「通过」→ 台账误记 ok=True（实测 2026-10-12 差点栽这个）。
        """
        if not needle:
            return False
        want = re.sub(r"\s+", "", needle)
        if not want:
            return None
        p = self.page
        ever_saw_thread = False
        for _ in range(tries):
            try:
                found = p.evaluate(
                    r"""
                    (want) => {
                      const sq = (s) => (s || '').replace(/\s+/g, '');
                      const els = document.querySelectorAll(
                        'ytd-comment-thread-renderer, ytd-comment-view-model');
                      if (!els.length) return -1;      // 评论区还没渲染
                      for (const e of els) {
                        if (sq(e.innerText).includes(want)) return 1;
                      }
                      return 0;                        // 渲染了，但没有我们那条
                    }
                    """, want)
                if found == 1:
                    return True
                if found == 0:
                    return False
            except Exception:  # noqa: BLE001
                pass
            # 把评论区滚进视口，逼它渲染
            try:
                p.evaluate(self.YT_SCROLL_TO_COMMENTS)
            except Exception:  # noqa: BLE001
                pass
            p.wait_for_timeout(1500)
        return None

    def comment_on(self, video: VideoItem, post_id: str, post_url: str) -> tuple[bool, str]:
        vid = (post_id or "").strip()
        if not vid and post_url:
            m = re.search(r"(?:youtu\.be/|[?&]v=)([\w-]{6,})", post_url)
            vid = m.group(1) if m else ""
        if not vid:
            return False, "拿不到 YouTube 视频 id"
        text = self.comment_text(video)
        if not text:
            return False, "没有可用的推广链接"

        led = self._comment_ledger()
        if led.has(self.name, vid):
            return True, "已评论过，跳过"

        p = self.page
        watch_url = f"https://www.youtube.com/watch?v={vid}"
        link = pick_promo(video, self.name)[0]
        # 复核用的 needle：优先平台专属链接；拿不到就退到评论文案开头
        needle = link or text[:40]

        # 整段流程重试：评论框懒加载、点击偶发不生效，一次不成不代表发不出去。
        for attempt in range(1, 4):
            try:
                p.goto(watch_url, wait_until="domcontentloaded", timeout=90000)
            except PWTimeout:
                self.log.warning("  YouTube 视频页加载超时，继续尝试")
            p.wait_for_timeout(5000)

            # ---- 0) 幂等：页面上已经有我们这条评论就不要再发 ----
            # 化解「上一次尝试其实发成功了、复核却没找到 → 又发一条」的重复风险。
            # ⚠️ 必须在 send 之前且要读到确定答案；评论区没渲染出来时
            #    （None）宁可先不发，也不能重发刷屏。
            have = self._yt_comment_present(needle, tries=4)
            if have is None:
                self.log.warning("  评论区还没渲染出来，先不发送（宁可漏发也别重发）")
            elif have:
                pinned, pin_note = (False, "评论已存在，跳过置顶")
                if self._comment_cfg().get("pin", True):
                    pinned, pin_note = self._yt_pin_first_comment(vid, needle=needle)
                led.mark(self.name, vid, video.uid, True, pinned, text[:60])
                led.save()
                return True, ("评论已存在（之前已发，未重复）"
                              + ("" if pinned else f"；置顶：{pin_note}"))

            # ---- 1) 打开评论框；打不开就整体重载一次再试 ----
            if not self._yt_open_comments():
                self.log.warning("  第 %d 次：没找到评论输入框，整体重载再试", attempt)
                try:
                    p.goto(watch_url, wait_until="domcontentloaded", timeout=90000)
                except Exception:  # noqa: BLE001
                    pass
                p.wait_for_timeout(6000)
                if not self._yt_open_comments():
                    self.log.warning("  第 %d 次：重载后仍没评论输入框", attempt)
                    continue
            p.wait_for_timeout(1500)

            if not self._try_fill(list(self.COMMENT_EDITOR), text):
                self.log.warning("  第 %d 次：评论框点开了但填不进字，重试", attempt)
                continue
            p.wait_for_timeout(1200)

            # 回读：填进去的字里必须有推广链接（同发布侧的铁律：写完必须回读）
            back = ""
            for sel in self.COMMENT_EDITOR:
                try:
                    loc = p.locator(sel).first
                    if loc.count():
                        back = (loc.inner_text() or "").strip()
                        if back:
                            break
                except Exception:  # noqa: BLE001
                    continue
            if not back or (link and link not in back):
                self.log.warning("  第 %d 次：评论回读没看到推广链接，重试", attempt)
                continue

            if not self._try_click(list(self.COMMENT_SUBMIT)):
                self.log.warning("  第 %d 次：没找到评论「发送」按钮，重试", attempt)
                continue
            p.wait_for_timeout(4000)

            # ---- 2) 线上复核：**不重载**，直接滚到评论区数 ----
            # 为什么不用 reload：实测 reload 之后评论框反而更难找到、
            # 评论也可能还没渲染出来（2026-10-12 假阴性的来源）。
            if not self._yt_comment_present(needle, tries=8):
                self.log.warning("  第 %d 次：线上没找到刚发的评论，重试", attempt)
                continue

            pinned, pin_note = (False, "未开启置顶")
            if self._comment_cfg().get("pin", True):
                pinned, pin_note = self._yt_pin_first_comment(vid, needle=needle)
            led.mark(self.name, vid, video.uid, True, pinned, text[:60])
            led.save()
            return True, ("评论已发并置顶" if pinned
                          else f"评论已发（置顶未成功：{pin_note}）")

        self._snapshot("yt_comment_failed")
        return False, "重试 3 次仍未确认评论发出去（线上没找到）"

    def _yt_pin_first_comment(self, vid: str, needle: str = "") -> tuple[bool, str]:
        """把刚发的那条评论置顶。返回 (成功, 原因)。

        ⚠️ 判据必须是**线上徽标**，绝不是「点到了菜单项」：
        实测 2026-10-12，操作菜单展开正常（`置顶 / 修改 / 删除` 三个都在），
        「置顶」也点得到，但点下去 YouTube 立刻弹：
            「帮助我们保障 YouTube 的安全 —— 因为频道历史记录不足，
              你的频道失去了使用高级功能的权限……取消 / 验证」
        旧代码于是照样报「评论已置顶 ✅」—— 又一次假成功。
        评论置顶在 YouTube 属于**高级功能**，频道历史记录不够的号会被收回。

        ⚠️ 也不能盲点「第 0 条评论」：YouTube 默认按「热门」排序，
        刚发的评论未必排第一 —— 盲点会把别人的评论置顶。
        """
        p = self.page
        # 账号级限制缓存：撞过一次墙就别再每条都撞（评论本身照发）
        if getattr(self, "_yt_pin_blocked", False):
            return False, "YouTube 置顶权限被收回（频道历史记录不足），已跳过"
        try:
            # 把评论区滚进视口（#comments 必须可见，线程才会渲染）
            for _ in range(3):
                try:
                    p.evaluate("() => { const c = document.querySelector('#comments');"
                               " if (c) c.scrollIntoView({block:'start'}); }")
                except Exception:  # noqa: BLE001
                    pass
                p.wait_for_timeout(700)
            p.wait_for_timeout(1200)

            # 先在线数一下这条评论当前有没有置顶徽标（判据用）
            def _pinned_now() -> bool:
                try:
                    return bool(p.evaluate(
                        r"""(w) => {
                            const sq = s => (s||'').replace(/\s+/g,'');
                            const ts=[...document.querySelectorAll(
                                'ytd-comment-thread-renderer')];
                            const i = ts.findIndex(t => sq(t.innerText).includes(w));
                            return i >= 0 && /Pin|置顶/.test(ts[i].innerText || '');
                        }""", re.sub(r"\s+", "", needle)))
                except Exception:  # noqa: BLE001
                    return False
            if needle and _pinned_now():
                return True, "已置顶（线上有徽标）"

            # 定位到我们那条评论线程；定位不到就放弃，绝不退回第 0 条
            if not needle:
                return False, "拿不到推广链接，跳过置顶（宁可不顶，也不会顶错人）"
            try:
                idx = p.evaluate(
                    r"""(w) => {
                        const sq = s => (s||'').replace(/\s+/g,'');
                        const ts=[...document.querySelectorAll(
                            'ytd-comment-thread-renderer')];
                        return ts.findIndex(t => sq(t.innerText).includes(w));
                    }""", re.sub(r"\s+", "", needle))
            except Exception:  # noqa: BLE001
                idx = -1
            if idx is None or idx < 0:
                return False, "评论区里没找到我们那条评论，跳过置顶（宁可不顶）"

            box = p.locator("ytd-comment-thread-renderer").nth(idx)
            box.hover()
            p.wait_for_timeout(800)
            if not self._try_click(["ytd-comment-thread-renderer #action-menu button",
                                    "#action-menu button",
                                    "ytd-comment-actions #action-menu"]):
                return False, "没点开评论的操作菜单"
            p.wait_for_timeout(1500)

            if not self._try_click(["ytd-menu-service-item-renderer:has-text('置顶')",
                                    "ytd-menu-service-item-renderer:has-text('Pin')",
                                    "tp-yt-paper-item:has-text('置顶')",
                                    "tp-yt-paper-item:has-text('Pin')"]):
                return False, "菜单里没找到「置顶」项"
            p.wait_for_timeout(3000)

            # ⚠️ 点完之后先看弹了什么框 —— 权限不足的话置顶根本没生效
            dlg = ""
            try:
                dlg = p.evaluate(r"""
                () => {
                  const vis = (e) => { const r=e.getBoundingClientRect();
                                       const s=getComputedStyle(e);
                                       return r.width>0&&r.height>0
                                           &&s.visibility!=='hidden'&&s.display!=='none'; };
                  const d=[...document.querySelectorAll(
                      'tp-yt-paper-dialog, ytd-dialog, [role="dialog"],'
                      + ' [role="alertdialog"]')].filter(vis)
                    .map(e => (e.innerText||'').replace(/\s+/g,' ').trim())
                    .find(Boolean) || '';
                  return d;
                }""") or ""
            except Exception:  # noqa: BLE001
                dlg = ""

            if dlg:
                # 把框关掉（绝不点「验证」—— 那是身份证件验证，别乱点）
                self._try_click(["tp-yt-paper-dialog button:has-text('取消')",
                                 "button:has-text('取消')",
                                 "button:has-text('Cancel')"])
                p.wait_for_timeout(1500)
                if re.search(r"历史记录不足|高级功能|lost access|advanced features", dlg):
                    # 账号级限制：同一条路上后面每条都会撞同一堵墙，
                    # 记一个会话级标记，本会话不再白撞（评论本身照发）。
                    self._yt_pin_blocked = True
                    return False, ("YouTube 以「频道历史记录不足、失去高级功能权限」"
                                   "拒绝了置顶（置顶需先积累频道历史或做验证；"
                                   "本会话后续视频不再重复尝试）")
                if _pinned_now():
                    return True, "已置顶（线上有徽标）"
                return False, f"置顶被弹窗挡住：{dlg[:80]}"

            if _pinned_now():
                self.log.info("  YouTube 评论已置顶 ✅")
                return True, "已置顶（线上有徽标）"
            return False, "置顶后线上没看到徽标"
        except Exception as e:  # noqa: BLE001
            self.log.warning("  YouTube 评论置顶失败（不影响评论本身）：%s", type(e).__name__)
            return False, f"{type(e).__name__}: {e}"


class TikTokWebPublisher(WebPublisher):
    name = "tiktok"
    home_url = "https://www.tiktok.com/upload?lang=en"
    upload_url = "https://www.tiktok.com/upload?lang=en"

    def _logged_in(self) -> bool:
        """以 **cookie 为准**，不看 URL。

        踩过的坑（2026-09-24 实测）：登录成功后 TikTok 会在**新标签页**打开 TikTok Studio，
        原来那个标签页的 URL 里还留着 `/login`。而旧代码第一句就是
        `if "/login" in self.page.url: return False` —— 于是明明已经登录了，
        这里每 3 秒返回一次 False，`login_platforms.py` 一直干等到超时。
        （现象：窗口标题已经是 "TikTok Studio"，脚本却还在说「请在弹出的浏览器里登录」。）

        `sessionid` / `sessionid_ss` / `sid_tt` 只有真的登录了才会有，比 URL 可靠得多。
        """
        try:
            names = {c.get("name") for c in self.ctx.cookies()}
        except Exception:  # noqa: BLE001
            return False
        return bool(names & {"sessionid", "sessionid_ss", "sid_tt"})

    # 新版 TikTok Studio 的发布按钮（实测 data-e2e='post_video_button' 存在）。
    # 文字候选放后面兜底 —— ⚠️ `:has-text('发布')` 会同时命中「**预约**发布」，
    # 所以必须 data-e2e 优先，别让文字候选抢在前面。
    POST_BTN_SELECTORS = (
        "button[data-e2e='post_video_button']",
        "button[data-e2e='post_button']",
        "button:has-text('Post')",
        "button:has-text('发布')",
    )

    def _post_button(self):
        """返回「可见且可用」的发布按钮 locator；没有就返回 None。"""
        for sel in self.POST_BTN_SELECTORS:
            try:
                loc = self.page.locator(sel).first
                if loc.count() and loc.is_visible() and loc.is_enabled():
                    return loc
            except Exception:  # noqa: BLE001
                continue
        return None

    # ---- 上传被 TikTok 明确拒绝（2026-10-01 task369641 事故）----
    # 那次的症状：等「发布按钮可用」等满 40 分钟才超时报错，日志里只有一句
    # 「文件已提交，等待 TikTok 处理……」，看不出任何原因。翻快照才发现页面
    # 顶部早就挂着：
    #     <div class="upload-text-container">
    #       「出错了」
    #       「重新上传此文件：Cuando_el_amor_se_alejó_norm.mp4」
    # 而发布按钮是 `data-disabled="true"` —— 即 TikTok **已经判定上传失败**，
    # 我们还在傻等一个永远不会启用的按钮，白等 40 分钟，还拿不到失败原因。
    # ⚠️ 这不是文件名非 ASCII 导致的（El_Discípulo_del_Santuario 等一堆
    #    非 ASCII 素材都发成功过），是 TikTok 侧偶发拒绝。所以修法不是改文件名，
    #    而是**尽早识别并放弃**，把原因讲清楚，交给第二天补发。
    UPLOAD_REJECT_TEXTS = (
        "重新上传此文件",   # 中文 UI
        "Reupload",        # 英文 UI
        "上传失败",
        "Upload failed",
    )

    def _upload_rejected(self):
        """页面是否已明确提示「出错了 / 重新上传此文件」。"""
        for t in self.UPLOAD_REJECT_TEXTS:
            try:
                loc = self.page.get_by_text(t, exact=False).first
                if loc.count() and loc.is_visible():
                    return True
            except Exception:  # noqa: BLE001
                continue
        return False

    def _wait_post_button_ready(self, p, deadline_s: int = 2400) -> bool:
        """等「发布」按钮变可用。

        True  = 可以发布；
        False = 等满 deadline 也没等到（上层放弃本条）；
        raise = TikTok 已明确拒绝这个文件（「出错了 / 重新上传此文件」），
                此时发布按钮是 disabled 的，再等也不会启用 —— 立刻放弃，
                把原因讲清楚，交给下一轮补发。
        """
        deadline = time.time() + deadline_s
        while time.time() < deadline:
            if self._post_button() is not None:
                self.log.info("  上传完成，发布按钮已可用 ✅")
                return True
            if self._upload_rejected():
                self._snapshot("tiktok_upload_rejected")
                raise RuntimeError(
                    "TikTok 明确拒绝了这个文件（页面提示「出错了 / 重新上传此文件」），"
                    "放弃发布，交给下一轮补发"
                )
            p.wait_for_timeout(4000)
        return False

    # ---- 「内容可能受限」/「继续发布？」拦截框（点发布之后才弹）----
    # 实测**两个框前后脚出现**，都是 `div.TUXModal.common-modal[role=dialog]`：
    #
    # ① 「内容可能受限」—— 纯告知，文案「你仍然可以发布……」
    #      div.common-modal-close           ← ✕（是 **div**，不是 button）
    #      div.common-modal-footer > button[aria-label='替换视频']   ← 只有这一个
    #      （用的是老的 Button__root--type-neutral 组件族）
    # ② 「继续发布？」—— 真正的确认框，文案「我们仍在检查你的视频是否存在潜在问题。检查尚未完成，仍要发布？」
    #      div.common-modal-footer
    #        ├ button.TUXButton--secondary「取消」
    #        └ button.TUXButton--primary  「立即发布」   ← 必须点这个
    #      （用的是新的 TUXButton 组件族；**没有 ✕**，common-modal-close 计数为 0）
    #
    # 我们的素材是从源站下载的推广片，被判「非原创内容、劣质内容」很正常。
    # 流程：点发布 → 弹①（点 ✕ 关掉）→ 弹②（点「立即发布」）→ 真的发出去。
    RESTRICT_MODAL = "div.TUXModal.common-modal[role='dialog']"
    RESTRICT_CONFIRM_LABELS = (
        "立即发布", "立即上传", "仍然发布", "继续发布", "确认发布", "仍要发布",
        "Post now", "Post anyway", "Publish anyway", "Publish now", "Continue",
    )
    # 绝不能被当成「继续」的按钮 —— 点了会取消，或者弹出文件选择框
    RESTRICT_NEVER_LABELS = ("取消", "替换视频", "替换", "放弃",
                             "Cancel", "Replace", "Discard")

    def _restrict_modal_open(self) -> bool:
        """拦截框是否开着。

        ⚠️ **不能**靠 body 文本判断 —— 页面「检查」区那行 status-warn 里
        也写着「内容可能受限。你仍然可以发布……」，body 文本判断会永远为真。
        必须认 modal 独有的结构（`.TUXModal.common-modal[role=dialog]`）。
        """
        try:
            loc = self.page.locator(self.RESTRICT_MODAL)
            return loc.count() > 0 and loc.first.is_visible()
        except Exception:  # noqa: BLE001
            return False

    def _dismiss_restrict_modal(self) -> str:
        """处理拦截框；返回 'confirm'（继续发布）/ 'close'（关掉）/ ''（失败）。"""
        # 1) 按文案找「继续发布」类按钮（限定在框内，别点到页面别处的「发布」）
        sel = [f"{self.RESTRICT_MODAL} button:has-text('{t}')"
               for t in self.RESTRICT_CONFIRM_LABELS]
        if self._try_click(sel):
            self.log.info("  拦截框：已点「继续发布」")
            return "confirm"

        # 2) 退一步：点框 footer 里的**主按钮**（TUXButton--primary =「立即发布」）。
        #    「取消」是 secondary、「替换视频」是另一个组件族，撞不上；
        #    但仍然回读文案、过一遍黑名单再点，双保险。
        try:
            btn = self.page.locator(
                f"{self.RESTRICT_MODAL} .common-modal-footer "
                "button.TUXButton--primary").first
            if btn.count() and btn.is_visible():
                label = (btn.inner_text() or "").strip()
                if not any(b in label for b in self.RESTRICT_NEVER_LABELS):
                    btn.click(timeout=8000)
                    self.log.info("  拦截框：已点主按钮「%s」", label[:12])
                    return "confirm"
        except Exception:  # noqa: BLE001
            pass

        # 3) 再不行才关掉（「内容可能受限」有 ✕，「继续发布？」没有）
        for s in (f"{self.RESTRICT_MODAL} .common-modal-close",
                  f"{self.RESTRICT_MODAL} .common-modal-close-icon",
                  f"{self.RESTRICT_MODAL} [class*='modal-close']"):
            try:
                loc = self.page.locator(s).first
                if loc.count() and loc.is_visible():
                    loc.click(timeout=8000)
                    self.log.info("  拦截框：已点 ✕ 关闭")
                    return "close"
            except Exception:  # noqa: BLE001
                continue
        return ""

    def _upload(self, video: VideoItem, title: str, desc: str) -> tuple[str, str]:
        p = self.page
        # ⚠️ TikTok Studio /upload 这个页面的 `wait_until="commit"` **flaky**：
        # 2026-09-30 实测 1 分钟内两次访问，前一次 0.84s commit，后一次 30s 都不 commit，
        # 但失败快照（logs/snapshots/tiktok_error.html）页面其实是**完整上传页**
        # （title='TikTok Studio'、含「选择要上传的视频」「文件格式：mp4」…）。
        # 不是限流（40s 内翻转），是 Playwright commit 信号在这台服务器上不稳定。
        # 结论：**不再以 commit 触发作为「页面可用」判据**，改为
        #   ① goto 超时只 warn、不当成发布失败（导航超时≠页面没在加载）；
        #   ② 真正的「页面能上传」判据是下面 file_input.wait_for(state="attached")，
        #      它是权威信号 —— 那个元素要是不在，整个 _upload 后面会照常抛错，
        #      不会越过保护闸门（no_promo_link、_caption_ok 等都照常生效）。
        # 这里超时不再 300s 死等，因为 commit 不触发时确实可以「不等 commit 直接等元素」。
        # 元素等放宽到 180s，给第一次访问慢启动的余地。
        try:
            p.goto(self.upload_url, wait_until="commit", timeout=120000)
        except PWTimeout:
            self.log.warning("  /upload 导航 120s 未 commit（已知 flaky，2026-09-30 探针证实），"
                             "继续等上传控件 —— 由 file_input.wait_for 兜底判可用性")
        except Exception as e:
            # 2026-11-14：间歇 net::ERR_HTTP_RESPONSE_CODE_FAILURE（快照是空的
            # www.tiktok.com 错误页，无上传控件），curl 对同一 URL 却 200 —— 属
            # 浏览器会话内的瞬时 HTTP 抖动。导航报错 ≠ 页面打不开，等 3 秒重试
            # 一次；仍失败才交给下面 file_input.wait_for 做权威兜底。
            self.log.warning("  /upload 导航异常 %s: %s —— 3 秒后重试一次",
                             type(e).__name__, str(e)[:120])
            p.wait_for_timeout(3000)
            try:
                p.goto(self.upload_url, wait_until="domcontentloaded", timeout=60000)
                self.log.info("  /upload 重试导航成功")
            except Exception as e2:
                self.log.warning("  /upload 重试导航仍失败 %s: %s（交给上传控件兜底）",
                                 type(e2).__name__, str(e2)[:120])
        p.wait_for_timeout(5000)

        # 进页面就可能弹引导遮罩（react-joyride），先点掉再干活
        self._dismiss_tour_overlay()

        # ⚠️ TikTok Studio 的 <input type=file> 是**隐藏**的：
        #    快照实测 `style="display: none;"`，可见的是外面那圈拖拽区。
        #    旧写法 `wait_for_selector("input[type=file]")` 默认 state="visible"，
        #    于是 60 秒里 113 次全都「resolved to hidden」→ TimeoutError，
        #    一条都没发出去（2026-09-24 实测，见 logs/snapshots/tiktok_error.html）。
        #    set_input_files 不要求可见，只要 attached 即可。
        #    超时 60s → 180s：搭配上面「commit 超时不视为失败」策略，
        #    给慢启动留余地（实测首次访问 commit 慢时元素也会慢出现）。
        file_input = p.locator("input[type=file][accept*='video']").first
        if not file_input.count():
            file_input = p.locator("input[type=file]").first
        file_input.wait_for(state="attached", timeout=180000)
        file_input.set_input_files(str(video.path))
        self.log.info("  文件已提交（%.1f MB），等待 TikTok 处理……",
                      video.path.stat().st_size / 1e6)

        # 等「发布」按钮可用 —— 这一步以前只固定 sleep 8 秒，
        # 大文件根本传不完，点下去无效，却照样被记成成功。
        if not self._wait_post_button_ready(p):
            self._snapshot("tiktok_post_button_never_ready")
            raise RuntimeError("等待 TikTok 上传完成超时，放弃发布")

        # ⚠️⚠️ 上传完之后才会弹「全新编辑功能已上线」引导遮罩（react-joyride）。
        # 它就是 2026-09-24 那次「上传成功、文案填不上、发布按钮点不动」的真凶：
        # 遮罩盖住整页 → 每次 click 都卡满 30 秒 actionability 超时 →
        # 最后报「找不到 Post 按钮」，而截图里表单明明好好的。
        self._dismiss_tour_overlay()

        caption = f"{title}\n\n{desc}"[:2200]
        # 文案框是 Draft.js：
        #   <div class="notranslate public-DraftEditor-content" contenteditable="true" role="combobox">
        # 外面套一层 data-e2e='caption_container'。旧候选里
        # `.public-DraftStyleDefault-block` 在空编辑器时未必可见，所以换成下面这套。
        filled = self._try_fill(list(self.CAPTION_SELECTORS), caption)
        if not filled:
            # 2026-11-14：填入过程可能超时抛异常，但文字已经落进框里
            # （快照证实）。**不再只凭返回值判死**，改以回读校验为唯一权威：
            # 推广链接必须在 + 长度 ≥80%，否则照样拒绝发布（铁律不变）。
            self.log.warning("  文案填入过程未正常返回，改以回读校验判定")
        p.wait_for_timeout(1500)

        link = pick_promo(video, self.name)[0]
        # ⚠️⚠️ 回读校验：`_try_fill` 逐字敲进 Draft.js 会被吞字，不校验就可能
        # 发出「文案半截 + 没链接」的视频（2026-09-24 task364033）。
        ok, why = self._caption_ok(caption, link)
        if not ok:
            self.log.warning("  首次回读未过（%s），重填一次再校验", why)
            self._try_fill(list(self.CAPTION_SELECTORS), caption)
            p.wait_for_timeout(1500)
            ok, why = self._caption_ok(caption, link)
        if not ok:
            raise RuntimeError(f"文案回读校验没过，拒绝发布：{why}")
        self.log.info("  文案回读校验通过 ✅（%d 字）", len(self._read_caption()))

        # ---- 点发布 + 处理拦截框 ----
        # 实测流程：点发布 → 弹「内容可能受限」（点 ✕ 关掉）→ 紧接着弹
        # 「继续发布？…仍要发布？」（点红色主按钮「立即发布」）→ 才真的发出去。
        # 两个框都可能出现，也可能只出现一个，所以这里做成循环：
        #   有拦截框 → 处理掉；没有 → 点发布。最多点 3 次。
        deadline = time.time() + 300
        clicks = 0
        stuck = 0
        while time.time() < deadline:
            if "/upload" not in (p.url or ""):
                break
            if self._restrict_modal_open():
                act = self._dismiss_restrict_modal()
                if not act:
                    stuck += 1
                    if stuck >= 3:
                        self._snapshot("tiktok_restrict_modal_stuck")
                        raise RuntimeError(
                            "「内容可能受限 / 继续发布？」拦截框处理不了（截图见 logs/snapshots）")
                else:
                    stuck = 0
                p.wait_for_timeout(2500)
                continue
            if clicks >= 3:
                break
            btn = self._post_button()
            if btn is None:
                p.wait_for_timeout(3000)
                continue
            self._dismiss_tour_overlay()
            try:
                btn.click(timeout=20000)
            except Exception as e:  # noqa: BLE001
                self.log.warning("  常规点击失败（%s），退到 JS 直点", type(e).__name__)
                self._try_click(list(self.POST_BTN_SELECTORS))
            clicks += 1
            self.log.info("  已点击发布（第 %d 次），等待结果……", clicks)
            p.wait_for_timeout(6000)

        # 校验：发布成功后 TikTok 会离开 /upload 页面。
        # 光「点到了按钮」不算成功 —— 这正是 YouTube 那次的教训。
        url = p.url or ""
        if "/upload" not in url:
            self._snapshot("posted")
            self.log.info("  ✅ 已跳转，确认发布成功：%s", url[:80])
            return "", url
        self._snapshot("tiktok_no_redirect")
        raise RuntimeError("点了 Post 但页面没跳转，未确认发布成功")

    # ---------------- 评论区推广链接（2026-10-12） ----------------
    # 2026-10-12 实测（probe_tt_comment_ui3）：
    #   · 评论面板**默认不渲染**，必须先点 `[data-e2e='comment-icon']` 才出现；
    #   · 输入框是 Draft.js：`div.notranslate.public-DraftEditor-content[role=textbox]`
    #     （外面套 `[data-e2e='comment-input']`）；
    #   · 发送按钮 `[data-e2e='comment-post']`。
    COMMENT_OPEN = ("[data-e2e='comment-icon']", "[data-e2e='comment-count']")
    COMMENT_INPUT = (
        "[data-e2e='comment-input'] .public-DraftEditor-content",
        ".public-DraftEditor-content",
        "[data-e2e='comment-input'] [contenteditable='true']",
        "[data-e2e='comment-input']",
    )
    COMMENT_POST_BTN = (
        "[data-e2e='comment-post']",
        "button[data-e2e='comment-post']",
        "div[data-e2e='comment-post']",
    )

    def _on_video_page(self) -> bool:
        """确认现在**真的**停在视频页。

        ⚠️ TikTok Studio 会自己把标签页抢回 /upload 或 /content
        （代码里早有记录，见 check_channel_api / audit_tiktok_ledger 的注释）。
        不校验就会对着上传页找评论框 → 永远找不到。
        """
        try:
            if "/video/" not in (self.page.url or ""):
                return False
            return self.page.locator("[data-e2e='feed-video']").count() > 0
        except Exception:  # noqa: BLE001
            return False

    def _tt_open_video_page(self, url: str, attempts: int = 4) -> bool:
        p = self.page
        for i in range(attempts):
            try:
                p.goto(url, wait_until="domcontentloaded", timeout=90000)
            except Exception as e:  # noqa: BLE001
                # ⚠️ 除了超时，还会遇到 `net::ERR_HTTP_RESPONSE_CODE_FAILURE`
                #    —— TikTok 对高频访问视频页会直接甩非 2xx（实测 2026-10-12
                #    连续探针之后就是这样）。这不是「视频不存在」，歇一会儿能恢复，
                #    所以必须当普通失败重试，不能直接判死。
                self.log.warning("  TikTok 视频页第 %d 次加载失败（%s），重试",
                                 i + 1, type(e).__name__)
                p.wait_for_timeout(5000 * (i + 1))
            p.wait_for_timeout(7000)
            if self._on_video_page():
                return True
            self.log.warning("  TikTok 视频页第 %d 次没进去（当前 %s），重试",
                             i + 1, (p.url or "")[:60])
        return self._on_video_page()

    def _handle(self) -> str:
        h = ""
        try:
            h = str(self.opts.get("handle", "") or "")
        except Exception:  # noqa: BLE001
            h = ""
        return h or "chinaexpert11"

    def _norm_title(self, s: str) -> str:
        return re.sub(r"[^0-9a-zA-Z\u4e00-\u9fff\u0e00-\u0e7f\u0600-\u06ff]+",
                      "", (s or "")).lower()

    def _resolve_posted_video_url(self, video: VideoItem, timeout_s: int = 90) -> str:
        """发布成功后，从 Studio 内容列表里把刚发的那条视频的真实链接找出来。

        为什么需要：TikTok 发布成功后只跳 `/tiktokstudio/content`（通用页），
        台账里 post_id 本来就是空的 —— 没有视频 id 就没法去视频页发评论。
        判据用**标题包含匹配**（和 audit_tiktok_ledger.match_online 同一个思路）。
        """
        p = self.page
        want = self._norm_title(video.title)
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            try:
                p.goto("https://www.tiktok.com/tiktokstudio/content",
                       wait_until="commit", timeout=120000)
            except Exception:  # noqa: BLE001
                pass
            p.wait_for_timeout(6000)
            try:
                items = p.evaluate(r"""
                () => {
                  const out = [];
                  document.querySelectorAll('a[href*="/video/"]').forEach(a => {
                    const href = a.href.split('?')[0];
                    let box = a, title = '';
                    for (let i = 0; i < 6 && box; i++) {
                      box = box.parentElement;
                      if (!box) break;
                      const t = (box.innerText || '').trim();
                      if (t.length > 8) { title = t.slice(0, 160); break; }
                    }
                    out.push({url: href, title: title.replace(/\s+/g, ' ')});
                  });
                  return out;
                }
                """) or []
            except Exception:  # noqa: BLE001
                items = []
            for it in items:
                if want and want in self._norm_title(it.get("title", "")):
                    return it["url"]
            # 刚发的通常在列表最前面；标题被截断时兜底取第一条
            if items:
                self.log.info("  内容列表第一条：%s（标题未精确匹配，按最新一条处理）",
                              items[0]["url"].rsplit("/", 1)[-1])
                return items[0]["url"]
            p.wait_for_timeout(5000)
        return ""

    def _persist_resolved_url(self, uid: str, vid: str, url: str) -> None:
        """把解析出来的 TikTok 视频链接回写 publishes（只填空，不清空）。

        `_upload` 之后 DB 里 post_id 是空的（Studio 只跳通用页），真实链接是
        `_resolve_posted_video_url` 解析出来的。不落库的话，backfill / audit
        永远定位不到这些视频 —— 2026-10-12 实测已累计 7 条没评论的视频。
        """
        try:
            from src.config import path_in  # noqa: PLC0415
            from src.state import Store  # noqa: PLC0415
            st = Store(path_in(self.cfg, self.cfg.storage.get("state_db", "data/state.db")))
            try:
                done = st.enrich_post(uid, self.name, vid, url)
            finally:
                st.close()
            if done:
                self.log.info("  已把解析出的视频链接回写台账：%s", vid)
        except Exception as e:  # noqa: BLE001
            self.log.warning("  视频链接回写失败（不影响评论）：%s", type(e).__name__)

    def _tt_comment_count(self) -> int:
        """当前视频的评论数（读不到返回 -1）。用来做「发完必须线上复核」的判据。

        ⚠️ 只认 `[data-e2e='comment-count']` 是不够的：评论面板没展开时
        这个元素压根不在 DOM 里，于是前后都是 -1 → 只能退化成
        「输入框已清空」这个弱判据（2026-10-12 实测第一条就是这样）。
        所以这里补一条：**打开评论面板后数 `comment-level-1` 条数**。
        """
        # 1) 先试原生计数元素
        try:
            loc = self.page.locator("[data-e2e='comment-count']").first
            if loc.count():
                t = (loc.inner_text() or "").strip()
                digits = re.sub(r"[^\d]", "", t)
                if digits:
                    return int(digits)
        except Exception:  # noqa: BLE001
            pass
        # 2) 兜底：展开面板数一级评论条数（TikTok 只渲染可见的，但足够做增减判据）
        try:
            if self._tt_open_comment_panel():
                self.page.wait_for_timeout(1200)
                n = self.page.evaluate(
                    "() => document.querySelectorAll(\"[data-e2e='comment-level-1']\").length")
                if isinstance(n, int) and n >= 0:
                    return n
        except Exception:  # noqa: BLE001
            pass
        return -1

    def _tt_open_comment_panel(self, tries: int = 5) -> bool:
        """点开评论面板，直到输入框真的出现。

        ⚠️ 面板是懒加载 + 时有时无：实测点一次可能什么都不渲染。
        判据只看「输入框在不在」，不看「点没点到」。
        """
        p = self.page
        for i in range(tries):
            try:
                if p.locator(".public-DraftEditor-content").count():
                    return True
            except Exception:  # noqa: BLE001
                pass
            self._try_click(list(self.COMMENT_OPEN))
            p.wait_for_timeout(3000)
        try:
            return p.locator(".public-DraftEditor-content").count() > 0
        except Exception:  # noqa: BLE001
            return False

    def _tt_panel_ready(self, tries: int = 6) -> bool:
        """评论面板是否**真的**渲染出来了。

        判据二选一：输入框出现（`.public-DraftEditor-content`）或
        已经渲染出至少一条一级评论。只要有一个就说明面板是活的。
        单次 `_try_click` 经常点不开（实测），所以要多轮重点。
        """
        p = self.page
        for _ in range(tries):
            try:
                if p.locator(".public-DraftEditor-content").count():
                    return True
                n = p.evaluate(
                    "() => document.querySelectorAll("
                    "\"[data-e2e='comment-level-1']\").length")
                if isinstance(n, int) and n > 0:
                    return True
            except Exception:  # noqa: BLE001
                pass
            self._try_click(list(self.COMMENT_OPEN))
            p.wait_for_timeout(2500)
        return False

    def _tt_comment_has_link(self, needle: str):
        """评论区的一级评论里，有没有含我们推广链接的那条。

        返回 **三态**：
          · True  —— 确定有（不要去重发）
          · False —— 确定没有（可以发）
          · None  —— **读不到，不确定**（评论区打不开/没渲染）
        这个 None 极其重要：`CommentLedger` 覆盖 bug 抹掉成功记录后，
        重跑时旧逻辑在这里返回 False → 又发一条 → 用户看到重复评论。
        「不确定」时必须拒绝发送，只能由人确认后再放行 —— 宁可漏发，不可重发。
        """
        if not needle:
            return None
        if not self._tt_panel_ready():
            return None
        p = self.page
        for _ in range(3):
            try:
                n = p.evaluate(
                    r"""(w) => {
                        const sq = (s) => (s || '').replace(/\s+/g, '');
                        const els = document.querySelectorAll("[data-e2e='comment-level-1']");
                        let c = 0;
                        for (const e of els) { if (sq(e.innerText).includes(sq(w))) c++; }
                        return {n: els.length, hit: c};
                    }""", needle)
                if isinstance(n, dict):
                    return bool(n.get("hit"))
            except Exception:  # noqa: BLE001
                pass
            p.wait_for_timeout(2500)
        return None

    def comment_on(self, video: VideoItem, post_id: str, post_url: str) -> tuple[bool, str]:
        text = self.comment_text(video)
        if not text:
            return False, "没有可用的推广链接"

        vid = (post_id or "").strip()
        url = ""
        if vid:
            url = f"https://www.tiktok.com/@{self._handle()}/video/{vid}"
        elif post_url and "/video/" in post_url:
            url = post_url
            vid = url.rstrip("/").rsplit("/", 1)[-1]
        if not url:
            url = self._resolve_posted_video_url(video)
            if url:
                vid = url.rstrip("/").rsplit("/", 1)[-1]
                # 解析出来了就**落库**：不然后续补发/审计脚本拿不到视频 id，
                # 这些视频永远排不进评论清单（2026-10-12 实测 7 条中招）。
                self._persist_resolved_url(video.uid, vid, url)
        if not url or not vid:
            return False, "定位不到刚发布的 TikTok 作品链接"

        led = self._comment_ledger()
        if led.has(self.name, vid):
            return True, "已评论过，跳过"

        p = self.page
        link = pick_promo(video, self.name)[0]
        # 复核用的 needle：TikTok 专属链接（挂错码=流量记到别的渠道）
        needle = link or text[:40]

        # ---- 幂等：评论里已经有我们这条就不发（防同一条视频两条一样评论）----
        # 和 YouTube 侧同一教训。但 TikTok 这里有个更狠的坑
        # （2026-10-12 用户实际看到重复评论）：
        #   台账被 CommentLedger 覆盖 bug 抹掉 → 重跑时以为没发过 →
        #   幂等检查又因为「评论面板没打开」返回 False → 又发一条。
        # 所以这里必须是**三态**：读不到（None）时**拒绝发送**，
        # 交给人确认。宁可漏发一条，也不能在用户视频下刷重复评论。
        #
        # ⚠️ 次序坑（2026-10-12 补）：查重必须**先打开这条视频的页面**再查。
        #    早先查重排在开页面之前，实际查的是「上一条视频」的评论区 ——
        #    对当前视频等于没查，只靠台账兜底。现在先开页面，查重才有意义；
        #    顺带把限流失败正确归因成「没能打开视频页」，触发自动冷却。
        if not self._tt_open_video_page(url):
            self._snapshot("tt_video_page_failed")
            return False, "没能打开 TikTok 视频页（可能被 Studio 抢跳）"
        already = self._tt_comment_has_link(needle)
        if already is None:
            self._snapshot("tt_comment_panel_unreadable")
            return False, ("评论数读不到（评论面板打不开），拒绝重发以防重复；"
                           "请人工确认该视频评论区后再决定")
        if already:
            pinned = False
            if self._comment_cfg().get("pin", True):
                pinned = self._tt_pin_first_comment(needle)
            led.mark(self.name, vid, video.uid, True, pinned, text[:60])
            led.save()
            return True, ("评论已存在（之前已发，未重复）"
                          + ("并置顶" if pinned else "，置顶未确认"))

        # 整段流程重试：面板时有时无、点击偶发不生效，一次不成不代表发不出去。
        for attempt in range(1, 4):
            if not self._tt_open_video_page(url):
                self._snapshot("tt_video_page_failed")
                return False, "没能打开 TikTok 视频页（可能被 Studio 抢跳）"
            before = self._tt_comment_count()

            if not self._tt_open_comment_panel():
                self.log.warning("  第 %d 次：评论面板没展开，重试", attempt)
                continue
            if not self._try_fill(list(self.COMMENT_INPUT), text):
                self.log.warning("  第 %d 次：输入框填不进字，重试", attempt)
                continue
            p.wait_for_timeout(1200)

            back = ""
            for sel in self.COMMENT_INPUT:
                try:
                    loc = p.locator(sel).first
                    if loc.count():
                        back = (loc.inner_text() or "").strip()
                        if back:
                            break
                except Exception:  # noqa: BLE001
                    continue
            if not back or (link and link not in back):
                self.log.warning("  第 %d 次：评论回读没看到推广链接，重试", attempt)
                continue

            if not self._try_click(list(self.COMMENT_POST_BTN)):
                self.log.warning("  第 %d 次：没找到评论发送按钮，重试", attempt)
                continue
            p.wait_for_timeout(5000)

            # ---- 线上复核：两个判据，任一成立才算发出去 ----
            # 铁律：别信「点了按钮」，去线上数。（点发送成功但没落地，实测踩过。）
            #  ① 评论区里能找到我们那条推广链接（最强，且不受计数懒加载影响）；
            #  ② 评论数涨了。
            # ⚠️⚠️ 2026-10-12 血案：原先还有个「输入框已清空」的弱判据分支，
            # 判不了就标成功。结果 4 条视频（task369641/361892/359945/364318）
            # 被标成 ok，线上复核却是 **0 条评论**——弱判据 = 假成功。
            # 现在改成：**线上核不到一律算没确认**。标 ok=False，
            # 下次运行时幂等检查（三态）会先查线上——真发过就不重发，
            # 真没发过才补。宁可漏标，不可谎报。
            if self._tt_comment_has_link(needle):
                pinned = False
                if self._comment_cfg().get("pin", True):
                    pinned = self._tt_pin_first_comment(needle)
                led.mark(self.name, vid, video.uid, True, pinned, text[:60])
                led.save()
                return True, ("评论已发（线上评论里找到推广链接）"
                              + ("并置顶" if pinned else "，置顶未确认"))

            after = self._tt_comment_count()
            if before >= 0 and after > before:
                pinned = False
                if self._comment_cfg().get("pin", True):
                    pinned = self._tt_pin_first_comment(needle)
                led.mark(self.name, vid, video.uid, True, pinned, text[:60])
                led.save()
                return True, (f"评论已发（评论数 {before}→{after}）"
                              + ("并置顶" if pinned else "，置顶未确认"))

            # 两个强判据都不成立：不猜、不标成功。输入框状态只写进日志，
            # 台账标 ok=False，等下次幂等检查去线上定夺。
            cleared = ""
            try:
                loc = p.locator(self.COMMENT_INPUT[0]).first
                cleared = (loc.inner_text() or "").strip() if loc.count() else ""
            except Exception:  # noqa: BLE001
                cleared = ""
            led.mark(self.name, vid, video.uid, False, False,
                     "unverified_weak")
            led.save()
            self.log.warning("  第 %d 次：线上核不到（面板%s），标未确认；"
                             "下次幂等检查防重发",
                             attempt, "有残留文字" if cleared else "已空")
            self._snapshot("tt_comment_unverified")

        self._snapshot("tt_comment_failed")
        return False, "重试 3 次仍未线上确认评论发出去（不标成功，等下次幂等复查）"

    def _tt_pin_first_comment(self, needle: str = "") -> bool:
        """把刚发的那条评论置顶（best-effort，失败不影响评论本身）。

        ⚠️ 同样不能盲点第一条 —— 按 needle 定位到含我们推广链接的那条再顶。
        置顶的判据只能是线上状态，不是「点到了菜单项」。

        2026-10-12 TikTok DOM 改版后重写：旧选择器（`comment-more` /
        `div[role='menuitem']`）全已失效。新结构（probe_tt_more2/3/4 实测）：
          · 整行 = `comment-level-1` 的祖先 `DivCommentItemWrapper`；
          · 「更多」= 行内 `div[aria-haspopup='dialog']`（无需 hover）；
          · 菜单 = `div[role='dialog']` 浮层，项是层内文本恰为「置顶/Pin」的叶子；
          · 置顶成功后评论上会出现「置顶」徽标——以它做线上复核。
        """
        p = self.page
        try:
            # 1) 按 needle 定位：第一条含我们推广链接的评论（找不到退回第 0 条）
            idx = p.evaluate(r"""(needle) => {
                const sq = s => (s || '').replace(/\s+/g, '');
                const els = [...document.querySelectorAll("[data-e2e='comment-level-1']")];
                if (!els.length) return -1;
                if (needle) {
                    const w = sq(needle);
                    for (let i = 0; i < els.length; i++) {
                        if (sq(els[i].innerText).includes(w)) return i;
                    }
                }
                return 0;
            }""", needle or "")
            if idx is None or idx < 0:
                return False

            # 2) 点这条评论行里的「更多」
            got = p.evaluate(
                r"""(idx) => {
                    const el = document.querySelectorAll("[data-e2e='comment-level-1']")[idx];
                    if (!el) return 'no-comment';
                    let cur = el, row = null;
                    for (let i = 0; i < 8 && cur; i++) {
                        cur = cur.parentElement;
                        if (!cur) break;
                        if ((cur.className || '').toString().includes('DivCommentItemWrapper')) {
                            row = cur; break;
                        }
                    }
                    row = row || el.parentElement.parentElement;
                    const more = row.querySelector("div[aria-haspopup='dialog']");
                    if (!more) return 'no-more';
                    more.click();
                    return 'clicked';
                }""", idx)
            if got != "clicked":
                return False
            p.wait_for_timeout(1500)

            # 3) 浮层里点「置顶 / Pin」叶子
            ok = p.evaluate(r"""() => {
                const dlgs = [...document.querySelectorAll("div[role='dialog']")].filter(d => {
                    const r = d.getBoundingClientRect(); return r.width > 0 && r.height > 0;
                });
                for (const d of dlgs) {
                    const cands = [...d.querySelectorAll('*')].filter(e => {
                        const t = (e.textContent || '').trim();
                        return t === '置顶' || t === 'Pin' || t === 'Pin comment';
                    });
                    if (cands.length) {
                        cands[cands.length - 1].click();
                        return true;
                    }
                }
                return false;
            }""")
            if not ok:
                p.keyboard.press("Escape")
                return False
            p.wait_for_timeout(2500)

            # 4) 线上复核：我们的评论上出现「置顶」徽标才算成功
            pinned = bool(p.evaluate(r"""(idx) => {
                const el = document.querySelectorAll("[data-e2e='comment-level-1']")[idx];
                if (!el) return false;
                let row = el;
                for (let i = 0; i < 8 && row; i++) {
                    row = row.parentElement;
                    if (!row) break;
                    const t = row.innerText || '';
                    if (/置顶|Pin/i.test(t)) return true;
                }
                return false;
            }""", idx))
            if pinned:
                self.log.info("  TikTok 评论已置顶 ✅（线上徽标确认）")
            return pinned
        except Exception as e:  # noqa: BLE001
            self.log.warning("  TikTok 评论置顶失败（不影响评论本身）：%s", type(e).__name__)
        return False
