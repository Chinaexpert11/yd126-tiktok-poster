# 故障诊断决策树与真实事故案例

## 一、先分清「卡死」还是「静默下载」

日志静默 ≠ 卡死。大文件（398MB）下载日志能停 39 分钟。

- **正常静默**：`data/downloads/` 里文件在变大。
- **真卡死**：文件静止 + python 单核 90%+ + 只有 2 线程 + 无文件在长。
- **确死组合**（才停轮重起）：driver+chrome 退出 + python 内存掉到几 MB + 日志 15 分钟不动 + driver 无外部连接。0 产出时重起不算重复触发。

慢源 `kalos.q-slate.com` ~17KB/s：`_download_stream()` 1800s 超时清半截 `.part.mp4` 后回退 `ctx.request`+`resp.body()` 黑洞 + 3×900s 重试。单条慢源卡住 = 整轮 0 发布（先全下完才发布）。建议未改：给下载加最低速率/单源限时。

## 二、僵尸锁三件套

1. `data/run.lock` 里的 pid 不在（强杀后不会自动删）；
2. 日志 mtime 不涨；
3. 全机无项目 python + 无指向 `data/sessions/*` 的 chrome。

三条全中 → 移到 `logs/run.lock.zombie_*` 留证（别删）。强杀后 `reports/` 不出报告，按日志+台账+线上自己补写。

## 三、任务没跑的排查顺序

1. `Get-ScheduledTaskInfo`：`NextRunTime` 为空（`EndBoundary` 过期）+ `NumberOfMissedRuns`；
2. `LastBootUpTime` + 电源事件 6006/6005、Kernel-Power 109；
3. `LastTaskResult=0xC000013A` 且日志无新行 = 进程写第一行前被掐，**别当脚本坏去重跑整机**。

本机只有 S0 待机无 S3，`WakeToRun` 唤不醒 S5 → 必须 `--no-shutdown`。开机后 ~3 分钟登录补跑会撞 DNS 未就绪（全 `getaddrinfo ENOTFOUND` + ffmpeg I/O error、退出码 0、0 产出）→ 先 `Resolve-DnsName` 重探，恢复且无锁无孤儿无进程 → 串行重跑一次（0 素材重跑不算重复触发）。

## 四、登录态误判

- 「tiktok 未登录」先怀疑孤儿 Chromium 占 profile（cookie DB 被锁 → 误报）。读 `data/sessions/tiktok/Default/Network/Cookies` 有没有 sessionid。跑浏览器脚本前先按 `--user-data-dir` 过滤，只杀指向项目 `data/sessions` 的 chrome。别跑 `login_platforms.py`（白跑）。
- Edge cookie 是 App-Bound v20，搬不过来。
- 源站 `abroad_ticket` 约 30 天寿命：过期后采集 0 条、走 inbox 兜底、十几秒空跑——不是机器离线，别重跑。`session_alive()` 按 FILETIME 换算 `exp/1e6-11644473600>now`（0=会话级放行）。`preflight.py`「登录态✅」是误报。恢复前报告写清待办，不许伪造结果。修法只能人工 `login_once.py`（可见浏览器等 15 分钟）或 `.env` 配账号密码。

## 五、上传阶段的真假错误

- **假错误**：`tiktok_error.html` 里 6 条 status-tip（含「出错了，请稍后重试」）是 TikTok 预渲染所有状态模板靠 CSS 切换，grep 命中≠真报错。**看 PNG 才确认。**
- **真错误（11-18 事故）**：快照 PNG 显示渲染出来的红色气泡「出错了。你可以重试或将其转换为不同的视频。」+ 内容检查仍在检查中，视频已上传、文案回读通过但服务端拒绝。判别铁律：**必须看 PNG 判断气泡是否真的渲染出来**。当天 12 条全 failed、线上 4 轮新增 id=0 → 判账号/端侧整体问题（限流/风控），停止重试止损。
- **恢复验证（11-20 案例）**：隔天同样脚本同样素材探发一次即成功 → 平台故障是暂时性的，别永久停发。用「发一条探路，成功再续、失败即止损」验证恢复。
- 其他已修坑：「已保存为私享视频」残留误判；`:has-text('公开')` 会命中「不公开列出」要前缀匹配；「仍在检查你的内容」要点「仍然发布」；成功判据不只看 videoId；`p.as_uri()` 自带 `file:`。

## 六、去重/清理陷阱

- 禁用固定 N 字符窗口切块（相邻条目互串→假阴性），用下一个视频 id 行做块边界；TT 视频 id 是 19 位，`\d{16}` 会静默空输出；TT oEmbed 的 title 就是文案原文，不回显。
- `unlink()` 实际进回收站（不立即释放空间）→ 按 `$I` 记录的原始路径精确清那批才真腾空间；回收站里其余是用户自己的，绝不动。
- `_cleanup_disk.py`（默认 dry-run）**只删 mp4，旁车 .json 全留**：`published_drama_keys()` 靠 `data/published/*.mp4.json`，删旁车 = 重复发剧。`data/published` 的 mp4 是以后补发 FB/IG 唯一源文件，删前要问。

## 七、其他平台

- YT「可见性没能切到公开」多半是滚动窗口上传配额（快照含「已达到每日上传数上限」），别改可见性逻辑、别重发。YT 已停发，历史复核用频道 RSS（`feeds/videos.xml?channel_id=...`）比 API 稳；oEmbed 200=公开/403=私享/400=不存在；三通道同时异常 → UNKNOWN 不判 FAIL、不重发。
- TT 拒文件 → 立刻放弃（`_upload_rejected()` + 快照）；不是文件名非 ASCII（已证伪）。等待类超时翻 `logs/snapshots/*post_button_never_ready*.html` 定性。

## 八、长期挂账（等用户定，不许自己动线上）

- 文案被吞字、无链接的旧视频 → 等选「改描述」/「重发」。
- 挂错平台码的旧视频 → 旁车已修，线上待处理。
- oEmbed 400 线上找不到的老 id。
- 私享草稿 + 测试片 + 旧副本 → 未经确认别删。
- `hot_dramas.json` 定期用 `analyze_views.py --top 15` 刷新。
