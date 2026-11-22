# yd126-social-poster

> 每天自动从 **王牌智媒 / yd126 海外任务中心**（`haiwai.yd126.com/h5/next/abroad/income`）
> 拉取可推广视频素材，去重后发布到 **TikTok / YouTube / Facebook / Instagram**，赚推广分成。

---

## 0. 两种发布模式，先选一个（重要）

`config.yaml` 里的 `publish.mode` 决定走哪条路。**当前默认是 `browser`。**

| | `browser`（默认） | `api` |
|---|---|---|
| 要不要开发者后台 | **完全不用** | 要去 Google Cloud / Meta / TikTok 建应用 |
| 要不要申请审核 | 不用 | TikTok 要（未过审只能发沙箱） |
| 你要做什么 | 浏览器登录一次各平台 | 建应用 + 跑 `auth_setup.py` |
| 稳定性 | 平台改版要调选择器 | 稳定，官方接口 |
| 速度 | 慢（走网页 UI） | 快 |
| 覆盖平台 | YouTube、TikTok | 四家全支持 |

**不想碰开发者后台就用 `browser`**：
```bash
python login_platforms.py        # 弹浏览器，登录 YouTube / TikTok，各一次
python run_daily.py --dry-run    # 演练
# 然后把 run.dry_run 改成 false
```
Facebook / Instagram 在 browser 模式下仍需 Graph API 凭据（跑 `auth_setup.py facebook`）。

**要长期稳定跑就切 `api`**：把 `publish.mode` 改成 `api`，然后跑 `python auth_setup.py`。

---

## 0.1 分成靠推广链接 —— 最容易踩、代价最大的坑

平台的结算逻辑是：**观众从「你的推广链接」点进 APP，才算你的观众，才计你的分成。**
视频发出去但没有链接 = 白干活。所以整条流水线有一条硬性保证：

> **只要素材带推广链接，最终发出去的标题/描述里就一定含那条链接。**

平台详情页给了**两个**链接，用途不同，别混用：

| 链接 | 用途（平台原话） |
|---|---|
| **短剧推广链接** `…/ab_short/netshort/xxx` | 放**视频评论区置顶**，点击打开 APP 对应短剧 |
| **APP 推广链接** `…/ab_short/netshort/yyy` | 放**个人账号主页**，点击打开 APP |

### ⚠️⚠️ 链接还**分平台**，而且每个平台一个码（2026-09-24）

详情页底部有一排平台标签，默认选中 Facebook。
**点不同标签，「短剧推广链接」会换成该平台专属的渠道码** —— 同一个剧的码完全不同：

| 平台 | 短剧推广链接 | APP 推广链接 |
|---|---|---|
| Facebook（默认） | `…/netshort/M0umY6JlNW` | `…/netshort/lWD7WtuWlq` |
| **TikTok** | `…/netshort/XTAtn8C6ZC` | `…/netshort/fHIXywR8Xh` |
| Instagram | `…/netshort/HwZXjrynpT` | `…/netshort/GMLx7KWgko` |

推广文案也跟着换（里面的链接同步替换）。

#### ⚠️⚠️⚠️ 而且标签**是按任务变的**，绝不能写死平台名单

这是上面那条的加强版，也是**真正害我们发错码的那个坑**：

| 标签组合 | 说明 |
|---|---|
| `Facebook / TikTok / Instagram` | **多数任务**（7 条已发素材里 5 条是这种） |
| `Facebook / TikTok / **YouTube** / Instagram` | **少数任务**（已发素材里 `task345179`、`task363551`） |

同一个剧两个码（`task345179`）：Facebook `…/shortmax/FzsRsbthpA`
vs **YouTube `…/shortmax/5v0TxITeiE`** —— 完全不同。

抓取器原来写死 `PROMO_PLATFORM_TABS = ("Facebook","TikTok","Instagram")`，
于是**带 YouTube 标签的任务，发到 YouTube 时挂的是 Facebook 的码**。

> **方法论教训（比这个 bug 本身更重要）：**
> 当初的验证脚本 `probe_platform_links.py` 也写死了同一份名单，
> 而且 `find_tab()` 要求祖先节点里**同时出现这三个名字**才认 ——
> 结构上不可能发现 YouTube，还「证明」了它不存在。
> 旁车「只有三个键」也只是同一个 bug 的产物，不是独立证据。
> **用写死的名单去验证「名单全不全」，是自我印证，永远查不出来。**

现在 `_tag_promo_tabs()` 按 DOM 结构**动态发现**标签，不预设任何平台名：
找那个容器 —— 它的**直接子元素**里有 ≥2 个是「`img[alt]` + `span` 短文本」。
命中后给每个标签打上 `data-yd126-tab="<平台名>"`，按名字点击。
`_extract_detail()` 遍历**发现的**标签（`for label in tabs.keys()`），抓全存进旁车：

```json
"promo_links":  {"facebook": "…/M0umY6JlNW", "tiktok": "…/XTAtn8C6ZC",
                 "instagram": "…/HwZXjrynpT", "youtube": "…/5v0TxITeiE"},
"promo_texts":  {"tiktok": "Watch 👉…/XTAtn8C6ZC 🌟 …", "youtube": "…"}
```

`build_text(video, cfg, platform)` 按发布器名字挑对应那套；
**youtube 有专属码就用专属码，该任务没有 YouTube 标签才回落默认那套**（`source_url`）。

查某个任务的标签组合：`python probe_tabs_by_task.py 345179 363551`
读某任务的 YouTube 专属码：`python probe_youtube_tab.py 345179`

实现上两个坑（都写进代码注释和回归测试了）：

1. **类名是哈希的**（实测 `p1j5tpqt p1falf26`），随站点构建变，写死必坏。
   定位靠文字，选中状态靠「只出现在一个标签上、别的标签都没有」的那个 class
   （`selected_marker()` 运行时发现）。
2. **点了标签不等于内容换完了**：选中标记立刻移过去，但面板还在异步重渲染，
   这时去读「短剧推广链接」那一行是空的（实测 Instagram 就是这样被判成"没读到"）。
   `_read_promo_block_settled()` 会等到读到的链接**不等于上一个平台的**才返回。

