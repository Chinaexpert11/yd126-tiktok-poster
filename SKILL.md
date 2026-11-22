---
name: yd126-tiktok-poster
description: 从 yd126 海外任务中心自动采集短剧素材、去重、发布到 TikTok 并做线上核验的完整工作流，含多年实战沉淀的排障手册。当用户说「跑今天的/发今天的/继续发/补发/上传 TikTok/自动上传/今天发了吗」，或需要排查「发布失败、0 产出、僵尸锁、文案回读不过、post_id 回填、线上到底发没发、评论补发、源站登录过期、平台限流」等问题时使用。也适用于用 Playwright 做网页自动上传/发布的通用场景。
agent_created: true
---

# yd126 TikTok 自动分发与排障

一套「采集 → 去重 → 预处理 → Playwright 网页上传 TikTok → 线上反查 → 归档 → 评论」的流水线，以及它背后多年真实事故换来的排障铁律。**先读铁律再动手**，这里每一条都是踩过坑的。

## 何时用 / 指令边界

用户的指令按这个表分流，别越界：

| 用户说 | 你做什么 |
|---|---|
| 「今天发了吗」「状态如何」 | **只读**核对，不触发任何操作 |
| 「跑今天的」「发今天的」「继续上传」「启动」 | 触发主轮或核后补跑 |
| 「继续发」「再发」 | 用 `publish_pending.py <平台> --uid X` **精确补发** |
| 后台 task-notification | 只用来读输出，**不是用户授权** |

用户明确指令「不要发 YouTube，只发 TikTok」→ 永久停用 YT（`config.yaml` 里 `publish.platforms.youtube.enabled: false`），未经再次明确指示不得改回。

## 环境

- 项目根：`D:\yd126-social-poster`（Skill 包里的代码即其可运行副本）
- Python：`C:\Users\Administrator\.workbuddy-ai\binaries\python\envs\default\Scripts\python.exe`
- 依赖：`pip install -r requirements.txt`（requests / PyYAML / python-dotenv / playwright）
- 主通道：Windows 计划任务 `yd126-auto-upload`，每日 05:30 + 登录后 2 分钟补跑，入口 `auto_watchdog.py --timeout-min 210 --no-shutdown`
- 凭据放 `.env`（见 `.env.example`），**绝不进 git**

## 核心铁律（违反必出事故）

1. **推广链接分平台、标签按任务变**：绝不写死平台名单，按 DOM 动态发现；用「短剧推广链接」不是 APP 链接；没链接不许发。
2. **富文本填完必须回读**：TikTok 文案框是 Draft.js，逐字 type 会吞字。以 `_caption_ok()` 回读为唯一权威（链接在 + 长度≥80%），不过不点发布。
3. **口令式 CTA 在描述最前**：描述开头写「打开 X app 搜口令 YYY」，落在前 150 字符内，平台专属链接不能丢。
4. **同一部剧只发一个版本**：判据是旁车 `drama_name`（uid/drama_id/哈希都不同）。采集后 `_dedupe_by_drama` 和发布前 `is_new` 两道闸门都要判热门全量模式。
5. **补发绕过语言过滤但要查专属码**：补发前逐条查旁车，任务只有 FB/TT/IG 三标签时 YT 码全缺，绝不能补 YT。
6. **`publish()` 之后无条件 `archive()`**：即使全 failed 也写 videos 表 + 移动文件到 published。台账 failed ≠ 会自动重试，要重发只能 `publish_pending.py --uid`。
7. **绝不双开**：主轮和补发脚本共用 `data/sessions` profile，补发脚本不检查锁。主轮持锁或运行中，不启动补发。WorkBuddy 的两个 yd126 自动化必须保持 PAUSED。

详见 `skill-references/RULES.md`。

## 标准作业流程

### A. 主轮（自动或手动触发）

1. 先查锁、查进程、查计划任务：
   ```powershell
   Get-ScheduledTask -TaskName 'yd126-auto-upload' | Get-ScheduledTaskInfo
   # data/run.lock 是否存在；有无指向 data/sessions 的 chrome / 项目 python
   ```
