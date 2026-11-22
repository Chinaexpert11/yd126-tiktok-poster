"""源站采集器（王牌智媒 / yd126 海外任务中心）。

为什么用浏览器而不是直接打接口：
  api.yd126.com 的响应体是 WASM 加密的（AES，data 字段为密文），
  逆向成本极高且随时可能变。所以这里用 Playwright 驱动真实页面，
  读的是页面自己解密后渲染出来的 DOM，天然免疫加密变更。

登录态：Playwright 持久化 profile 存在 data/session，
  首次手动登录一次（短信/扫码），之后长期复用。
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import time
from pathlib import Path
from urllib.parse import urljoin, urlparse

from playwright.sync_api import sync_playwright, BrowserContext, Page

VIDEO_EXT = re.compile(r"\.(mp4|mov|m4v|webm|avi|mkv|flv)(\?|$)", re.I)
DOWNLOAD_HINT = re.compile(r"(download|material|素材|下载)", re.I)

# 详情页底部的推广平台标签。每个标签给的「短剧推广链接」**不一样**，
# 发到哪个平台就得用哪个平台的码。
#
# ⚠️⚠️ 标签是**按任务变的**，绝不能写死名单（2026-09-24 用户指出后实测确认）：
#   多数任务：Facebook / TikTok / Instagram          （3 个）
#   少数任务：Facebook / TikTok / **YouTube** / Instagram（4 个，实测 `shortmax` 渠道）
#   同一批 10 个任务里，只有 2 个带 YouTube 标签。
#
# 原来这里写死 ("Facebook","TikTok","Instagram")，后果是：
#   **带 YouTube 标签的任务，发到 YouTube 时挂的是 Facebook 的渠道码**。
#   （更糟的是验证脚本 probe_platform_links.py 也写死了同一份名单，
#    而且要求祖先节点里同时出现这三个名字 —— 自我印证，永远查不出来。）
# 现在改成 `_tag_promo_tabs()` 按 DOM 结构**动态发现**，
# 这个常量只当「兜底/排序提示」，不再参与抓取循环。
PROMO_PLATFORM_TABS = ("Facebook", "TikTok", "YouTube", "Instagram")
PROMO_LINK_RE = r"https://abroad\.yd126\.com/ab_short/[\w/.\-]+"


def selected_marker(tabs: dict[str, str]) -> str:
    """找出「选中」状态用的那个 class。

    站点是 Next.js + 哈希类名（实测 `p1j5tpqt p1falf26`），类名会随构建变，
    写死必坏。但同一时刻**只有一个**标签带选中标记，
    所以「只出现在一个标签上、其它标签都没有」的那个 class 就是它。
    找不到（返回 ""）时调用方退化成「等固定时间」，不会崩。
    """
    cnt: dict[str, int] = {}
    for cls in tabs.values():
        for c in set((cls or "").split()):
            cnt[c] = cnt.get(c, 0) + 1
    ones = [c for c, n in cnt.items() if n == 1]
    return ones[0] if len(ones) == 1 else ""


def selected_tab(tabs: dict[str, str], marker: str) -> str:
    if not marker:
        return ""
    for name, cls in tabs.items():
        if marker in (cls or "").split():
            return name
    return ""


def _parse_promo_block(txt: str) -> tuple[str, str, str]:
    """纯函数：从 body 文本里抽 (短剧推广链接, APP推广链接, 推广文案)。

    抽出来便于无 Playwright 测试；`_read_promo_block()` 只是包一层 self._body_text()。
    ⚠️ 必须留在**模块级**（类外）。之前它被插在类体中间（0 缩进），直接把类体截断，
    后面所有方法都成了死代码 —— 2026-09-25 整轮 0 发布的根因。
    """
    LINK = PROMO_LINK_RE
    all_links = list(dict.fromkeys(re.findall(LINK, txt)))  # 去重且保序
    m_short = re.search(r"短剧推广链接\s*(" + LINK + ")", txt)
    m_app = re.search(r"APP推广链接\s*(" + LINK + ")", txt)
    link = m_short.group(1) if m_short else (all_links[0] if all_links else "")
    app = m_app.group(1) if m_app else (all_links[1] if len(all_links) > 1 else "")
    if app == link:
        app = ""

    text = ""
    # 用「复制」当结束锚 —— 推广文案后面紧跟一个复制按钮。
    # 以前用 (?:任务中心|$)，会一路吃到页面末尾，把按钮文字也带进去。
    m2 = re.search(r"推广文案\s*(.{20,900}?)(?:复制|任务中心|$)", txt)
    if m2:
        text = m2.group(1).strip()
    # 文案里没带链接的话，把短剧推广链接补进去 —— 分成全靠它。
    if text and link and link not in text:
        text = f"{text}\n\n👉 {link}"
    return link, app, text


class SourceError(RuntimeError):
    pass


# 源站语言筛选条上出现的全部语言（顺序 = 页面上从左到右，用于「取最先出现」）。
# ⚠️ 多字语言要排在它的短名前面（「西班牙语」在「英语」前？不 —— 二者不互相包含，
#    但「繁体中文/简体中文」含「中文」，所以长词优先是安全做法）。
KNOWN_LANGUAGES = (
    "简体中文", "繁体中文", "西班牙语", "葡萄牙语", "土耳其语", "意大利语",
    "阿拉伯语", "印度尼西亚语", "越南语", "波兰语", "日语", "法语", "英语",
    "葡语", "韩语", "泰语", "印尼语", "德语", "俄语",
)


class Yd126Client:
    def __init__(self, cfg, logger):
        self.cfg = cfg
        self.log = logger
        s = cfg.source
        self.base_url = s.get("base_url", "https://haiwai.yd126.com")
        self.home_url = s.get("home_url", f"{self.base_url}/h5/next/abroad/home")
        self.income_url = s.get("income_url", f"{self.base_url}/h5/next/abroad/income")
        self.session_dir = Path(cfg._root) / s.get("session_dir", "data/session")
        self.session_dir.mkdir(parents=True, exist_ok=True)
        self.timeout = int(s.get("timeout_ms", 60000))
        # ⚠️ 下载要**单独**用一个长超时。素材动辄 130~140MB，
        #    共用页面那个 60s 超时必超时（2026-09-24 实测：task363960 / task363961
        #    两个 138MB 的片子直接 `Timeout 60000ms exceeded`，白丢两条）。
        #    页面超时管的是「点一下等 DOM」，和「拉一个大文件」完全是两回事。
        self.download_timeout = int(s.get("download_timeout_ms", 900000))
        # ffmpeg 拉 HLS 流时要自己带 UA（Playwright 的 request 会自动带，
        # ffmpeg 不会），所以这里单独存一份。
        try:
            self.ua = str(cfg.browser_sessions.get("user_agent", "") or "")
        except Exception:  # noqa: BLE001
            self.ua = ""
        if not self.ua:
            self.ua = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                       "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
        self.headless = bool(s.get("browser_headless", False))
        self.interactive_login = bool(s.get("interactive_login", True))

        self.crawl_urls = s.get("crawl_urls") or [self.income_url, self.home_url]
        self.task_link_regex = re.compile(
            s.get("task_link_regex", r"/abroad/(task|home|income)"), re.I)
        # 站点是 SPA，任务卡片是 div+点击事件，没有 <a href>；
        # 只能靠点这个入口按钮跳 taskDetail。改版了就改这里。
        self.entry_text = s.get("entry_text", "去推广赚钱")
        # 详情页「剧集信息」那一排集号（1 2 3 …）。2026-10-12 实测结构：
        #   <div class="e15fqbuk"><div class="ed26evr ep3j9hb">1</div><div class="ed26evr">2</div>…</div>
        # 类名是哈希的、会随站点版本变，所以放配置 + 内置「数字条」自动发现兜底。
        self.episode_strip_selector = s.get("episode_strip_selector", ".e15fqbuk > *")
        # 英语筛选条的容器（首页语言 chip 的父容器）。实测 class="fnn0ew4"。
        self.lang_filter_selector = s.get("lang_filter_selector", "div.fnn0ew4 div")
        # 视频直链从网络请求里捞（播放器不用 <video src>）
        self.video_url_regex = re.compile(
            s.get("video_url_regex",
                  r"(\.(mp4|m3u8|mov|m4v)(\?|$)|video\.[a-z0-9.-]+\.(com|cn|net))"), re.I)
        self._net_videos: list[str] = []

        self.exe = self._resolve_browser(s.get("browser", "chromium"))
        self._pw = None
        self.ctx: BrowserContext | None = None
        self.page: Page | None = None
        self.snapshot_dir = Path(cfg._root) / "logs" / "snapshots"
        self.snapshot_dir.mkdir(parents=True, exist_ok=True)

    # ---------------- lifecycle ----------------
    @staticmethod
    def _resolve_browser(which: str) -> str | None:
        """返回浏览器可执行文件路径；None = 用 Playwright 自带的 Chromium。

        夸克是 Chromium 内核，Playwright 能通过 CDP 驱动它。
        注意：夸克正在运行时它的默认 profile 被占用，所以这里必须用独立的
        user_data_dir（见 session_dir），登录态保存在项目里而不是你日常那个夸克。
        """
        w = (which or "chromium").strip().lower()
        if w in ("chromium", "", "default"):
            return None
        if w == "quark":
            # 顶层 quark.exe 常是「启动器」（spawn 后自己退出），Playwright 需要真正的
            # 浏览器本体，所以优先取版本号目录里那个，并按版本号取最新的。
            roots = [Path(r"C:\Users\Administrator\AppData\Local\Programs\Quark"),
                     Path(r"C:\Program Files\Quark"),
                     Path(r"C:\Program Files (x86)\Quark")]
            found = []
            for root in roots:
                if not root.exists():
                    continue
                found += [p for p in root.glob("*/quark.exe") if p.parent.name[0].isdigit()]
                found += [p for p in root.glob("quark.exe")]
            if found:
                def key(p: Path):
                    parts = p.parent.name.split(".")
                    return tuple(int(x) for x in parts if x.isdigit()) or (0,)
                return str(sorted(found, key=key)[-1])
            return None
        return which if Path(which).exists() else None

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *exc):
        self.close()

    def start(self):
        self._pw = sync_playwright().start()
        launch = lambda exe: self._pw.chromium.launch_persistent_context(
            user_data_dir=str(self.session_dir),
            executable_path=exe,
            headless=self.headless,
            viewport={"width": 414, "height": 896},
            user_agent=("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
                        "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 "
                        "Mobile/15E148 Safari/604.1"),
            accept_downloads=True,
            args=["--disable-blink-features=AutomationControlled"],
        )
        try:
            self.ctx = launch(self.exe)
        except Exception as e:  # noqa: BLE001
            if self.exe is None:
                raise
            # 夸克/360/QQ浏览器等国产壳带反自动化保护，被 Playwright 接管时启动即崩。
            # 这种情况自动退回 Playwright 自带 Chromium，别让定时任务每天崩一次。
            self.log.warning("驱动 %s 失败（%s），自动回退到 Playwright 自带 Chromium。"
                             "国产浏览器多有反自动化保护，建议直接用 chromium。",
                             self.exe, type(e).__name__)
            self.exe = None
            self.ctx = launch(None)
        self.page = self.ctx.pages[0] if self.ctx.pages else self.ctx.new_page()
        self.page.set_default_timeout(self.timeout)
        self.page.on("request", self._on_request)
        self.log.info("浏览器已启动 (profile=%s)", self.session_dir)
        return self

    def close(self):
        try:
            if self.ctx:
                self.ctx.close()
        finally:
            if self._pw:
                self._pw.stop()

    # ---------------- login ----------------
    def _ticket(self) -> str:
        if not self.ctx:
            return ""
        for c in self.ctx.cookies():
            if c.get("name") == "abroad_ticket" and c.get("value"):
                return c["value"]
        return ""

    def is_logged_in(self) -> bool:
        return bool(self._ticket())

    def ensure_login(self, wait_minutes: int = 10) -> bool:
        """已登录直接返回 True。否则：
        1) 配置了账号密码 → 尝试表单登录；
        2) 否则打开可见浏览器等你手动登录（最多 wait_minutes 分钟）。
        """
        self.page.goto(self.home_url, wait_until="domcontentloaded")
        time.sleep(2)
        if self.is_logged_in():
            self.log.info("会话有效，已登录 ✅ (ticket=%s…)", self._ticket()[:12])
            return True

        import os
        user = os.getenv("YD126_USERNAME", "")
        pwd = os.getenv("YD126_PASSWORD", "")
        if user and pwd:
            self.log.info("尝试账号密码自动登录：%s", user)
            try:
                self._form_login(user, pwd)
            except Exception as e:  # noqa: BLE001
                self.log.warning("自动登录失败：%s", e)
            if self.is_logged_in():
                self.log.info("自动登录成功 ✅")
                self._persist_ticket()
                return True

        if not self.interactive_login or wait_minutes <= 0:
            # 无人值守场景：不阻塞等待，直接抛错交给 pipeline 走 inbox 兜底。
            raise SourceError(
                "未登录，且当前配置不等待人工登录。"
                "请先运行 `python login_once.py` 登录一次，"
                "或在 .env 配置 YD126_USERNAME / YD126_PASSWORD。"
            )

        self.log.warning("=" * 60)
        self.log.warning("需要人工登录：请在弹出的浏览器里完成登录（短信/验证码/扫码）")
        self.log.warning("登录成功后程序会自动继续 —— 期间【不要关闭浏览器窗口】，")
        self.log.warning("关掉就检测不到登录状态了。最多等待 %d 分钟。", wait_minutes)
        self.log.warning("=" * 60)
        # 只轮询 Cookie，绝不碰页面。
        # 之前这里每 5 秒 goto 一次首页「刷新状态」，结果把用户正在填的手机号/验证码
        # 连同登录弹窗一起冲掉了，根本登不进去。检测登录态读 ctx.cookies() 就够了，
        # 完全不需要导航。
        deadline = time.time() + wait_minutes * 60
        while time.time() < deadline:
            time.sleep(3)
            try:
                if self.is_logged_in():
                    self.log.info("人工登录成功 ✅")
                    self._persist_ticket()
                    return True
            except Exception as e:  # noqa: BLE001
                # 最常见：用户把浏览器窗口关了。别抛堆栈，说人话然后收工。
                self.log.error("浏览器窗口已关闭，停止等待登录（%s）", type(e).__name__)
                return False
        raise SourceError(f"等待人工登录超时（{wait_minutes} 分钟），本次跳过抓取。")

    def _form_login(self, user: str, pwd: str):
        p = self.page
        p.goto(f"{self.base_url}/h5/next/abroad/login", wait_until="domcontentloaded")
        for sel in ['input[type="tel"]', 'input[name="phone"]',
                    'input[placeholder*="手机"]', 'input[type="text"]']:
            if p.locator(sel).count():
                p.locator(sel).first.fill(user)
                break
        for sel in ['input[type="password"]', 'input[placeholder*="密码"]']:
            if p.locator(sel).count():
                p.locator(sel).first.fill(pwd)
                break
        for sel in ['button:has-text("登录")', 'button:has-text("登 录")',
                    '.login-btn', 'button[type="submit"]']:
            if p.locator(sel).count():
                p.locator(sel).first.click()
                break
        p.wait_for_timeout(3000)

    def _persist_ticket(self):
        try:
            (self.session_dir / ".ticket").write_text(self._ticket(), encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass

    def _snapshot(self, name: str):
        try:
            (self.snapshot_dir / f"{name}.html").write_text(
                self.page.content(), encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass

    # ---------------- scraping ----------------
    # ---------------- scraping ----------------
    def _on_request(self, req):
        """从网络请求里捞视频直链。

        这个站的播放器**不用** <video src>（走 MediaSource / 分段加载），
        所以只能监听请求。站点自己的「下载本集」是加载 ffmpeg.wasm 在浏览器里
        转码再导出 blob，非常慢；而我们拿到的签名直链就是完整 MP4，直接下就行。
        """
        u = req.url or ""
        if u.startswith(("data:", "blob:")):
            return
        if self.video_url_regex.search(u) and u not in self._net_videos:
            self._net_videos.append(u)

    def _wait_detail(self, timeout_sec: int = 20):
        """等 SPA 跳到 taskDetail，再等播放器把视频请求打出去。"""
        for _ in range(timeout_sec * 2):
            self.page.wait_for_timeout(500)
            if "taskDetail" in (self.page.url or ""):
                break
        self.page.wait_for_timeout(6000)

    def _wait_for_body_with_promo(self, timeout_ms: int = 15000) -> str:
        """等 body 文本里**真的出现**推广链接再返回。

        详情页 SPA 跳到 taskDetail 后，页面 chrome（剧名/链接/文案）是分批
        异步渲染的；旧代码直接读 `body.innerText` 经常拿到**还在渲染中**的
        panel，于是 `_read_promo_block()` 读不到链接 → `promo_link=""` →
        YouTube 回落空 → 白发。改这里就为了不靠后续「点标签重读」兜底。

        返回的是**已经看到链接那一刻**的 body 文本，后面所有 `_grab` /
        `_read_promo_block` 都基于这份文本来解析，最稳。
        """
        end = time.time() + timeout_ms / 1000
        txt = ""
        while time.time() < end:
            txt = self._body_text()
            if re.search(PROMO_LINK_RE, txt):
                return txt
            self.page.wait_for_timeout(400)
        return txt  # 超时也把最后那次的文本带回去，让后面的 warning 有信息

    def _extract_detail(self) -> dict:
        """从详情页提取：任务 id、剧名、视频直链、以及平台给的推广链接和文案。"""
        url = self.page.url
        m = re.search(r"[?&]id=(\d+)", url)
        task_id = m.group(1) if m else ""

        # 详情页没有 h1/h2，title 是站点名；剧名在 URL 参数里
        title = self._page_title()
        try:
            from urllib.parse import unquote, parse_qs, urlparse
            q = parse_qs(urlparse(url).query)
            if q.get("title"):
                title = unquote(q["title"][0]).strip()
            if not title and q.get("id"):
                title = f"task{q['id'][0]}"
        except Exception:  # noqa: BLE001
            pass
        if not title or title == "yd126-task":
            title = self._page_title()

        vids = [u for u in self._net_videos if not u.endswith(".wasm")]

        # ⚠️ 别再像以前那样「立刻读 body」—— SPA 跳到 taskDetail 后 chrome
        # 是分批渲染的，太早读经常拿到空 panel。`_wait_for_body_with_promo`
        # 会等 body 里**真的出现推广链接**再返回，下面所有解析都基于这份文本。
        txt = self._wait_for_body_with_promo()

        # ---- 剧名 ----
        # 详情页没有 h1/h2，document.title 是站点名（"王牌智媒 - 海外任务中心"），
        # 拿它当标题发出去既难看又没搜索价值。页面里有「中文剧名：xxx复制」这一行，
        # 那才是真正的剧名，优先用它。
        # 从列表页点进来时 URL 上带 title= 参数，那是最准的，优先度最高。
        drama_name = ""
        m_drama = re.search(r"中文剧名[：:]\s*(.+?)\s*复制", txt)
        if not m_drama:
            m_drama = re.search(r"中文剧名[：:]\s*(.+?)\s*(?:上线时间|剧方剧ID|剧情简介|$)", txt)
        if m_drama:
            drama_name = m_drama.group(1).strip()
        if not drama_name:
            # 兜底：剧名通常紧挨着 "|" 和 "NetShort" 出现
            m_drama = re.search(r"下载封面图\s*(.+?)\s*\|", txt)
            if m_drama:
                drama_name = m_drama.group(1).strip()
        # URL 上没带 title= 参数、或只拿到站点名时，用剧名顶上
        if drama_name and title in ("", "yd126-task", "王牌智媒 - 海外任务中心"):
            title = drama_name

        # ---- 其他元数据（进台账/报告，方便对账） ----
        def _grab(pat: str) -> str:
            m = re.search(pat, txt)
            return m.group(1).strip() if m else ""

        drama_id = _grab(r"剧方剧ID[：:]\s*(\d+)")
        online_at = _grab(r"上线时间[：:]\s*([\d\-: ]+)")
        language = _grab(r"上线时间[：:]\s*[\d\-: ]+?\s*([\u4e00-\u9fa5]{2,6})\s*剧情简介")
        # ⚠️ 上面那条正则经常抓空（老旁车里 11/65 条 language=""，但那批其实也是英语）。
        # 抓空会导致「只发英语」误杀正常素材，所以补一条兜底：在「剧情简介」之前的
        # 头部区域里找已知语言词，取最先出现的那个。
        if not language:
            head = txt.split("剧情简介")[0]
            for _lang in KNOWN_LANGUAGES:
                if _lang in head:
                    language = _lang
                    break

        # 详情页会给**两套**链接，用途不同，别混用：
        #   短剧推广链接 → 放视频评论区置顶（观众点这个进来才算你的）
        #   APP推广链接  → 放个人账号主页
        #
        # ⚠️ 而且每套链接**每个平台还不一样**，标签数量还**按任务变**：
        #    多数任务是 Facebook / TikTok / Instagram 三个；
        #    少数（实测 `shortmax` 渠道）是 Facebook / TikTok / **YouTube** / Instagram 四个。
        #    所以下面**遍历页面上真实发现的标签**，绝不遍历写死的名单
        #    （写死名单曾经漏掉 YouTube，导致发到 YouTube 挂的是 Facebook 的码）。
        #    实测同一个任务（The Hidden Queen）：
        #        Facebook  → M0umY6JlNW
        #        TikTok    → XTAtn8C6ZC     ← 发 TikTok 必须用这个
        #        Instagram → HwZXjrynpT
        #    另一任务（task345179）带 YouTube：
        #        Facebook  → FzsRsbthpA
        #        YouTube   → 5v0TxITeiE      ← 发 YouTube 必须用这个
        promo_link, app_link, promo_text = self._read_promo_block(txt)

        promo_links: dict[str, str] = {}
        promo_texts: dict[str, str] = {}
        tabs = self._tag_promo_tabs()
        if tabs:
            marker = selected_marker(tabs)
            default_tab = selected_tab(tabs, marker)
            # ⚠️ 以前这里有一段「默认链接读空了 → 点默认标签重读」的兜底；
            # 现在 `_wait_for_body_with_promo()` 在抓 body 时已经等到链接
            # 出现，**默认标签那一套能直接读到**，下面的 for 循环就是
            # 正常的「点每个标签、读链接」。
            # 万一仍然读不到，至少 warning 会写出来，台账里 `promo_link=""`
            # → no_promo_link 闸门会拦下，**不会白发**。
            if not promo_link:
                self.log.warning("     ⚠️ 默认推广链接读不到 —— 这条素材很可能挂不上链接")
            if default_tab:
                promo_links[default_tab.lower()] = promo_link
                promo_texts[default_tab.lower()] = promo_text
            self.log.info("     平台标签：%s（默认选中 %s）",
                          "/".join(tabs.keys()), default_tab or "未知")
            for label in tabs.keys():
                if label == default_tab:
                    continue
                if not self._click_promo_tab(label, marker):
                    self.log.warning("     ⚠️ 点不开 %s 标签，该平台只能退回默认链接", label)
                    continue
                b_link, _b_app, b_text = self._read_promo_block_settled(promo_link)
                if b_link:
                    promo_links[label.lower()] = b_link
                    self.log.info("     %s 专属链接：%s", label, b_link)
                else:
                    self.log.warning("     ⚠️ %s 标签下没读到链接", label)
                if b_text:
                    promo_texts[label.lower()] = b_text
            if default_tab:
                # 切回去，别把页面留在最后一个标签上（后面还要 go_back 回列表）
                self._click_promo_tab(default_tab, marker)
        else:
            self.log.warning("     ⚠️ 详情页没找到平台标签，只能用默认链接（可能是改版了）")

        return {
            "source_id": f"task{task_id}" if task_id else re.sub(r"\W+", "_", url)[-40:],
            "task_id": task_id,
            "title": title,
            "drama_name": drama_name,
            "drama_id": drama_id,
            "online_at": online_at,
            "language": language,
            "page_url": url,
            "video_url": vids[0] if vids else "",
            "all_video_urls": vids,
            "promo_link": promo_link,
            "app_promo_link": app_link,
            "promo_text": promo_text,
            "promo_links": promo_links,
            "promo_texts": promo_texts,
        }

    # ---------------- 推广平台标签 ----------------
    def _read_promo_block_settled(self, prev_link: str = "",
                                  timeout_ms: int = 10000) -> tuple[str, str, str]:
        """点完标签后读推广块，**等它真的换完**再返回。

        踩过的坑：点了 Instagram，选中标记立刻移过去了，但面板内容还在异步
        重渲染 —— 这时候去读，`短剧推广链接` 那一行是空的，于是 Instagram
        被判成「没读到链接」。所以不能读一次就信。

        判据：
          · 读到的链接 ≠ 上一个平台的链接 → 已经换过来了，直接用；
          · 读到的链接 == 上一个平台的链接 → 可能还是旧的，再等等；
            连续两次读到同一个值才认（两个平台共用同一个链接时靠这条收敛）。
        """
        end = time.time() + timeout_ms / 1000
        last = None
        while time.time() < end:
            link, app, text = self._read_promo_block()
            if link:
                if link != prev_link:
                    return link, app, text
                if last == link:
                    return link, app, text
                last = link
            self.page.wait_for_timeout(600)
        return self._read_promo_block()

    def _body_text(self) -> str:
        try:
            return re.sub(r"\s+", " ", self.page.evaluate("document.body.innerText") or "")
        except Exception:  # noqa: BLE001
            return ""

    def _read_promo_block(self, txt: str | None = None) -> tuple[str, str, str]:
        """读当前标签下的 (短剧推广链接, APP推广链接, 推广文案)。

        三个值都可能在切换标签后变；txt 传 None 表示现读页面。
        ⚠️ 缩进必须是 4 空格（类方法）—— 2026-09-25 它曾是 0 缩进的模块级函数，
        把类体提前闭合，导致 collect_materials/download 全变成死代码（见 README）。
        """
        if txt is None:
            txt = self._body_text()
        return _parse_promo_block(txt)

    def _tag_promo_tabs(self) -> dict[str, str]:
        """给那排平台标签打上 data-yd126-tab 标记，返回 {平台名: className}。

        ⚠️ **按结构动态发现，不预设任何平台名**（2026-09-24 的教训）：
        原来写死 ("Facebook","TikTok","Instagram") 并遍历这个名单，
        结果**漏了 YouTube** —— 而那批带 YouTube 标签的任务，
        发到 YouTube 时挂的就是 Facebook 的渠道码。
        更糟的是当时的验证脚本用同一份名单去「确认」，自我印证、永远发现不了。

        现在的判据：找那个容器，它的**直接子元素**里有 ≥2 个是
        「`img[alt]` + `span` 短文本」—— 那就是这排平台标签。
        （实测 DOM：`<div class=prguaqh><div><img alt="Facebook"><span>Facebook</span></div>…</div>`）

        打标记是为了后续点击/读选中状态时不再依赖哈希类名。
        """
        try:
            found = self.page.evaluate(
                """() => {
                    let best = null;
                    for (const c of document.querySelectorAll('div')) {
                        const kids = Array.from(c.children).filter(k => {
                            const img = k.querySelector(':scope > img[alt]');
                            const sp  = k.querySelector(':scope > span');
                            if (!img || !sp) return false;
                            const t = (sp.textContent || '').trim();
                            return t.length > 0 && t.length < 24;
                        });
                        if (kids.length >= 2 && (!best || kids.length > best.kids.length)) {
                            best = {node: c, kids: kids};
                        }
                    }
                    if (!best) return [];
                    return best.kids.map(k => {
                        const sp = k.querySelector(':scope > span');
                        const img = k.querySelector(':scope > img[alt]');
                        const name = (sp.textContent || '').trim()
                                     || (img.getAttribute('alt') || '');
                        k.setAttribute('data-yd126-tab', name);
                        return [name, k.className || ''];
                    });
                }"""
            )
        except Exception:  # noqa: BLE001
            return {}
        return {name: cls for name, cls in (found or []) if name}

    def _click_promo_tab(self, label: str, marker: str, timeout_ms: int = 8000) -> bool:
        """点平台标签，并确认「选中」真的移过去了。

        只点一下不算数 —— 必须看到 marker 这个 class 落到目标标签上，
        否则可能在面板重渲染之前就把上一个平台的链接读走了。
        """
        loc = self.page.locator(f'[data-yd126-tab="{label}"]')
        if not loc.count():
            return False
        try:
            loc.first.click(timeout=5000)
        except Exception as e:  # noqa: BLE001
            self.log.warning("     点 %s 标签失败：%s", label, type(e).__name__)
            return False

        if not marker:
            # 认不出选中标记时只能等，没有可靠的确认手段
            self.page.wait_for_timeout(2500)
            return True
        end = time.time() + timeout_ms / 1000
        while time.time() < end:
            try:
                cls = loc.first.get_attribute("class") or ""
            except Exception:  # noqa: BLE001
                return False
            if marker in cls.split():
                self.page.wait_for_timeout(1200)  # 等面板把链接换完
                return True
            self.page.wait_for_timeout(300)
        self.log.warning("     点了 %s 但选中状态没变（站点可能改版）", label)
        return False

    # ---------------- 语言筛选 / 剧集（2026-10-12 新增） ----------------
    def apply_english_filter(self) -> bool:
        """在首页语言筛选条上点「英语」（服务端过滤，最权威）。

        实测（2026-10-12）：语言 chip 的 class 是 `lgusfw7 n1ikwabn`，父容器
        `fnn0ew4`。⚠️ 绝不能用 `div.lgusfw7` + `.first` —— 第一个是「西班牙语」，
        点了会把整个列表切成西语（第一次探针就是这么翻车的）。
        所以：① 先在筛选容器里按文本找；② 找不到再全局精确文本兜底。
        """
        for sel in (f"{self.lang_filter_selector}:has-text('英语')",
                    f"{self.lang_filter_selector} >> text=英语"):
            try:
                loc = self.page.locator(sel)
                if loc.count():
                    loc.first.click(timeout=8000)
                    self.page.wait_for_timeout(4000)
                    self.log.info("  已切换语言筛选：英语 ✅")
                    return True
            except Exception:  # noqa: BLE001
                continue
        try:
            loc = self.page.get_by_text("英语", exact=True)
            if loc.count():
                loc.first.click(timeout=8000)
                self.page.wait_for_timeout(4000)
                self.log.info("  已切换语言筛选：英语（精确文本兜底）✅")
                return True
        except Exception:  # noqa: BLE001
            pass
        self.log.warning("  ⚠️ 没能点到「英语」筛选条 —— 只能在代码里按 language 字段过滤")
        return False

    # 首页任务卡片的 DOM（2026-10-12 实测）：
    #   <div class="h1aewz50">爆款</div>                ← 只有爆款卡才有这个徽标
    #   <div class="c12fbf70">分佣比例：50.4%</div>     ← 每张卡一个
    #   <div class="s1lohui7"><span class="l1i1veny">英语</span></div>
    #   <span class="t1asqnuw">中文剧名</span> / <span class="t1asqnuw">英文剧名</span>
    # 类名是哈希的，改版就得改这里；所以做成配置 + 结构兜底。
    CARDS_JS = r"""
    () => {
      const out = [];
      document.querySelectorAll('div.c12fbf70').forEach(el => {
        let root = el;
        for (let i = 0; i < 6 && root.parentElement; i++) {
          root = root.parentElement;
          if (root.querySelector && root.querySelector('.t1asqnuw')) break;
        }
        const titles = Array.from(root.querySelectorAll('span.t1asqnuw'))
          .map(s => (s.innerText || '').trim()).filter(Boolean);
        const langs = Array.from(root.querySelectorAll('.s1lohui7 span'))
          .map(s => (s.innerText || '').trim()).filter(Boolean);
        out.push({
          titles: titles,
          language: langs[0] || '',
          hit: !!root.querySelector('.h1aewz50'),
          ratio: (el.innerText || '').replace('分佣比例：', '').trim(),
        });
      });
      return out;
    }
    """

    def scan_home_cards(self, english_only: bool = False) -> list[dict]:
        """**只读**扫首页任务卡片：剧名 / 语言 / 是否「爆款」。不点进详情、不下载。

        给 analyze_views.py 用：源站的「爆款」是平台自己给的流行度信号，
        和我们频道的真实播放量合起来决定「哪些剧要发全部免费集」。
        """
        self.page.goto(self.home_url, wait_until="networkidle")
        self.page.wait_for_timeout(3500)
        if english_only:
            self.apply_english_filter()
        out: list[dict] = []
        seen: set[str] = set()
        for _ in range(6):                      # 边滚边累积（列表是懒加载的）
            try:
                for c in self.page.evaluate(self.CARDS_JS) or []:
                    t = (c.get("titles") or [""])[0] or ""
                    key = (t, c.get("language") or "")
                    if t and key not in seen:
                        seen.add(key)
                        out.append(c)
            except Exception:  # noqa: BLE001
                break
            self.page.mouse.wheel(0, 1800)
            self.page.wait_for_timeout(1500)
        return out

    def _episode_strip(self):
        """返回详情页那排集号的 locator（0 个 = 这部剧没有多集）。

        站点类名是哈希的，改版就会失效 —— 所以除了配置里的选择器，
        再加一条「找出子元素全是 1..N 数字的容器」的结构化自动发现。
        """
        try:
            loc = self.page.locator(self.episode_strip_selector)
            if loc.count() >= 2:
                return loc
        except Exception:  # noqa: BLE001
            pass
        # 兜底：找出「子元素全是 1..N 连续数字」的容器，打上标记再用。
        try:
            ok = self.page.evaluate(r"""
            () => {
              const old = document.querySelector('.yd126-eps-auto');
              if (old) old.classList.remove('yd126-eps-auto');
              const cands = [];
              document.querySelectorAll('div').forEach(el => {
                const kids = Array.from(el.children);
                if (kids.length < 2 || kids.length > 300) return;
                const txts = kids.map(k => (k.innerText || '').trim());
                const nums = txts.filter(x => /^\d{1,3}$/.test(x));
                if (nums.length === kids.length) cands.push(el);
              });
              if (!cands.length) return false;
              cands[cands.length - 1].classList.add('yd126-eps-auto');
              return true;
            }
            """)
            if ok:
                return self.page.locator("div.yd126-eps-auto > *")
        except Exception:  # noqa: BLE001
            pass
        return self.page.locator("__yd126_none__")

    def episode_count(self) -> int:
        """当前详情页一共有多少集（>=1）。"""
        try:
            n = self._episode_strip().count()
            return max(1, int(n))
        except Exception:  # noqa: BLE001
            return 1

    def _current_video_url(self) -> str:
        """当前播放器上的视频地址。

        ⚠️ 用 `<video src>` / `<source src>` 而不是只靠网络嗅探：
        实测（2026-10-12 probe3）点第 N 集后 video.src 会立刻换成新地址，
        比等网络请求更稳、也更快。
        """
        try:
            urls = self.page.eval_on_selector_all(
                "video,source",
                "els => els.flatMap(e => [e.currentSrc, e.getAttribute('src')]).filter(Boolean)")
            for u in urls:
                if u and not u.endswith(".wasm"):
                    return u
        except Exception:  # noqa: BLE001
            pass
        vids = [u for u in self._net_videos if not u.endswith(".wasm")]
        return vids[0] if vids else ""

    def collect_episodes(self, max_eps: int = 0) -> list[dict]:
        """在当前详情页上逐集点开、抓每集的视频直链。

        返回 [{"episode": 1, "video_url": "..."} ...]（按集号升序）。
        max_eps=0 表示不限（全部免费集）。

        实测（2026-10-12）：点第 N 个集号 → 播放器地址换成
        `.../20260924XXX_N.mp4`（后缀 `_N` 就是集号），每集地址都不一样，
        **不能靠字符串替换**，必须逐集点。
        """
        out: list[dict] = []
        cur = self._current_video_url()
        if cur:
            out.append({"episode": 1, "video_url": cur})
        strip = self._episode_strip()
        try:
            n = strip.count()
        except Exception:  # noqa: BLE001
            n = 0
        if n <= 1:
            return out
        if max_eps and len(out) >= max_eps:
            return out
        self.log.info("     这部剧有 %d 集，逐集抓直链…", n)
        for i in range(1, n):
            if max_eps and len(out) >= max_eps:
                break
            try:
                strip.nth(i).click(timeout=8000)
            except Exception as e:  # noqa: BLE001
                self.log.warning("     第 %d 集点不开（%s），跳过", i + 1, type(e).__name__)
                continue
            url = ""
            for _ in range(20):          # 最多等 10s 让播放器换地址
                self.page.wait_for_timeout(500)
                url = self._current_video_url()
                if url and url != cur:
                    break
            if not url or url == cur:
                self.log.warning("     第 %d 集没拿到新地址，跳过", i + 1)
                continue
            cur = url
            out.append({"episode": i + 1, "video_url": url})
            self.log.info("     第 %d 集 ✅ %s", i + 1, url.rsplit("/", 1)[-1][:60])
        return out

    def collect_materials(self, limit: int = 10,
                          english_only: bool = False,
                          episode_picker=None) -> list[dict]:
        """任务中心 → 逐个点「去推广赚钱」进详情 → 抓签名视频直链 + 推广链接/文案。

        注意：站点是纯 SPA，任务卡片是 div + 点击事件，**没有任何 <a href>**，
        早期版本靠找链接必然抓到 0 个。只能靠点按钮跳 taskDetail。
        """
        found: list[dict] = []
        self.page.goto(self.home_url, wait_until="networkidle")
        self.page.wait_for_timeout(3000)
        if english_only:
            self.apply_english_filter()
        self._snapshot("home")

        n = self.page.locator(f"text={self.entry_text}").count()
        self.log.info("任务卡片：%d 个（入口「%s」）", n, self.entry_text)
        if n == 0:
            self._snapshot("no_entry_button")
            self.log.warning("没找到入口按钮「%s」，页面结构可能变了", self.entry_text)
            return found

        idx = 0
        dramas = 0     # ⚠️ limit 现在数的是**几部剧**（一部热门剧可能产出多集）
        while dramas < limit and idx < n:
            # 回到列表页，保证按钮索引对得上。
            # 注意：只有真的停在详情页才回退 —— 第一轮人还在列表页，
            # 无条件 go_back() 会直接跳到登录前那一页，导致后面 count()==0 直接退出。
            if "taskDetail" in (self.page.url or ""):
                try:
                    self.page.go_back()
                    self.page.wait_for_timeout(2500)
                except Exception:  # noqa: BLE001
                    pass
                if "taskDetail" in (self.page.url or ""):
                    try:
                        self.page.goto(self.home_url, wait_until="networkidle")
                        self.page.wait_for_timeout(2500)
                    except Exception:  # noqa: BLE001
                        pass

            btns = self.page.locator(f"text={self.entry_text}")
            if idx >= btns.count():
                break
            self.log.info("  打开第 %d 个任务…", idx + 1)
            try:
                self._net_videos.clear()
                btns.nth(idx).click()
                self._wait_detail()
            except Exception as e:  # noqa: BLE001
                self.log.warning("  第 %d 个打不开：%s", idx + 1, e)
                idx += 1
                continue

            item = self._extract_detail()
            if not item.get("video_url"):
                self._snapshot(f"no_video_{idx + 1}")
                self.log.warning("  第 %d 个没拿到视频直链", idx + 1)
                idx += 1
                continue

            # 语言二次过滤：源站筛选条已经过滤过一轮，这里再按 language 字段拦一道。
            # ⚠️ 字段为空时**放行** —— 老旁车实测有 11/65 条抓不到语言，但那批也是英语；
            #    拦掉会把正常素材误杀（源站筛选条才是权威判据）。
            if english_only and not self._language_ok(item):
                self.log.info("  跳过《%s》：language=%r 不是英语", item.get("title"),
                              item.get("language"))
                idx += 1
                continue

            # 这部剧要抓几集：热门剧抓全部免费集，其余只抓第 1 集。
            want = 1
            if episode_picker:
                try:
                    # ⚠️ 不能写 `int(episode_picker(item) or 1)`：
                    #    返回 0 表示「全部免费集」，被 `or` 吃掉就变成 1 集。
                    #    2026-10-25 实测踩过：配了 non_hot_episodes: 0 却只抓第 1 集。
                    _want = episode_picker(item)
                    want = 1 if _want is None else int(_want)
                except Exception as e:  # noqa: BLE001
                    self.log.warning("     episode_picker 出错（%s），按 1 集处理",
                                     type(e).__name__)
                    want = 1
            total = self.episode_count()
            item["episode_count"] = total
            if want != 1 and total > 1:
                eps = self.collect_episodes(max_eps=want)
            else:
                eps = [{"episode": 1, "video_url": item["video_url"]}]

            link = item.get("promo_link") or ""
            if not link:
                self.log.warning("     ⚠️ 这个任务页面上没解析到推广链接，"
                                 "发出去的内容里会没有你的链接（分成无法归因）")
            per = item.get("promo_links") or {}
            if per:
                self.log.info("     分平台链接：%s",
                              " | ".join(f"{k}={v.rsplit('/', 1)[-1]}" for k, v in per.items()))

            base_id, base_title = item["source_id"], item["title"]
            all_urls = [e["video_url"] for e in eps]
            for e in eps:
                ep_no = int(e["episode"])
                m = dict(item)
                m["episode"] = ep_no
                m["video_url"] = e["video_url"]
                m["all_video_urls"] = all_urls
                if ep_no > 1:
                    # 第 2 集起必须换 uid/标题，否则 uid 去重会把同剧各集当成同一条。
                    m["source_id"] = f"{base_id}#ep{ep_no}"
                    m["title"] = f"{base_title} EP{ep_no}"
                found.append(m)
                self.log.info("  ✅ %s（第 %d/%d 集）| %s", m["title"][:38], ep_no, total,
                              m["video_url"][:60])
            dramas += 1
            idx += 1

        return found

    @staticmethod
    def _language_ok(item: dict) -> bool:
        """英语-only 的二次判据：抓不到语言就放行，抓到且不是英语才拦。"""
        lang = (item.get("language") or "").strip()
        if not lang:
            return True
        return lang in ("英语", "English", "EN", "en")

    def _page_title(self) -> str:
        for js in ["document.querySelector('h1')?.innerText",
                   "document.querySelector('h2')?.innerText",
                   "document.title"]:
            try:
                v = self.page.evaluate(js)
                if v and v.strip() and v.strip() != "暂无数据":
                    return v.strip()[:120]
            except Exception:  # noqa: BLE001
                continue
        return "yd126-task"

    def download(self, video_url: str, dest: Path, referer: str = "") -> Path:
        """用浏览器上下文发请求（自带 Cookie/UA/防盗链头），流式落盘。

        ⚠️ HLS（.m3u8）**不能**直接 GET：拿到的只是播放列表（2~3KB 文本），
        而且体积检查也过得去，于是被当成「已下载」存下来，再被最小体积策略
        静默跳过 —— 这类素材**永远发不出去**，日志上只看到一句「跳过过小文件」。
        （实测：task342543 / task294060 就是这么丢的。）
        所以 HLS 一律交给 ffmpeg 拉流。
        """
        dest.parent.mkdir(parents=True, exist_ok=True)
        headers = {
            "Referer": referer or self.base_url,
            "Accept": "*/*",
            "Range": "bytes=0-",
        }
        if ".m3u8" in video_url.lower():
            return self._download_hls(video_url, dest, referer)

        # 2026-11-11：源站开始给 15Mbps 级高码率直链（单条 300MB+）。
        # 原来走 ctx.request.get().body() 把整段二进制塞进内存、再经
        # Playwright 驱动管道回传，实测一条 324MB 下了 27 分钟，第二条
        # 直接把 node 驱动压崩（"Connection closed while reading from the
        # driver"），整轮 0 产出。改成 ffmpeg 流式直写磁盘：同一条直链
        # 实测约 2MB/s（8 秒 16MB），也不占 python 内存。
        # 失败时仍回退到原来的浏览器请求，保证兼容性。
        ff = shutil.which("ffmpeg")
        if ff:
            try:
                return self._download_stream(ff, video_url, dest, referer)
            except Exception as e:  # noqa: BLE001
                self.log.warning("  流式下载失败（%s: %s），回退浏览器请求",
                                 type(e).__name__, str(e)[:120])

        resp = None
        last_err: Exception | None = None
        # 大文件偶发超时/断流，重试几次；每次都用下载专用的长超时。
        for attempt in range(1, 4):
            try:
                resp = self.ctx.request.get(video_url, headers=headers,
                                            timeout=self.download_timeout)
                break
            except Exception as e:  # noqa: BLE001
                last_err = e
                self.log.warning("  下载第 %d 次失败（%s），重试……",
                                 attempt, type(e).__name__)
                self.page.wait_for_timeout(3000)
        if resp is None:
            raise SourceError(
                f"下载失败（重试 3 次仍失败，超时设 {self.download_timeout/1000:.0f}s）："
                f"{type(last_err).__name__}: {last_err}") from last_err
        if resp.status >= 400:
            raise SourceError(f"下载失败 HTTP {resp.status}：{video_url}")
        data = resp.body()
        # 有些 HLS 地址不带 .m3u8 后缀，靠内容认出来
        if data[:7] == b"#EXTM3U":
            self.log.info("  识别为 HLS 播放列表，改用 ffmpeg 拉流：%s", dest.name)
            return self._download_hls(video_url, dest, referer)
        if len(data) < 1024:
            raise SourceError(f"疑似空文件（{len(data)}B）：{video_url}")
        dest.write_bytes(data)
        self.log.info("  已下载 %s (%.1f MB)", dest.name, len(data) / 1e6)
        return dest

    def _download_stream(self, ff: str, url: str, dest: Path,
                         referer: str) -> Path:
        """ffmpeg 流式拉直链 mp4：不整段读进内存，绕开 Playwright 驱动管道。

        写临时 .part.mp4 再原子替换，避免中途被杀留下半截文件被误当成
        「已下载」。签名直链带 auth_key，实测只需 Referer/UA 即可过防盗链，
        Cookie 一并带上更稳妥。
        """
        cookie = "; ".join(f"{c['name']}={c['value']}"
                           for c in (self.ctx.cookies() or []))
        hdr = [f"Referer: {referer or self.base_url}", f"User-Agent: {self.ua}"]
        if cookie:
            hdr.append(f"Cookie: {cookie}")
        headers_arg = "\r\n".join(hdr) + "\r\n"
        tmp = dest.with_name(dest.stem + ".part.mp4")
        tmp.unlink(missing_ok=True)
        try:
            r = subprocess.run(
                [ff, "-y", "-loglevel", "error", "-headers", headers_arg,
                 "-i", url, "-c", "copy", "-movflags", "+faststart", str(tmp)],
                capture_output=True, text=True, timeout=1800)
        except subprocess.TimeoutExpired:
            tmp.unlink(missing_ok=True)
            raise SourceError("流式下载超时（30 分钟）") from None
        if r.returncode != 0 or not tmp.exists() or tmp.stat().st_size < 10240:
            tail = (r.stderr or "").strip()[-200:]
            tmp.unlink(missing_ok=True)
            raise SourceError(f"ffmpeg 拉流失败：{tail or '产物过小'}")
        tmp.replace(dest)
        self.log.info("  已下载(流式) %s (%.1f MB)", dest.name,
                      dest.stat().st_size / 1e6)
        return dest

    def _download_hls(self, url: str, dest: Path, referer: str) -> Path:
        """用 ffmpeg 把 HLS 流拉成 mp4（带 Referer/Cookie/UA 过防盗链）。"""
        ff = shutil.which("ffmpeg")
        if not ff:
            raise SourceError("该素材是 HLS(.m3u8)，需要 ffmpeg 拉流，但 PATH 里没有 ffmpeg")
        cookie = "; ".join(f"{c['name']}={c['value']}"
                           for c in (self.ctx.cookies() or []))
        hdr = [f"Referer: {referer or self.base_url}", f"User-Agent: {self.ua}"]
        if cookie:
            hdr.append(f"Cookie: {cookie}")
        headers_arg = "\r\n".join(hdr) + "\r\n"

        self.log.info("  HLS 拉流：%s", url[:95])
        r = subprocess.run(
            [ff, "-y", "-loglevel", "error", "-headers", headers_arg,
             "-i", url, "-c", "copy", "-bsf:a", "aac_adtstoasc", str(dest)],
            capture_output=True, text=True, timeout=1800)
        ok = r.returncode == 0 and dest.exists() and dest.stat().st_size >= 10240
        if not ok:
            # 流里编码和 mp4 不兼容时 -c copy 会失败，退回重编码
            self.log.warning("  HLS -c copy 没成（或产出过小），改用重编码重试")
            r2 = subprocess.run(
                [ff, "-y", "-loglevel", "error", "-headers", headers_arg,
                 "-i", url, "-c:v", "libx264", "-preset", "veryfast",
                 "-c:a", "aac", str(dest)],
                capture_output=True, text=True, timeout=3600)
            if r2.returncode != 0 or not dest.exists() or dest.stat().st_size < 10240:
                tail = (r2.stderr or r.stderr or "").strip()[-300:]
                raise SourceError(f"HLS 下载失败：{tail or '未知错误'}")
        self.log.info("  已下载(HLS) %s (%.1f MB)", dest.name, dest.stat().st_size / 1e6)
        return dest