还有一条：某平台有专属链接、但**没有**专属文案时，不能直接拿默认文案当正文 ——
那段文案里嵌的是别的平台的链接，会让这条内容同时挂两个码。
`pick_promo()` 会把正文里的 `ab_short` 链接统一换成该平台的。

### ⚠️ 台账去重是「素材级」的 —— 某平台失败后不会被自动重试

`is_new()` 和 `collect_from_source()` 只按 `uid` / `file_hash` 判断「这个素材发过没有」，
**不看平台**。所以：

> 素材 A 在 YouTube 成功、TikTok 失败（比如当时 TikTok 没登录）→
> 下一轮 `run_daily.py` 连素材 A 都不会放进待办队列 → **TikTok 永远不会被重试**。

`tests/test_pipeline.py` 的用例 [6] 只验证了「失败不会被写成 success」，
没覆盖「采集阶段就把整条素材挡掉」这一层，所以一直没暴露。

补发用这个（只发指定平台，成功会正常写台账，之后 `run_daily.py` 不会重发）：

```bash
python publish_pending.py tiktok             # 补发所有 TikTok 还没成功的素材
python publish_pending.py tiktok --dry-run   # 先看会发哪几条、用哪个链接
python publish_pending.py tiktok --limit 3
```

### 链接是怎么保住的：同名 `.json` 旁车

素材有两条入口：`data/downloads/`（抓取）和 `data/inbox/`（手工兜底）。
如果只把 mp4 落盘，元数据（剧名、链接、推广文案）在跨目录搬运时就丢了 ——
早期版本就是这样，结果发出去的视频只有 `task331672` 这种文件名当标题，**没有链接**。

现在**下载时就把元数据写成同名 `.json` 落在视频旁边**：

```
data/downloads/task331672.mp4        ← 视频
data/downloads/task331672.mp4.json   ← 旁车：剧名 + 短剧推广链接 + APP链接 + 推广文案
```

预处理改名（`task331672.mp4` → `The_Hidden_Queen…_norm.mp4`）和归档搬运时，
旁车都会跟着走。两条通道都能读回来。

### 发布前必做：验一下链接在不在

```bash
python check_promo.py
```

它会逐条打印**真正会被上传的标题和描述**，并标出有没有链接：

```
▸ task331672.mp4
  旁车元数据 : 有
  剧名       : The Hidden Queen: My Husband's Mistress Ruined My Empire
  默认推广链接: https://abroad.yd126.com/ab_short/netshort/<YOUR_CODE>
  分平台链接 :
      facebook   https://abroad.yd126.com/ab_short/netshort/<YOUR_CODE>
      tiktok     https://abroad.yd126.com/ab_short/netshort/<YOUR_CODE>
      instagram  https://abroad.yd126.com/ab_short/netshort/<YOUR_CODE>
  ── youtube ──
     最终标题 : The Hidden Queen: … #shorts
     用到的链接: https://abroad.yd126.com/ab_short/netshort/<YOUR_CODE>
     含我的链接: ✅ 是
  ── tiktok ──
     用到的链接: https://abroad.yd126.com/ab_short/netshort/<YOUR_CODE>
     含我的链接: ✅ 是
```

它会**按平台各渲染一遍** —— 只检查默认那套会漏掉「TikTok 用了 Facebook 的码」这种错。

有素材报 ❌ 时，跑 `python backfill_meta.py` 直接去平台任务页把链接抓回来补上：

```bash
python backfill_meta.py                 # 自动扫描缺旁车的素材
python backfill_meta.py 331672 342475   # 只补指定任务号
python backfill_meta.py --force 331672  # 已有旁车也重抓
python backfill_meta.py --forget 331672 # 顺手清台账，让它能被重新发布
```

> 平台自己的建议是把链接放**评论区置顶**。`browser` 模式目前只填标题/描述，
> 自动置顶评论还没做 —— 发布后手动去置顶一下，归因更稳。

---

## 0.5 先说结论（重要）

这套东西分两段，**第一段今天就能跑，第二段要你先花 1–2 小时配凭据**：

| 环节 | 状态 | 你需要做什么 |
|---|---|---|
| 源站登录 + 素材抓取 + 下载 | 代码已就绪 | 跑一次 `python login_once.py` 手动登录 |
| 四平台自动发布 | 代码已就绪 | 去各开放平台申请 API 凭据，填进 `.env` |

**为什么抓取必须用浏览器、不能直连接口？**
`api.yd126.com` 的响应体是 **WASM 加密**的（`{"code":200,"data":"<AES 密文>"}`，
前端靠 `wasm_crypto_bg.wasm` 解密）。逆向成本极高且随时可能变，
所以本项目用 **Playwright 驱动真实页面**，读页面自己解密后渲染出来的 DOM，
加密一变也不影响。

已逆向确认的后台接口（仅供调试参考）：
```
GET /merchant/web/abroad/task_list      # 任务列表
GET /merchant/web/abroad/task_category
GET /merchant/abroad/task_detail
GET /merchant/abroad/chapter_material   # 素材
GET /merchant/user/info
鉴权：Cookie abroad_ticket → 请求头 ticket      Base: https://api.yd126.com
```

---

## 1. 安装

```bash
pip install -r requirements.txt
playwright install chromium          # 必须，抓取要用
cp .env.example .env                 # 然后填写凭据
```

## 2. 三步启动

```bash
# ① 自检：看缺什么
python preflight.py

# ② 拿四平台凭据（弹浏览器授权，令牌自动写进 .env，不用手抄）
python auth_setup.py            # 全部
python auth_setup.py youtube    # 或只配某一家

# ③ 登录源站一次（弹出浏览器，扫码/短信登录，会话存进 data/session 永久复用）
python login_once.py

# ④ 先演练（不真传），确认抓到的素材和文案没问题
python check_promo.py            # 确认每条都带推广链接
python run_daily.py --dry-run    # 演练：不写台账、不归档，可以反复跑

# ⑤ 正式开跑
#    把 config.yaml 里 run.dry_run 改成 false
python run_daily.py
```

