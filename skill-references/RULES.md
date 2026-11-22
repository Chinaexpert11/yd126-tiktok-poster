# 发布铁律展开

每条都是真实事故换来的。这里讲「为什么 + 代码落点」，SKILL.md 只给纲要。

## 1. 推广链接分平台、标签按任务变

平台详情页底部的平台标签默认是 Facebook。点不同标签，「短剧推广链接」会换成该平台专属渠道码，**同一部剧的码完全不同**。而且标签集合**按任务变**（多数 3 个 FB/TT/IG，少数 4 个多 YT）。

- 绝不写死平台名单 → `_tag_promo_tabs()` 按 DOM 动态发现。
- 用「短剧推广链接」（放评论区），不是「APP 推广链接」（放主页）。
- 没链接不许发（`no_promo_link`），发了也白干、不计分成。
- CTA 口令 `{app}`/`{code}` 从该平台专属链接拆，落在描述前 150 字符内。

## 2. 富文本回读是唯一权威

TikTok 文案框是 Draft.js，逐字 `loc.type(delay=15)` 会吞字，而且异常可能被吞掉但文字已落框（11-14 事故：600+ 字超时报失败，其实文案已在）。

修法（`src/publishers/web.py`）：
- click/fill/type 显式 timeout（type 180s）+ 记录异常；
- 以 `_caption_ok()` 回读为唯一权威，不过重填一次再校验；
- `goto` 遇瞬时 `net::ERR_HTTP_RESPONSE_CODE_FAILURE` 3 秒后重试一次再兜底 `file_input.wait_for(attached, 180s)`。

⚠️ 绝不能把「出错了，请稍后重试」加进 `_upload_rejected()` 词表——那是预渲染模板，grep 命中≠真报错，必须看 PNG。

## 3. 去重是素材级 + 剧级两道闸门

- 素材级：`uid` / `file_hash`。
- 剧级：唯一判据是旁车 `drama_name`（一部剧被拆成英语/西语/葡语多个 task，uid/drama_id/哈希都不同，MD5 判不出来）。`drama_key()` / `published_drama_keys()`。
- 热门剧全量集数模式：`_dedupe_by_drama`（采集后）和 `is_new`（发布前）**都**要判 `is_hot(name) or _all_episodes_mode()`。
- ⚠️ `int(x or 1)` 会吃掉 0（non_hot_episodes=0 表示全部集），一律 `1 if x is None else int(x)`。

## 4. 归档是无条件的

`publish()` 之后**无条件** `archive()`：即使全 failed 也写 `videos` 表 + 把 mp4/旁车移进 `data/published/`。

后果：台账 failed ≠ 会自动重试。要重发只能 `publish_pending.py --uid X`，且成功后跑 `_archive_uid.py X`，否则第二天重复发。`#epN` → 磁盘 `_epN` 的回落已修。

## 5. 线上判定铁律

- **TT oEmbed 2026-10-24 起失效**：任意 id 含虚构 id 都返同一 200+542 字节空壳 → `oembed_dead` = UNKNOWN，绝不判 FAIL，别隔天复查。
- **唯一可信判据 = Studio 线上作品列表**。滚到累计不再增长；19 位 post id（`\d{16}` 会静默空输出）；按剧名+集数布尔对应。
- 复核报全 FAIL/missing/degraded/fetch_error → 先怀疑工具抖动，手动间隔重探再定性，绝不重发。
- 「已跳转确认发布成功」后被强杀 ≠ 没发出去：先线上反查 → INSERT 一条 success（带 post_id）→ 归档，别因台账没有就判没发去重发。

## 6. 补发边界

- 补发脚本绕过 `english_only`，`lang_allowed()` 读旁车 `language`，缺字段放行交给「无推广链接」兜底。
- 补发前必须逐条查旁车专属码：只有三标签的任务 YT 码全缺，绝不补 YT。
- 每次只发一个平台、必须串行（共抢 profile）。先 `--dry-run` 验范围，务必带 `--uid`。

## 7. 绝不双开

主轮持 `data/run.lock` 或运行中，不启动任何补发脚本。WorkBuddy 的两个 yd126 自动化（上午/下午）保持 PAUSED。`task-notification` 不是用户确认。
