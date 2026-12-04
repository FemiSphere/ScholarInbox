# 主动检索（P1：arXiv + OpenAlex）

可选步骤，默认关闭（`discovery.enabled: false`）。开启后，在邮件论文之外，按研究兴趣画像检索近期论文，与邮件论文一起去重、分级、补充、翻译和展示。源码：`literature_digest/discovery.py`；测试：`tests/test_discovery.py`。

## 流程

1. **检索计划**：模型读取兴趣画像（`InterestProfile`），输出最多 `max_queries` 组检索；每组含 1–4 个英文短语和 0–3 个 arXiv 分类。操作名 `discovery_planning`，使用非思考模式。短语会经过清洗：去除引号、括号和布尔词，丢弃非 ASCII 或超长短语。
   - 计划缓存在 `data/cache/discovery_plan.json`，按画像、`max_queries` 和模型指纹生成键。画像不变时复用，超过 `plan_ttl_days`（14 天）重新生成。
   - 模型失败或返回空计划时，用画像中的英文高/中优先主题生成检索，这类回退计划不写缓存。计划失败不计入核心回退。
2. **检索**：arXiv API 和 OpenAlex 两个来源各占一个线程，按查询依次请求，按相关度排序，每组每个来源最多取 `per_query_results` 条。
   - 时间窗：从上次成功运行的日期减去 `overlap_days`（3 天，补抓延迟收录的论文，重复的由去重索引过滤）到今天。首次运行或状态缺失时用最近 `lookback_days`（7）天；长时间未运行时最多 `max_lookback_days`（60）天。
   - arXiv 按官方要求间隔 3 秒请求；拒绝含 DOCTYPE/ENTITY 的响应。
   - OpenAlex 只保留有 DOI 且有摘要的记录。
   - 两个来源共用 `ScholarlyClient`：请求数上限 `max_requests`，总时长上限 `budget_seconds`，单个请求超时 `timeout_seconds`。
3. **选取**：按名次轮流从每组、每个来源取结果，保证每组检索都能贡献最靠前的结果。先在本批内按 DOI、arXiv ID 和规范化标题去重，再用 `paper_registry.find_match` 去掉近 30 天见过的论文，最后最多保留 `max_papers`（50）篇新论文。
4. **合并**：主动检索的论文排在邮件候选之后，一起交给 `deduplicate_entries`，与邮件重复的论文合并进邮件条目。之后进入同一个评级、补充、截断和翻译流程。

## 数据语义

- `PaperEntry.origin = "discovery"`。`source_subject` 为“主动检索 · arXiv/OpenAlex”，`source_sender` 为“检索主题：…”。日报来源行显示“来源：主动检索 · arXiv（检索主题：…）”，邮件论文仍显示“来源邮件：…”。
- 检索记录自带的摘要放在独立的 `EvidenceRecord` 中（`matched_by="discovery_record"`，身份为 arXiv ID 或 DOI），不写入 `PaperEntry.abstract`。初筛直接使用这段摘要，日报显示“摘要来源”链接。已有摘要的论文不再进入联网摘要补充和复评。
- 上次成功日期记在 `data/discovery_state.json`：只有正式运行、无核心回退且所有检索请求都成功时才更新；部分来源失败时保留旧日期，下次重新覆盖该时间段。dry-run 和 sample 不更新。
- 正式运行成功且无核心回退时，本次检索到的新论文（包括低相关和未展示的）全部写入去重索引，之后 30 天内不会重复出现。dry-run 和 sample 不写索引。

## 失败与边界

- 单个来源或单组检索失败只计数并记日志（如 `arxiv:timeout×2`）。整个步骤异常时，日报加一条提示，只处理邮件论文。这两种情况都不影响标已读和索引更新。用户取消仍立即传播，可选步骤失败不会设置全局取消。
- 没有新邮件时仍会检索。若既无邮件也无新论文，不生成日报，直接结束。
- sample 模式使用 `sample_data.sample_discovery_records()` 中的离线记录，不联网，也不写计划缓存。
- 发往外部的只有英文关键词、arXiv 分类和日期范围，User-Agent 不含个人信息。原始响应只存在内存中。

## 文件与清理

持久文件有两个，都是单个小文件、覆盖写入：`data/cache/discovery_plan.json`（检索计划缓存）和 `data/discovery_state.json`（上次成功日期，几十字节，属于运行状态，不自动删除；删掉后下次按 `lookback_days` 检索）。每次非 sample 运行结束时，若该文件（或残留的 `.tmp`）超过 `plan_ttl_days` 未更新，就会被删除，即使主动检索已关闭。

## 费用估计

每次运行最多新增 50 篇论文进入思考模式初筛（按 `ranking_batch_size` 10 篇一批，约 5 次请求）。另有一次检索计划请求，画像不变时为缓存命中。翻译仍只针对展示的论文。arXiv 和 OpenAlex 免费。