> **演练是安全的。** `--dry-run` 完全不写台账、不归档，
> 不会把素材标成「已发布」导致真实那一轮全部跳过。

> **还没登录就跑 `run_daily.py` 会怎样？**
> 由 `config.yaml` 的 `source.login_wait_minutes` 决定：
> `0`（默认，定时任务用）= 不等，直接跳过抓取转 inbox 兜底，全程几秒；
> `10` = 弹出浏览器等你在里面登录，最多 10 分钟。
> `login_once.py` 固定等 15 分钟，不受此项影响。

## 3. 目录结构

```
yd126-social-poster/
├── config.yaml            # 主配置（开关、模板、限流）
├── .env                   # 凭据（自己建，别提交）
├── run_daily.py           # 每日入口
├── login_once.py          # 手动登录一次，存源站会话
├── login_platforms.py     # 手动登录一次，存 YouTube/TikTok 网页会话（browser 模式用）
├── auth_setup.py          # 四平台凭据向导（本地回调，令牌自动写 .env）
├── check_promo.py         # 发布前自检：打印真正会发出去的文案，确认含推广链接
├── backfill_meta.py       # 给缺元数据的老素材补剧名/推广链接（写同名 .json 旁车）
├── cleanup_drafts.py      # 清理上传失败在频道里留下的卡住草稿（只碰 task* 的）
├── preflight.py           # 环境自检
├── fetch_now.py           # 手动抓一批下来看看（不发布）
├── probe_task.py          # 诊断：打印任务详情页结构
├── probe_studio.py        # 诊断：列出频道视频（标题+ID）
├── probe_upload.py        # 诊断：观察上传对话框结构（不发布）
├── tests/
│   └── test_pipeline.py   # 回归测试：台账/去重/旁车/失败可重试（python 直接跑）
├── src/
│   ├── config.py          # 配置加载
│   ├── state.py           # SQLite 去重 + 发布台账
│   ├── yd126.py           # 源站采集器（Playwright）
│   ├── sidecar.py         # 旁车元数据：剧名/推广链接/文案的落盘与读取
│   ├── preprocess.py      # ffmpeg 预处理（竖版归一化/封面/片头片尾）
│   ├── tokens.py          # 令牌缓存（TikTok 自动续期）
│   └── publishers/
│       └── web.py         # 浏览器会话发布（browser 模式，免开发者后台）
│   ├── model.py
│   ├── pipeline.py        # 流水线编排 + 并发锁 + 报告
│   └── publishers/
│       ├── base.py        # 文案渲染 / 通用校验 / 推广链接兜底
│       ├── youtube.py     # YouTube Data API v3（resumable）
│       ├── tiktok.py      # TikTok Content Posting API（Direct Post）
│       ├── facebook.py    # Graph API 主页视频
│       └── instagram.py   # Graph API Reels 容器发布
├── data/
│   ├── session/           # 源站浏览器登录态（首次登录后生成）
│   ├── sessions/          # 各平台网页登录态（browser 模式，一平台一个目录）
│   ├── downloads/         # 抓下来的素材（含同名 .json 旁车）
│   ├── inbox/             # 兜底通道：自己丢 mp4 进来也会发布（配 .json 才有链接）
│   ├── processed/         # 预处理中间产物
│   ├── published/         # 已发布归档（旁车一起归档）
│   └── state.db           # 去重 + 发布台账
├── logs/                  # 运行日志 + 页面快照（调选择器用）
└── reports/               # 每次运行的 markdown + HTML 报告
```

## 4. 四平台凭据怎么拿

### YouTube（最稳，推荐先做）
1. Google Cloud Console → 新建项目 → 启用 **YouTube Data API v3**
2. 凭据 → OAuth 客户端 ID → **桌面应用**
3. 用 OAuth Playground 授权 scope `https://www.googleapis.com/auth/youtube.upload`
4. 拿 `refresh_token` 填进 `.env`
> 新频道有上传配额限制，一般 1 天几条第 1 周建议控制量。