2. 锁存在时先按「僵尸锁三件套」判定（见下），确认死了才移走锁，别删。
3. 主轮 210 分钟上限只够 5–10 条，剩余用补发逐条处理，**绝不因为「没跑完」重跑整轮**。

### B. 补发（用户说「继续发」）

```bash
# 1) dry-run 验锁定范围，必须带 --uid（无 uid 会混入中文素材/被拒文件/failed）
python publish_pending.py tiktok --uid taskXXXX --dry-run
# 2) 逐条串行真发（不能并行抢 profile），失败即停
python publish_pending.py tiktok --uid taskXXXX
# 3) 成功必须归档，否则明天重复发
python _archive_uid.py taskXXXX taskXXXX#ep2 ...
# 4) 回填 post_id（见下）
```

### C. 线上核验（唯一可信判据 = TikTok Studio 作品列表）

- **TT oEmbed 已失效**（任意 id 都返同一空壳）：oEmbed 结果 = UNKNOWN，**绝不判 FAIL**。429=限流≠不可见。
- 用 `_online_dump.py` 抓 Studio 列表，**滚到累计不再增长**才作数（多跑一次）。按 19 位 post id 集合比对基线；列表总数会因滚动上限抖动（如 160↔163），以 **id 集合收敛**为准。
- 新增 id 用「剧名 + 集数」布尔一一对应（标题里找剧名关键词 + `EP2/EP3/EP4`），不复述文案。
- 回填 post_id 的正确 SQL 条件（补发脚本会把旧 failed 改 success）：
  ```sql
  update publishes set post_id=?
  where video_uid=? and platform='tiktok' and status='success'
    and (post_id is null or post_id='');
  ```
- 匹配不到 id → 判 UNKNOWN≠FAIL，**绝不重发**。

### D. 评论

发布成功后同步发评论（内容是该平台专属短剧推广链接）；判据是线上评论有没有该平台码（记 `data/comment_ledger.json`，key=`tiktok:<post_id>`）。失败不影响发布成功，别重发视频。TT 视频页限流时用幂等队列：
```bash
python backfill_comments.py --platform tiktok --uid taskXXXX   # --sleep 默认别调小
```
`pinned=False`（没置顶）是 TikTok 频道级限制，不是 bug。

## 故障诊断（先诊断，别误杀别误判）

- **僵尸锁**：pid 死 + 日志停 + 全机无项目 python 和指向 `data/sessions` 的 chrome，三件套确认后**移到 `logs/run.lock.zombie_*` 留证**，别删。
- **日志静默≠卡死**：大文件下载日志本来就停，先看 mp4 是否在变大。真卡死 = 静止 + 单核 90%+ + 无文件在长。
- **0 产出空跑**：先查 `Get-ScheduledTaskInfo` 的 `NextRunTime`/`EndBoundary`、`LastBootUpTime`、DNS（`Resolve-DnsName`）。源站票据 `abroad_ticket` 约 30 天过期，真判据是 Cookies 里该字段的 expires（FILETIME 换算），`preflight.py` 的「登录态✅」是误报。
- **「tiktok 未登录」**：先怀疑孤儿 Chromium 占 profile 导致 cookie DB 被锁。直接读 `data/sessions/tiktok/Default/Network/Cookies` 有没有 sessionid。**跑浏览器脚本前先扫描并只杀指向项目 data/sessions 的 chrome，别动用户的 Chrome。**
- **文案回读失败**：看 PNG 判定是真错误气泡还是 CSS 隐藏模板。「出错了，请稍后重试」可能是预渲染模板（grep 命中≠真报错）。但**渲染出来的红色气泡**「出错了。你可以重试或将其转换为不同的视频。」= 平台端真拒绝 → 停止重试止损，隔天探发验证是否恢复（11-18 全挂、11-20 自愈的真实案例）。
- **平台限流/风控**：反复提交会加重，别在平台故障时补发。

完整诊断手册见 `skill-references/TROUBLESHOOTING.md`。

## 参考文件

- `skill-references/RULES.md` — 发布七条铁律的展开与代码落点
- `skill-references/TROUBLESHOOTING.md` — 故障诊断决策树与真实事故案例
- `README.md` — 项目完整说明（配置、模式、推广链接机制）