### TikTok
1. [developers.tiktok.com](https://developers.tiktok.com) → 建应用 → 申请 **video.upload / video.publish**
2. 走 OAuth 拿 `access_token`（**只有 24 小时有效**）
3. `FILE_UPLOAD` 直传需要应用审核通过；未过审前先用沙箱联调。

> **过期问题已解决**：只要 `auth_setup.py` 拿到了 `refresh_token`，
> `src/publishers/tiktok.py` 会在 token 到期前自动续期，
> 并把新 token 回写 `.env` + 缓存到 `data/tokens.json`。
> 没拿到 refresh_token 的话，定时任务第二天必然全线失败——日志里会有明确告警。

#### browser 模式下怎么拿到 TikTok 登录态

```bash
python login_platforms.py tiktok
```

会弹一个可见浏览器，你像平时一样登录一次（密码 / 验证码 / 扫码都行），
会话存进 `data/sessions/tiktok`，长期复用。

##### ⛔️ 别想着「把 Edge 的登录态搬过来」（试遍了，走不通）

已经在 Edge 里登录了 TikTok，看着好像能省一次登录 —— 实际四条路全堵死：

| 尝试 | 结果 |
|---|---|
| 用 Python + DPAPI 直接解密 Edge 的 cookie | 解不开：cookie 是 **App-Bound 加密**（`v20`），密钥由 Edge 的提权服务解密，服务会校验调用方进程 |
| 把 v20 密文直接塞给 Playwright 的 Chromium | 读回来是空值 |
| 复制 profile 到别的目录，用**真正的 msedge.exe** 打开 | Edge 在副本里拿不到 App-Bound 密钥，**退化成老的 v10 加密**，并把 1633 条 v20 旧 cookie **全部删掉**（实测：铺进去 1633 条 → 跑完只剩 22 条）。连整个 `Default` 目录一起复制也一样 —— 密钥跟**原 profile 路径**绑死 |
| Edge 用原路径启动 + `--remote-debugging-port`，CDP 读明文 | **被 Edge 自己拒绝**。日志原话：<br>`DevTools remote debugging requires a non-default data directory.`<br>（Chromium 136+ 的反 cookie 窃取缓解：默认 profile 目录一律不开调试端口。实测对照：默认目录 ❌、自定义空目录 ✅） |

前置的坑：Edge 在跑的时候 `Cookies` 这个 SQLite 文件被**独占锁定**，
直接读/复制都是 `WinError 32`。要读得走 **VSS 卷影副本**（`Win32_ShadowCopy`，需要管理员）：

```powershell
(Get-WmiObject -List Win32_ShadowCopy).Create('C:\','ClientAccessible')
# 之后 \\?\GLOBALROOT\Device\HarddiskVolumeShadowCopy1\... 就能读了
```

**结论：TikTok 只能手动登录一次。** 上面那堆尝试的脚本都留档了
（`probe_edge_*.py` / `edge_session_bridge.py` / `tiktok_login_from_edge.py`），
别再花时间 —— `tiktok_login_from_edge.py` 现在会直接告诉你此路不通。

##### ⚠️ browser 模式上传 TikTok 的两个坑（都实测踩过）

1. **文件输入框是隐藏的，不能等 `visible`。**
   TikTok Studio 的 `<input type=file accept="video/*">` 带 `style="display: none;"`，
   可见的是外面那圈拖拽区。旧写法

   ```python
   p.wait_for_selector("input[type=file]", timeout=60000)   # ❌ 默认 state="visible"
   ```

   60 秒里 113 次全都 `resolved to hidden` → `TimeoutError`，**一条都发不出去**。
   正确写法（`set_input_files` 不要求可见，只要 attached）：

   ```python
   fi = p.locator("input[type=file][accept*='video']").first
   fi.wait_for(state="attached", timeout=60000)
   fi.set_input_files(str(video.path))
   ```

2. **判定「登录了没」不能看 URL，只能看 cookie。**
   登录成功后 TikTok 会在**新标签页**打开 TikTok Studio，
   **原来那个标签页的 URL 里还留着 `/login`**。旧代码第一句是

   ```python
   if "/login" in (self.page.url or ""): return False   # ❌ 短路，永远走不到查 cookie
   ```

   → 人明明已经登录（窗口标题都变成 `TikTok Studio` 了），
   `login_platforms.py` 还是每 3 秒判一次「没登录」，干等 15 分钟超时。
   现在只认 cookie（`sessionid` / `sessionid_ss` / `sid_tt`）。

   不想开浏览器就想确认会话在不在：

   ```bash
   python check_tiktok_session.py    # 只读 data/sessions/tiktok 的 Cookies（SQLite），不开浏览器
   ```

   > 顺手记一个反复踩的坑：`Path.as_uri()` **自带 `file:` 前缀**，
   > 写成 `"file:" + p.as_uri()` 会变成 `file:file:///...` →
   > `sqlite3.OperationalError: unable to open database file`。
   > 正确写法是 `p.as_uri() + "?mode=ro"`。

3. **校验：每轮跑 `verify_daily.py` 一条命令就够了。**

   它把原先要手工敲的 6 条命令合成一条，回答「这一轮发出去的是不是真的公开可见、
   而且挂对了码」：

   ```bash
   python verify_daily.py            # 只查今天
   python verify_daily.py --date 2026-09-28
   python verify_daily.py --all      # 全量
   python verify_daily.py --json
   ```

   **两条判据缺一即 FAIL**：oEmbed 确认公开可见（200 且 payload 非空）**且**
   线上挂的是本平台的码。内部复用 `check_live_codes`（YouTube 判码）、
   `check_tiktok_codes`（TikTok 判码）、`verify_tiktok_public`（TikTok oEmbed），
   判据只有一份，不会出现两边标准不一致。退出码非 0 表示有问题。

   ⚠️ **台账缺 TikTok id 不算发布失败**（2026-09-29 修）：TikTok 发布成功后只跳
   `/tiktokstudio/content`，台账 `post_id` 本来就是空的。旧版拿空 id 去查 →
   一律判 `not_found` + FAIL，本轮 3 条**全被误报成「没发出去」**（实际都发了）。
   危害不在报错，而在**下一个人看到 FAIL 会去重发 → 重复发布**。现在的行为：

   · 缺 id → 按**剧名**在线上作品里自动匹配，匹配到就回填台账
     （只填原本为空的行，**不改 status**，所以不影响「会不会重发」的判断），再正常判定；
   · 匹配不到 → 判 **`UNKNOWN`**（不是 FAIL），输出会写明「无法判定、别去重发」；
   · 只有「**有** id 但线上列表里没有」才判 `not_found` / FAIL。
   · 输出分两类统计：`失败 X 条 / 无法判定 Y 条`。加 `--no-backfill` 可关掉自动回填。

   只有真的报 `UNKNOWN` 时，才需要兜底跑 `python audit_tiktok_ledger.py --write`
   回填真实 id 再复核。回归测试 [17] 组锁着这套行为。

   想单独看某一侧，仍然可以跑：

   ```bash
   python check_live_codes.py      # 只查 YouTube 线上挂码
   python check_tiktok_codes.py    # 只查 TikTok 线上挂码
   ```

   为什么要固化成一条（2026-09-28）：之前靠人记步骤，判 TikTok 码时用了固定字符
   窗口切块，把本轮 3 条**全误报**成「没挂码」（实际都挂对了），差点在报告里写成
   失败。**靠人记流程，迟早再出事。** 回归测试 [16] 组锁着「两条缺一即 FAIL」。

   oEmbed 200 只证明「视频公开可见」，**证明不了挂的码对不对**。码挂错是最静默的
   事故 —— 视频照发、播放照涨，流量却记到别的渠道。所以两边各有常驻工具：

   ```bash
   python check_live_codes.py      # YouTube：抓 watch 页 → 抽 ab_short 码 → 比对
   python check_tiktok_codes.py    # TikTok：开 Studio 读每条作品文案 → 抽码 → 比对
   ```

   两者都用和发布时**同一个** `pick_promo()` 算「应该挂哪个码」，不会两套标准。
   状态：ok / mixed（对但混了别的码）/ wrong / no_link / not_found。
   只读，**只输出渠道码和布尔值，不打印文案全文**（隐私边界）。

   ⚠️ `check_tiktok_codes.py` 是 2026-09-28 才补上的。在此之前 TikTok 侧没有等价物，
   只能拿 `check_tiktok_captions.py` 的纯文本输出**手写正则**去判，而且判错过 ——
   两个独立的坑，缺一个都判不出来：
   - 用**固定 N 字符窗口切块** → 相邻作品文案互串 → 3 条**全被误报**成「没挂码」；
   - 视频 id 正则写成 `\d{16}`，而 TikTok 作品 id 是 **19 位** → 一行都匹配不到
     → 脚本**静默输出空结果**，看着像「都通过了」。

   新脚本从**结构上**修掉这两条：文案取自每条作品**自己的 DOM 行容器**
   （爬到「只含这一个视频链接」的最紧容器为止，根本不切块），id 用 `\d{15,25}`。
   回归测试 [15] 组锁着。

   > 教训：**校验脚本"没输出"时要先怀疑正则 / 取块逻辑，别当成"没有匹配"。**

4. **校验脚本扒内容列表时，不能用固定等待。**
   `verify_tiktok_public.py` / `check_tiktok_captions.py` 要读 Studio 的
   `/tiktokstudio/content` 列表，那个列表是**虚拟化 + 懒加载**的。
   旧写法 `wait_for_timeout(8000)` + 滚 4 下，经常**只看到转圈圈**，
   于是打印「**抓到作品 0 条**」—— 看起来像「作品全没了」，
   而截图里明明写着 `Posts 51 / Drafts 0`（其实发成功了）。
   现在改成**轮询到真出条目**（每 3 秒查一次，最多 90 秒，中途滚一滚触发懒加载）：

   ```python
   info, waited = {"count": 0, "items": []}, 0
   while waited < 90:
       p.wait_for_timeout(3000); waited += 3
       info = p.evaluate(DUMP_JS)          # 数抓到几条
       if info.get("count"): break
       if waited % 15 == 0: p.mouse.wheel(0, 2500)
   ```

   > **通用教训**：任何「抓到 0 条」的结论，先问「是页面上真没有，
   > 还是我没等它渲染出来？」—— 别把「没等够」当成事实报给用户。

4. **⚠️⚠️ 文案框填完必须「回读校验」—— 不然会发出一条没链接的坏文案。**
   这是**真的白发过一条视频**（2026-09-24 `task364033`）。

   文案框是 **Draft.js**，旧代码这么填：

   ```python
   loc.click(); loc.fill(""); loc.type(text, delay=15)   # ❌ 逐字敲
   ```

   `loc.type()` 逐字敲，而 Draft.js 在输入时会重渲染 —— **字符被吞**。
   线上发出去的文案成了：

   ```
   千秋岁好 #shots 千秋岁 ódios 🔗https://astba todos👇Ais
   ```

   —— `#shorts` 少了个 `s`，后面大段丢失，而且**一个推广链接都没有**。
   更糟的是 `_try_fill()` 返回 `False` 时旧代码只 `log.warning`
   就**继续点发布**，日志里**完全看不出文案坏了**。

   现在两道防线（`src/publishers/web.py`）：

   ```python
   if not filled:
       raise RuntimeError("没找到文案输入框，拒绝发布（不能发没链接的视频）")

   ok, why = self._caption_ok(caption, pick_promo(video, self.name)[0])
   if not ok:
       raise RuntimeError(f"文案回读校验没过，拒绝发布：{why}")
   ```

   `_caption_ok()` 的判据（两条都要过）：

   1. **推广链接必须出现在回读文本里** —— 没链接这条视频就白发；
   2. **回读长度 ≥ 期望长度的 80%** —— 抓「逐字敲被吞字」这类大段丢失。

   填和回读共用同一份 `CAPTION_SELECTORS`，避免两边漂移。
   回归测试 [11] 组覆盖（正常放行 / 少一个字符仍放行 / 吞字拦下 / 缺链接拦下 / 空拦下）。

   > **通用教训**：往任何 contenteditable / 富文本里写东西，
   > **「我填过了」和「它真的进去了」是两回事** —— 写完必须回读再决定下一步。

5. **⚠️「点击超时/报错」≠「动作没生效」—— 别用日志判断线上状态。**
   同一个案例：日志写着「常规点击失败（TimeoutError），退到 JS 直点」，
   **看着像失败，其实那一下点成功了、视频发出去了**。
   如果据此当成「没发出去」，下一轮就会重发 → **重复视频**。
   铁证来自**线上计数**：Studio 作品数 `51 → 52`。

   > 要判断线上到底有没有，**去线上数**（后台计数 / oEmbed / 列表条目），
   > 别只看自家日志。日志是「我的代码跑到哪一步」，不是「外部世界变成了什么样」。

6. **「全新编辑功能已上线」引导遮罩会盖住整页，必须点掉。**
   它是 `react-joyride` 的引导框（`role="alertdialog" aria-modal="true"`），
   **上传完之后才弹**，正好盖在表单上。不点掉的话：

   - 文案框 `fill` 卡满 30 秒 actionability 超时；
   - 发布按钮 `click` 同样卡满 30 秒 × 每个候选选择器；
   - 最后报「找不到 Post 按钮」——
     **而截图里表单明明已经加载好、红色的「发布」就在左下角**。

   现在 `_dismiss_tour_overlay()` 会循环点「知道了 / Got it / 跳过 / Skip」，
   最后再把 joyride 的 DOM 节点直接摘掉兜底（它纯粹是遮罩，摘掉不影响功能）。
   进页面时点一次、上传完成后点一次、点发布前再点一次。

   顺便记下新版 Studio 的真实结构（快照实测，别再猜）：

   | 东西 | 真实选择器 |
   |---|---|
   | 发布按钮 | `button[data-e2e='post_video_button']`（⚠️ 上传**前**不存在） |
   | 存草稿 / 放弃 | `button[data-e2e='save_draft_button']` / `discard_post_button` |
   | 文案区容器 | `div[data-e2e='caption_container']` |
   | 文案输入框 | 里面是 **Draft.js**：`div.notranslate.public-DraftEditor-content[contenteditable=true][role=combobox]` |
   | 文件输入框 | `input[type=file][accept*='video']`，**`display:none`** |
   | 可见性 / 版权 / 封面 | `video_visibility_container` / `copyright_container` / `cover_container` |

   还有个坑：`button:has-text('发布')` 会**同时命中「预约发布」**，
   所以发布按钮必须 `data-e2e` 优先，文字候选只能兜底。

   UI 一改先跑 `python probe_tiktok_upload_ui.py` —— 它会上传一个文件但不点发布，
   把 `data-e2e` / 按钮文案 / 可编辑区 / input 全 dump 成 JSON + 截图。

4. **点发布后会连弹两个拦截框，且都没有「仍然发布」这种字眼。**
   我们的素材是从源站下载的推广片，被判「**非原创内容、劣质内容**」很正常
   （内容快速检查那栏会标红）。点发布后的实际流程：

   | 顺序 | 弹框 | 里面有什么 | 要做什么 |
   |---|---|---|---|
   | ① | **「内容可能受限」**<br>「你仍然可以发布，但若要提高可见性，建议按照自律公约的要求修改内容。」 | ✕ 关闭 = `div.common-modal-close`（⚠️ 是 **div 不是 button**）<br>「替换视频」= 唯一按钮，**点了会开文件选择框，绝不能碰** | 点 ✕ 关掉 |
   | ② | **「继续发布？」**<br>「我们仍在检查你的视频是否存在潜在问题。检查尚未完成，仍要发布？」 | 「取消」+ **「立即发布」**（红色主按钮）<br>**没有 ✕** | 点「立即发布」 |

   两个框都是 `div.TUXModal.common-modal[role=dialog]`，但用的是**不同组件族**：
   ① 是老的 `Button__root--type-neutral`，② 是新的 `TUXButton--primary`。
   所以「点主按钮」在 ① 上不会误触发（它压根没有 primary）。

   现在的处理顺序是：
   1. 框内按文案找「立即发布 / 仍然发布 / 继续发布 / Post anyway…」；
   2. 找不到就点框 footer 里的 `button.TUXButton--primary`
      （先回读文案、过一遍「取消 / 替换视频」黑名单再点）；
   3. 再不行才点 ✕ 关闭。
   整个「点发布 → 处理框」做成循环，最多点 3 次发布。

   > ⚠️ 判断「拦截框是否开着」**不能**用 body 文本找「内容可能受限」——
   > 页面「检查」区那行 status-warn 里**也有**这句话，会永远判成「框开着」。
   > 必须认 modal 独有的结构 `div.TUXModal.common-modal[role=dialog]`。

### Facebook
1. Meta 开发者后台 → 应用 → Graph API
2. 取 **Page Access Token**（权限 `pages_manage_posts`、`pages_read_engagement`、`publish_video`）
3. 短期令牌换成 **60 天长期令牌**，或直接用 System User Token（推荐，不过期）

### Instagram（唯一麻烦的）
> ⚠️ IG **不能接收本地文件**，只接受**公网可访问的 `video_url`**。
> 所以你还需要一个静态托管（OSS / S3 / Cloudflare R2 / 任意 CDN），
> 把 `IG_PUBLIC_BASE_URL` 指过去，下载下来的素材会自动从那个地址被拉取。
1. IG 账号必须是 **商业号/创作者号**，并绑到 Facebook 主页
2. 权限：`instagram_basic`、`instagram_content_publish`
3. 填 `IG_BUSINESS_ACCOUNT_ID`、`IG_ACCESS_TOKEN`

## 4.5 browser 模式：网页改版了怎么办

网页 UI 一旦改版，选择器会失效。处理办法：

1. 跑一次，失败时会自动在 `logs/snapshots/` 存**截图 + HTML**
2. 把截图发给我（或自己看），找到新按钮的文字/属性
3. 改 `src/publishers/web.py` 里对应的 `_try_click` / `_try_fill` 候选列表
   （每个操作都写了 3–5 个候选选择器，命中任一即可，加一个就行）

另外提醒：网页模式速度慢、且有被平台风控识别的可能。
账号是新号或内容量小的时候问题不大，量大之后建议切回 `api` 模式。

### ⚠️ 「点到了按钮」≠「拿到链接」≠「发布成功」——只有 oEmbed 200 算

这是本项目踩过最贵的一个坑，而且**踩了两次**。

第一次：上传器只要**点到了某个按钮**就判定成功。结果视频还在上传（22%），浏览器就关了
→ 上传中断 → 频道里只留一条「正在上传，已完成 22% / 待处理」的**草稿**，
而台账记成 `youtube: success`，`publish_done()` 从此把它永久挡下 ——
**视频再也不会被重发，日志上看不出任何异常。**

第二次（2026-09-23）：修完之后又出现「台账 success + 页面上确实拿到了 `youtu.be/<id>` 链接，
但视频其实是私享草稿」。三个素材全中招，我还据此向用户报了「发布成功」，是**假成功**。

**所以现在唯一的成功判据是 oEmbed：**

```
https://www.youtube.com/oembed?url=https://www.youtube.com/watch?v=<id>&format=json
  200 = 公开可见   ← 只有这个算成功
  403 = 视频存在，但外部看不到（私享 / 不公开列出 / 没真发布）
  400 = 这个 id 不存在
```

拿到 `videoId`、对话框给了链接、台账写 success —— **全都不算数**。
`_verify_public()` 会轮询 oEmbed，不返回 200 就抛错记 failed。

导致假成功的四个具体原因（都已在代码里修掉）：

1. **标题栏残留文案骗过「传完了」判定**：对话框标题栏会留着**上一条视频**的
   「已保存为私享视频」，而底部明明还在「正在上传，已完成 39%」。
   旧判据 `done = !!savedAs` 于是在 39% 就往下走 → 最后点成「保存」→ 只留草稿。
   → 现在 `done` 必须建立在「没有活跃上传」之上。
2. **可见性被选成「不公开列出」**：`has-text('公开')` 会命中「**不**公开列出」
   （含子串「公开」）且它排在前面。→ 现在用**前缀匹配** + 回读 `aria-checked`。
3. **「我们仍在检查你的内容」拦截框没点掉**：它在**点完发布之后**才弹出，
   且默认聚焦的是「返回」。→ 现在循环重试点「仍然发布」。
4. **发布按钮候选文案里混进了「保存」**：可见性选错时按钮会退化成「保存」，
   于是静默存草稿还被记 success。→ 已去掉。

另外两点坑：
- **上传入口必须走频道专属 URL**。`https://www.youtube.com/upload` 进的是账号
  **默认频道**的对话框（这个 Google 账号下有多个频道），视频会发到别的频道去，
  表现为「有 videoId 但目标频道里怎么都找不到」。
  正确做法：先 `/channel/UC/videos/upload` 拿到真实频道 ID，再
  `/channel/<ID>/videos/upload?d=ud`。见 `_open_upload_dialog()`。
- **headless 会被 YouTube 拒**：Chromium 在 headless 下 UA 带 `HeadlessChrome`，
  Studio 判定「不受支持的浏览器」，列表和上传界面全加载不出来。
- **别靠「回内容页按标题搜」确认**：内容列表是虚拟化 + 缓存的，
  刚上传的视频常常搜不到，会把**已经成功**的发布误判成失败。
  所以 `config.yaml` 里固定覆盖了 `browser_sessions.user_agent`，**别删那一项**。

### 上传器选择器备忘（都是实测踩出来的，改之前先看这里）

| 你要找的东西 | 正确写法 | 踩过的坑 |
| --- | --- | --- |
| 上传对话框 | `ytcp-uploads-dialog`，必须 `state="attached"` | 宿主元素 `getBoundingClientRect().height == 0`，用默认 `visible` 永远等不到 |
| 提交文件的入口 | `expect_file_chooser()` + 点 `#select-files-button` | `<input type=file>` 是 `aria-hidden=true, tabindex=-1`，直接 `set_input_files` 超时 |
| 标题输入框 | `#title-textarea #textbox`（或 `#title-textarea [contenteditable]`） | 真实元素是 `div#textbox[contenteditable=true]`，**没有** `#text-input` 这个 id；页面上唯一叫 `text-input` 的是筛选栏搜索框，写裸 `#text-input` 会误伤 |
| 描述输入框 | `#description-textarea #textbox` | 同上 |
| 上传进度 | **只看** `ytcp-video-upload-progress` 的文案 | 缩略图编辑器里有个**隐藏**占位符文案正好是「正在上传…」；用整段文本判 `/正在上传/` 会永远为真 → 视频 8 秒就传完了，代码却一直以为在传，白等十几分钟 |
| 「传完了」的判据 | 进度组件**没有**「正在上传」字样，且 `percent>=100` / 出现 `已保存为…视频` | ⚠️⚠️ 头号坑：对话框标题栏会**残留上一条视频**的「已保存为私享视频」，而底部明明还在「正在上传，已完成 39%」。旧代码 `done = !!savedAs` → 39% 就往下走 → 最后点成「保存」，只留一条草稿。所以 `done` 必须建立在「没有活跃上传」之上 |
| 「到最后一步了」的判据 | `#done-button` / `#publish-button` **且 `is_enabled()`** | `#done-button`（文案「保存」）从第一步起就在 DOM 里且 `is_visible()` 为真，只是 disabled。只看可见性会在第一步就以为到头了，跳出循环去点发布 —— 点不动，最后报「找不到发布按钮」 |
| **可见性单选按钮** | **前缀匹配**（`text.startsWith('公开')`）再回读 `aria-checked` 确认 | ⚠️⚠️ 第二个头号坑：`:has-text('公开')` 会命中「**不**公开列出」（它含子串「公开」）且 DOM 里排在前面 → 视频被设成「不公开列出」。旧代码还只看 `is_visible()`，点空了也照样打日志说「已设为公开」 |
| 发布按钮的候选文案 | **不要**放「保存 / Save」 | 可见性选错时按钮会退化成「保存」，于是静默存成草稿、还被记成 success |
| 「仍在检查」拦截框 | 点 **「仍然发布」**（`_dismiss_checks_modal`） | ⚠️ 它在**点完发布之后**才弹出，且默认聚焦的是「返回」→ 不点掉就等于放弃发布，永远只留草稿。注意 `:has-text('发布')` 也会命中它 |
| 「发布成功」的判据 | **oEmbed 返回 200**（`_verify_public`）；拿到 `videoId` 不算 | 拿到 `youtu.be` 链接 ≠ 发布成功 —— 可见性选错时草稿照样给链接。oEmbed 语义：**200=公开可见 / 403=存在但外部看不到 / 400=不存在**。台账记 success 但 oEmbed 403 = 假成功 |

### ⚠️ 抓取侧也会「静默失效」（三个都实测踩过）

发布侧修好之后真跑一轮，又暴露几个**不报错、只是悄悄少发/发错**的问题：

1. **HLS（`.m3u8`）素材永远下不下来**。源站有些任务的直链是 `.m3u8`，
   直接 GET 拿到的只是**播放列表**（2~3KB 文本），体积检查也过得去，
   于是被当成「已下载」存盘，再被最小体积策略静默跳过 ——
   日志上只有一句「跳过过小文件」，看起来像素材本身有问题。
   → 现在识别 `.m3u8`（或响应体以 `#EXTM3U` 开头）就交给 **ffmpeg** 拉流，
   带上 Referer / Cookie / UA 过防盗链；`-c copy` 失败会自动退回重编码。

2. **采集永远只抓最前面几条，发过就再也挑不出新的**。
   源站每次都从最新的任务开始给。如果按 `max_videos_per_run`(=3) 抓前 3 条
   就下载，而这 3 条早就发过了，`is_new()` 会把它们全过滤掉 →
   **一条都发不出去，还每天白下 100+MB**。
   → 现在先按 `max_videos_per_run + source_scan_extra`(=10) 多扫一批，
   **过滤掉已发布的**，再取前 `max_videos_per_run` 条下载。
   日志会写清楚：`源站返回 13 条，其中未发布 10 条；本次取前 3 条下载`。

3. **推广链接抓错平台**（详见上面 0.1 那节）。
   详情页每个平台标签各一套渠道码，只读默认（Facebook）那套，
   发到 TikTok / IG / YouTube 的内容挂的全是 Facebook 的码 —— 日志、旁车、报告
   全都显示「有链接 ✅」，看不出来发错了。
   现在遍历**发现的**标签各点一遍抓全；标签是**按任务变的**（少数任务多一个 YouTube），
   所以**绝不能写死平台名单**。

### 上传失败留下的草稿要清

上传中断会在频道内容页留下卡住的草稿。清理：

```bash
python cleanup_drafts.py            # 先看有哪些（只列不删）
python cleanup_drafts.py --delete   # 真正取消
```

只处理标题里含 `task<数字>` 的草稿，你频道里原有的视频一律不碰。

⚠️ 确认弹窗里那个按钮的文案**也叫「取消上传」**（不是「确定」）——
早期版本按「确定/是/删除」去找确认按钮，永远点不到，弹窗一直挂着挡住后续操作，
表现为「日志说取消了但草稿一条没少」。

### 诊断脚本

```bash
# —— 核对「到底发出去没有」——
python check_state.py     # ★ 权威核对：读 Studio 的 list_creator_videos，
                          #   逐条打印 privacy / timePublishedSeconds（oEmbed 的补充证据）
python probe_channels.py  # 列出这个 Google 账号下的所有频道 + 逐个视频定位落在哪个频道
python publish_one.py task331672   # 只发一条、不写台账（验证上传器改动用，可反复试）

# —— 抓取侧 ——
python probe_source.py    # ★ 只验证源站还能不能抓到素材（headless、不下载、不发布）
python probe_task.py      # 看单个任务详情页解析出来的字段
python probe_platform_links.py
                          # ★ 手工点一遍 Facebook/TikTok/Instagram 三个标签，
                          #   交叉验证「每平台一个码」，并截图存 logs/snapshots/

# —— 借 Edge 的登录态（TikTok 用）——
python probe_edge_debugport.py     # ★ 为什么搬不过来：Edge 日志原话
                                   #   "DevTools remote debugging requires a
                                   #    non-default data directory."
python tiktok_login_from_edge.py   # 该方案的实现（已被 Edge 堵死，留档）
python probe_edge_cookies.py       # 看 Edge 的 tiktok cookie 是什么加密方式（全是 v20）
python edge_session_bridge.py      # 换 profile 复制 + msedge 解密的尝试（走不通，留档）
python probe_edge_bridge_diag.py   # 为什么走不通：Edge 会把解不开的 cookie 全删掉
python probe_edge_manual.py        # 自己起 Edge + CDP 接管（副本路径同样解不开）
python probe_edge_fullcopy.py      # 连 Default 整目录一起复制，仍然解不开

# —— 摸 Studio 的 DOM（改选择器前用）——
python probe_upload.py    # 上传对话框的真实结构（按钮 id / 进度文案），不发布
python probe_dialog.py    # 揪出「让上传器误判还在上传」的元素（含 DOM 路径）
python probe_fields.py    # 逐个试标题/描述候选选择器，看哪个真能填进去
python probe_row.py       # dump 内容页某一行的整棵子树（找可见性/状态格子）
python probe_visibility.py / probe_visibility2.py / probe_visibility3.py
                          # 摸「可见性」控件：radio 的 name/aria-checked、下拉结构
python probe_content_vis.py  # 内容页行里的可见性菜单
```

## 5. 兜底通道

源站的 DOM 结构随时可能变，抓取失败很正常。不想调选择器时，
**直接把 mp4 丢进 `data/inbox/`**，流水线会自动接管并发布（去重同样生效）：

```bash
python run_daily.py --no-source      # 跳过抓取，只发 inbox
```

## 6. 抓取选择器调不动时怎么办

1. 看 `logs/snapshots/*.html`（每次运行会自动存页面快照）
2. 找到任务链接和 `<video>` 的真实结构
3. 改 `config.yaml` 里 `source.task_link_regex` / `source.video_url_regex` / `source.crawl_urls`
   （`yd126.py` 已内置"点一下'素材/下载' tab 再找视频"的兜底逻辑）

## 7. 限流与风控（务必遵守）

- `run.delay_between_uploads_sec` 默认 45 秒，别调太小
- `run.max_videos_per_run` 新号建议 1–3
- 四家都对**纯搬运**有算法降权。素材若来自平台方任务（本来就是给你推广的），
  风险较低；但仍建议加自己的封面/字幕/片头，别原封不动群发
- 遵守源站的用户协议与分成规则，别对同一素材短时间重复铺量

## 7.5 并发保护

`run_daily.py` 用 `data/run.lock` 防止两次运行重叠（否则同一素材会被发两遍）。
锁里记了 pid，**进程崩溃留下的僵尸锁会被自动识别并清除**——
这点很关键：如果没有这个机制，一次异常退出就会让每天的任务从此永久静默失效。

## 8. 自动化调度

项目本身是**一次性执行**的脚本，定时由外层调度：
- Windows：任务计划程序，每天触发 `python run_daily.py`
- Linux/macOS：crontab `0 9 * * * cd <项目路径> && python run_daily.py`

每天跑完会在 `reports/` 生成一份 markdown 报告，可直接查看当天发了什么、哪家失败。
