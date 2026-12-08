# 企业多源文档 RAG 平台（Agentic-RAG）

把散在 PDF / Word / Excel / 扫描件 / 截图里的企业资料，变成**可检索、可计算、可溯源**的答案：
每个数字都能点回原始单元格或页码，聚合类问题走 SQL 而不是让模型读片段累加。

单机部署：5 个容器（db / redis / api / worker / web，可选的 MinIO 按需开启）、30 个 API、178 个自动化用例。

## 关键结果

| 指标 | 数值 | 口径 |
|---|---|---|
| Agent 分析 Token 消耗 | **-72.4%**（10,441 → 2,878） | 4 个分析型问题，显式计划 + 步骤缓存 vs 单步工具循环；usage 取上游返回 |
| 表格字段准确率 | **99.2%**（1495/1507） | 10 个版式基准（含转置表这个未支持项），字段级全等判定 |
| 引用可核验率 | **97.9%**（47/48 个关键数字） | 6 个问题，数字能回引用的 chunk 全文或工具输出中检到 |
| 危险代码拦截率 | **100%**（22/22） | 自动化攻击语料 22 条：策略拦 20 + 容器兜底 2（`random._os` 等绕过样例）；另手工验收 6 类（见 §3.5） |
| 单元格溯源 | xlsx `F4`，PDF `p1:r3c6`，图片 `img:p1:r3c6` | 每个字段都带坐标，可点回原文 |
| 数值计算 | 表达式 **0 ms** / 容器 **~0.7 s** | 两级执行：不起容器 vs 一次性容器 |
| 检索（离线 113 题） | Recall@6 **0.850** ｜ MRR@6 **0.595** ｜ nDCG@6 0.729 | 30 文档 / 84 切片；`scripts/eval_retrieval.py` |
| 测试 | **178 passed**（含 3 个容器用例） | `pytest tests -q`；无 Docker 时 175 passed / 3 skipped |
| 规模 | 后端 57 文件 / 7226 行，前端 11 文件 / 2007 行 | 应用代码，不含依赖 |

> 表格 99.2% 与引用 97.9% 都来自**自建基准**，样本与规则同源；生产准入要用真实文件重建基线。
> 反过来，这两个数字里已经包含了一个未支持版式（转置表 12 个字段全错）——不藏着。
> 检索方面：MRR@6 = 0.595 未达自定目标 0.7，根因已定位（候选池与库规模不匹配、切片正文不含标题），见 §6。

---

## 1. 问题定义

**问题一：检索能定位，但数值不可依赖。**
传统 RAG 只能返回一段文字。业务问「三份合同税额合计多少」，模型要么口算（错得自信），要么从 top-k 片段里挑数字相加（必然漏行）。实测：40 行表格求部门合计，只拿到部分行，**结果与真值差 2.3 倍**；问全表合计，**直接答空**。

**问题二：表格类文件入库即失真。**
一份 40 行 × 6 列的报价单，按 700 字切片后是 6 个片段，**只有第 1 片带表头**，其余每片首行都是半截行（`2026-09-23 |`）。模型拿到的是碎片而不是「行」，与其换更强的模型，不如先把数据入口修好。

判断：**两个问题不能用同一个手段解决**，所以拆成两条平行流水线——

```
文本类 → 文档级检索：chunk + 混合检索 + 引用溯源
表格类 → 单元格级结构化：还原表格 → 业务映射 → 校验 → 落库（SQL 可聚合）
数值类 → 计算执行：表达式（0ms）→ 容器沙箱（~0.7s）
问答时由 Agent 统一调度：模型自己决定调哪个工具。
```

---

## 2. 架构

### 2.1 组件与数据流

```
[客户端] Next.js 15：流式问答 · 引用角标 · 知识库 / 回收站 · 设置
    │ SSE：meta / citations / token / tool_* / plan / step_done
    ▼
[接入] FastAPI（单进程异步，30 个 API）
    ├─ 鉴权：JWT + httpOnly Cookie，token_version 可撤销
    ├─ 权限：三档可见性（公开 / 部门 / 仅自己），条件拼进 SQL
    ├─ 保护：滑动窗口限流 · request_id · 审计落库
    ├─ 检索：BM25 ∥ 向量 → RRF(k=60) → 重排 → Top6（Redis 缓存 300s）
    ├─ 编排：工具循环 / 显式计划 DAG（白名单 · 预算 · 并行 · 重试 · 缓存）
    └─ 工具：search_docs ｜ query_rate_table（SQL）｜ run_compute（沙箱）
    │
    ├──▶ [PostgreSQL] ParadeDB（pg_search BM25 + pgvector）+ 业务 / 审计 / 用量表
    ├──▶ [Redis] ARQ 队列 · 检索结果缓存 · 缓存版本号（文档变更即失效）
    ├──▶ [上游] LLM / Embedding / 视觉模型（OpenAI 兼容，可换网关）
    └──▶ [Docker] 一次性沙箱：network=none · 根只读 · 非 root · cap_drop=ALL
                 256MB / 0.5 核 / 64 PID / wall-clock 5s 超时

[异步] ARQ worker：解析 → 切分 → 表格结构化 → 向量化 → 落库
        可重试错误（上游超时 / 限流 / 连接抖动）退避重试；不可重试（格式 / 损坏）直接失败
```

三条写入路径需要分清：

| 路径 | 触发 | 写入 |
|---|---|---|
| 文档入库 | 上传 / 重建索引 | `documents` · `chunks`（含向量） |
| 表格结构化 | 表格类文件入库时额外跑一道 | `doc_tables` · `doc_rate_rows`（含单元格溯源） |
| 运行观测 | 每次问答 | `search_logs` · `llm_usage` · `audit_logs` |

### 2.2 一次提问发生了什么

```
提问
 │
 ├─ ① 权限预检：三档可见性（公开/部门/仅自己）→ 允许的 doc_ids
 ├─ ② 查询改写：多轮指代 → 可独立检索的完整问题
 ├─ ③ 计划（仅分析型问题）：JSON DAG ≤ 4 步
 │      白名单 / 参数 schema / 依赖无环 / 成本预估（超预算降级单步）
 │      ├─ 第 1 层并行：search_docs ∥ query_rate_table
 │      └─ 第 2 层：run_compute（依赖上一层结论）
 │           每步：缓存(TTL 300s) → 失败重试 1 次 → 失败则依赖步 skipped
 ├─ ④ 检索：BM25 Top50 ∥ 向量 Top50 → RRF(k=60) → 重排 → Top6
 ├─ ⑤ 生成：步骤结论回灌 + 引用编号 → SSE 流式 token
 └─ ⑥ 收尾：引用越界校验 / token 与成本落库 / 审计
```

> 限流是进程内滑动窗口（单副本假设）；上多副本需切到 Redis。
> 检索缓存与队列在 Redis，业务数据与审计在 PostgreSQL，两者职责不混。

## 3. 核心链路

### 3.1 入库：解析 → 切分 → 向量化（异步）

- **解析**：markitdown 统一入口（pdf/docx/xlsx/pptx/html），PDF 额外用 PyMuPDF 逐页抽一份，用于把切片映射到**真实页码**
- **切分**：结构感知——按 markdown 标题分节 → 按段落打包到 700 字 → 超长段落按句子切，重叠 120 字且**重叠起点对齐句子边界**
- **向量化**：云端 OpenAI 兼容 embedding（bge-m3，1024 维）为主，本地 fastembed 兜底
- **异步**：ARQ 队列；可重试错误（上游超时/限流/连接抖动）退避重试，不可重试错误（格式不支持/文件损坏）直接失败，不浪费额度
- **去重**：sha256 内容去重；软删 + 30 天回收站，恢复不需要重新向量化

### 3.2 检索：双路召回 + RRF

```
查询改写（多轮指代）→ BM25 Top50 ∥ 向量 Top50 → RRF(k=60) → 可选重排 → Top6
```

- **两路都留（设计意图）**：BM25 抓编号与专有名词（`HT-2026-017`、「等保三级」），向量抓语义改写（「报销多久到账」/「费用核销时限」）。
  实测注意：在 84 片的**小库**上，`top_k=50` 让两路几乎覆盖全库，RRF 把噪声名次也算进分，
  hybrid 的 Recall 反而低于纯向量（0.850 vs 0.903）——这是参数与库规模不匹配，不是 RRF 写错，
  见 §6 与 `docs/检索评测.md`。
- **RRF 而不是加权求和**：两路分数量纲不同，归一化参数随语料漂；RRF 只吃排名，换语料不用重调
- **权限在 SQL 层**：三档可见性（公开/部门/仅自己）条件拼进检索 SQL，不是查完再过滤
- **缓存**：检索结果缓存 300s，索引变更即失效
- **后端可降级**：`pg_search`（Tantivy BM25 + `pdb.jieba` 分词）不可用时回退 `tsvector`，对上层透明，`/api/stats` 可见当前路径

### 3.3 问答：两条编排路径

**路径 A｜工具循环**（`rag/agent.py`）——适合「一问一算」：

```
检索资料 → 生成(带 tools) ──有 tool_calls──► 执行工具 ──结果回灌──┐
              ▲                                                │
              └──────────── 再生成一次（最多 2 轮）◄─────────────┘
```

**路径 B｜显式计划**（`rag/planner.py` + `rag/dag.py` + `rag/analyst.py`）——适合「联合检索 + 聚合 + 计算」：

```
问题 → 模型出 JSON 计划（≤ 4 步）
         ↓ 白名单 / 参数 schema / 依赖无环校验
         ↓ 成本预估（超预算降级为单步检索）
      分层并行执行（同层无依赖可并行）
         ↓ 单步失败 → 依赖步 skipped，其余继续
         ↓ 步骤缓存（工具 + 参数 + 数据域，TTL 300s）
      结论回灌 → 生成（不带工具，避免二次循环）
```

| 机制 | 实现位置 | 作用 |
|---|---|---|
| 工具白名单 + 参数 schema | `planner.ALLOWED_TOOLS` | 模型给的计划当不可信输入，越权工具/参数直接拒绝 |
| 三档可见性预检 | `analyst.visible_doc_ids` | 检索/查询步骤的数据域先收缩到用户可见文档 |
| 成本预估 | `planner.estimate_tokens` + `apply_budget` | 预估超预算降级为单步检索，不让坏计划烧钱 |
| 并行 | `dag.parallel_groups` | 同层步骤 `asyncio.gather`，实测两个检索步同时开始 |
| 重试 | `dag._run_one` | 单步失败重试（默认 1 次），失败隔离不影响无关分支 |
| 缓存 | `dag.StepCache` | 同参数同步骤不重复执行，减少 token 与延迟 |
| 局部降级 | `analyst` 兜底 | 计划无产出/全失败 → 按原问题补检一次，绝不返回空白 |

实测（4 个分析型问题，usage 取上游返回值）：

| 问题 | 单步循环 | 计划+缓存 | 降幅 |
|---|---|---|---|
| 40HQ 一共多少条、合计多少 | 15,205 | 4,072 | 73.2% |
| 上海→洛杉矶 40HQ 多少、有效期 | 7,622 | 2,667 | 65.0% |
| 20GP 最低/最高价 | 13,227 | 2,992 | 77.4% |
| 税额合计计算 | 5,711 | 1,783 | 68.8% |
| **平均** | **10,441** | **2,878** | **72.4%** |

工具清单（两条路径共用）：

| 工具 | 做什么 | 哪条路径可用 |
|---|---|---|
| `search_docs` | 知识库检索（受三档可见性约束） | 仅路径 B（路径 A 先检索再生成） |
| `run_compute` | 表达式 / 代码执行 | A + B |
| `query_rate_table` | 结构化运价表 SQL 查询 | A + B |

路径 A 的边界：

- **最多 2 轮**：一轮改正机会够用；再多只拉长首字延迟，还会盖住「反复调工具也算不对」这种该暴露的问题
- **工具失败不抛错**：超时/OOM/策略拒绝都作为 tool 消息回灌，让模型选择重试或解释
- **上游不支持 tools 就降级**：仅当 400/422 且报错含 tool/function 才摘掉工具重试（401/429/5xx 照常上报，否则「密钥错」会被误报成「不支持工具」）
- **聚合类做确定性预取**：命中「合计/一共/多少条/最低/最高/平均」时，先用 SQL 算好插进提示词。实测指望模型自觉时，它会拿单份文件的「合计」当全库答案

路径 B 的边界见上表（白名单 / 预算 / 并行 / 重试 / 缓存）；两条路径的共同前提是：检索和查询的数据域已经按三档可见性收缩过。

`query_rate_table` 只在**本次命中的文档含结构化运价表**时才给模型，且查询范围锁死在这些 doc_ids 内——模型改参数也越不过权限。

### 3.4 表格：五类载体 → 标准 JSON + 溯源

五类载体 = xlsx/xlsm、xls、文本层 PDF、扫描件 PDF、图片。**Word 表格目前只做文本抽取**（见 §7.3 支持矩阵）。

```
xlsx/xlsm → openpyxl（合并拓扑 + 公式原文 + 缓存值 + 坐标）
xls       → xlrd（无合并拓扑，退化为取最后一行表头）
文本层 PDF → pdfplumber（带 bbox，重复表头自动跨页拼接）
图片/扫描件 → 视觉模型（只读版面，不做业务映射）

① 表格还原（确定性代码）：合并填充 → 多层表头扁平化 → 透视转二维 → 合计/备注行识别
② 列角色映射：规则优先，认不出的列交模型裁决一次，结果按模板指纹缓存
③ 校验：合计=明细之和 / 公式缓存值 vs 重算 / 价格区间 / 有效期起止
④ 双产物：doc_tables + doc_rate_rows（SQL 可聚合，带 provenance）
          + textify 成规范句子写进 chunks（问答侧零改动）
```

**为什么不让大模型端到端抽表**：不可溯源、改版即崩、错一个数没人发现、成本随页数线性涨。模型只做三件事：表头在哪、这列是什么角色、备注条款怎么归类。**结构化用代码，语义用模型。**

输出示例（每个值都可指回单元格）：

```json
{"origin":"上海","dest":"洛杉矶","carrier":"MAERSK",
 "box_prices":{"20GP":1850,"40GP":2300,"40HQ":2350},
 "currency":"USD","valid_from":"2026-01-01","valid_to":"2026-02-15",
 "provenance":{"origin":"A4","box_prices.40HQ":"F4","valid_from":"G4"}}
```

### 3.5 计算：两级执行 + 四道门

```
表达式（四则/取整）──► 进程内 AST 求值        0 ms      不起容器
        │ 不是纯算术
        ▼
静态策略（AST 白名单）──► 命中则直接拒绝        0 ms      不起容器
        │ 通过
        ▼
一次性容器执行 ──────────────────────────────── ≈ 700 ms   四道门：
   network=none / read-only + 32MB noexec tmpfs /
   user=65534 + cap_drop=ALL + no-new-privileges /
   mem=256m / 0.5 core / pids=64 + wall-clock 超时 SIGKILL
```

实测（真实容器）：

| 场景 | 走的路径 | 结果 | 耗时 |
|---|---|---|---|
| `(128400 + 96000) * 0.06` | expr | 13464.0 | **0 ms** |
| 读 `DATA` 算总额与税额 | sandbox | exit=0，`{"total": 297900.5, ...}` | 704 ms |
| `import os` + 删文件 | 静态策略 | 拦截，`violations=[import]` | **0 ms** |
| `random._os` 绕过策略后读 `/etc/shadow` | sandbox | `BLOCKED PermissionError` | 875 ms |
| `while True: pass` | sandbox | `timed_out=True`，exit=137 | 1344 ms |
| 内存炸弹 | sandbox | `oom=True`，exit=137 | 1202 ms |

> 第 4 行是重点：`random` 模块自己 `import os`，所以 `random._os` 是完整的 os 模块，AST 白名单**一条违规都报不出来**。
> `tests/test_compute_policy.py` 里有一条「应当放行」的用例钉住它，再由容器兜住——**静态检查是省钱的筛子，不是安全边界**。

上表是手工验收脚本的真实输出（6 类攻击）；自动化用例覆盖其中 3 类（策略拦截 / 策略绕过 / 超时强杀），其余靠部署侧参数保证。

容器要创建兄弟容器必须挂 `docker.sock`，而**挂了 socket ≈ 宿主 root**，所以做成显式开关：

```bash
docker compose -f docker-compose.yml -f docker-compose.compute.yml up -d
```

---

## 4. 关键取舍（含否决项）

| 决策 | 选择了 | 否决了 | 理由 |
|---|---|---|---|
| 存储 | PostgreSQL + pgvector + pg_search | Milvus / ES + 向量库 | 百份文档、万级切片，单库同时给到真 BM25 与向量；少一个组件的运维与一致性成本 |
| 融合 | RRF(k=60)，只吃排名 | 加权分数融合 | 分数量纲不同，归一化参数随语料漂 |
| 切片 | 结构感知 700/120 | 固定 token 窗口 | 企业文档有明确标题层级，结构信号比语义相似度便宜且稳 |
| 表格 | 确定性还原 + 模型只做语义 | 模型端到端抽表 | 不可溯源、改版即崩、错数无人发现 |
| 计算 | 表达式优先，容器兜底 | 一律进沙箱 | 「加起来多少」占多数，拿 700ms 换不存在的安全性 |
| 沙箱池化 | 默认关闭 | 预热容器池 | 省 370ms，但会把上一个请求的 /tmp 与进程状态泄漏给下一个；多租户下是安全事故 |
| 权限 | 条件拼进 SQL | 查完再过滤 | 否则越权文档会占掉 top-k 名额 |
| 后端 | 手写 SQL + asyncpg | ORM | 权限条件、JSONB 聚合、索引提示都要精确控制 |
| 工具轮次 | 最多 2 轮 | 无限循环 | 延迟与「盖住真问题」的代价大于收益 |

---

## 5. 质量与可观测

### 5.1 合并门禁（CI 必过）

```bash
pytest tests -q          # 178 passed（无 Docker 环境：175 passed / 3 skipped）
ruff check app tests     # 无告警
npx tsc --noEmit         # 前端类型检查
```

> 3 个容器用例（真起沙箱跑代码 / 超时强杀 / 策略绕过兜底）依赖本地 Docker，无 Docker 时
> 由 `@pytest.mark.skipif` 自动跳过并标记 reason，不伪装成通过。

覆盖范围：ACL 越权、切分边界、引用越界、错误出口、迁移幂等、限流、表格还原（合并表头/合计勾稽/指纹）、
五类通道（含视觉模型 JSON 解析）、工具循环（分片合并/轮次上限/降级/空响应兜底）、
计划执行（白名单/成环/并行/缓存/重试/预算降级）、攻击语料拦截率。

### 5.2 上线后靠什么发现问题

| 异常类型 | 信号 | 已实现的动作 |
|---|---|---|
| 检索不到东西 | `search_logs.fused_hits = 0` 比例 | 引用面板显示两路命中来源，定位是哪一路失效 |
| 模型编造引用 | 引用编号越界计数 | 推 `warnings` 事件并落日志，不静默 |
| 上游不可用 | `/health` 的 llm/embedding 位、`kb_llm_requests_total` 失败数 | 工具失败回灌、流式降级，不把整份问答判死 |
| 表格解析退化 | `kb_rate_issues_total{level}`、`needs_review` 占比 | 脏数据不进价格库，进人工复核队列 |
| 成本异常 | `llm_usage` 按用户/会话聚合 | 限流 + 成本表，可定位到具体会话 |

**表格质量闭环**

| 机制 | 做法 |
|---|---|
| 模板指纹 | 版式特征（表头层级/行数/列数）hash；命中即复用列映射，不再调模型；指纹变化说明模板改版 |
| 回放评测 | `scripts/eval_rate_parse.py` 全量重跑，输出字段级 P/R/F1、合计勾稽、指纹稳定性 |
| 异常阻断 | 有 error 级问题整表标 `needs_review`，**不进价格库**，检索命中不到脏数据 |
| 指标 | `kb_rate_tables_total{source,status}` / `kb_rate_records_total` / `kb_rate_issues_total{level}` |

**可观测**

- `/metrics`：请求量/耗时直方图、检索命中与缓存、LLM token、沙箱执行、表格解析结果（标签低基数）
- `/health`：依赖矩阵（db / redis / embedding / llm）+ 队列深度 + 当前检索后端
- `request_id`：贯穿日志与错误响应；对外只回固定文案 + 编号，堆栈只进日志
- 审计：登录、上传、删除、问答、工具调用都落 `audit_logs`，**不记问题原文**（可能含敏感信息）
- 成本：每次 LLM 调用落 `llm_usage`（prompt/completion/金额）

---

## 6. 实测数据

| 项 | 数值 | 怎么测的 |
|---|---|---|
| 表达式求值 | 0 ms | `compute(path=expr)`，不起容器 |
| 沙箱执行 | 700–850 ms | `python:3.12-slim` 冷启动，本机 Docker Desktop |
| 逃逸验证（手工验收） | 6 类实测全部拦下 | fork 炸弹/内存炸弹/外联/写根 FS/读 shadow/死循环；自动化用例覆盖其中 3 类 |
| 表格（工整 6 样本） | 字段级 F1 1.000，合计勾稽通过 | `scripts/eval_rate_parse.py` |
| 表格（硬样本 10 版式） | 字段准确率 **99.2%**（1495/1507，含转置表 12 字段全错） | `scripts/eval_table_hard.py` |
| 检索召回（离线） | Recall@6 **0.850** / MRR@6 **0.595** / nDCG@6 0.729（30 文档 · 84 切片 · 113 题） | `scripts/eval_retrieval.py run --k 6` |
| 检索消融 | 纯 BM25 0.805 ｜ 纯向量 0.903 ｜ 混合 0.850（MRR 混合最优 0.595） | `scripts/eval_retrieval.py run --k 6 --modes` 三路 |
| 检索缺陷（已定位） | 编号型 Recall 0.732 / 17 个未命中中 14 个因切片正文不含标题 | 分题型统计 + 逐题比对；修复方向：标题入正文或单列 BM25 字段 |
| 检索语义复核 | ragas context_recall **0.912** / context_precision **0.549** | `--ragas`，judge `deepseek-v4.1-flash` |
| 表格还原缺陷（改造前） | 40 行 → 6 片，仅 1 片带表头 | 逐切片检查 `content` 首行 |
| 聚合问答（改造前） | 全表合计答空；部门合计差 2.3 倍 | 40 行 xlsx |
| 聚合问答（改造后） | `count=9 / total=20910.0`，答对 | 跨 xlsx + pdf + 图片三份运价表 |
| 非表格图片 | 降级 OCR 后 `ready`，可被问答命中 | 拓扑图实测 |
| 用例 | 178 passed（3 个容器用例随 Docker 可用性 skip） | `pytest tests -q` |

---

## 7. 运行边界与容量规划

### 7.1 设计容量（已标定阈值与扩容路径）

| 维度 | 当前配置 | 监控信号 | 超出后的动作 |
|---|---|---|---|
| 文档量 | 万份级 / 切片百万级（pgvector HNSW） | `documents` 行数、`/api/stats` 切片总数 | 切片 > 300 万时把向量检索拆为独立服务（同一 embedding 模型，接口不变），BM25 留库内 |
| 单文件 | ≤ 50 MB，一次 ≤ 20 个 | 上传接口 413 比例 | 大文件走分片上传 + 断点续传（存储后端已抽象，S3 已支持） |
| 检索并发 | LLM 并发 10，检索并发跟随连接池 | `kb_search_duration_seconds` P95、`kb_llm_requests_total` | 先扩 API 副本，限流需切到 Redis 令牌桶（见 7.2） |
| 沙箱执行 | 并发 2，单次 5 s，256 MB | `kb_compute_runs_total{result}`、超时/OOM 计数 | 并发与租户配额可调；更高密度需换 microVM（gVisor 接入点已留） |
| 扫描件 OCR | 单文档默认前 3 页 | `kb_rate_tables_total{source="image"}` | 多页文档转异步批处理（队列已有，只需拆任务粒度） |
| 存储 | 对象存储可切本地盘 / MinIO / S3 | `STORAGE_BACKEND`、磁盘使用率 | 切 S3 多副本，无需改业务 |

### 7.2 部署约束

| 约束 | 原因 | 不遵守的后果 |
|---|---|---|
| 限流当前为单进程滑动窗口 | 降本与简化，避开 Redis 往返 | **多副本时实际限额 = N × 配置值**；上多副本前必须切 Redis 令牌桶 |
| 执行层需显式挂载 docker.sock | 创建兄弟容器 | 挂了 socket ≈ 宿主 root；因此做成独立 compose 文件，默认不开 |
| 换 embedding 维度必须重建向量列 | 列上带维度约束 | 入库报维度不匹配，需迁移 + 全量重索引 |
| LLM 密钥与 base_url 必须 OpenAI 兼容 | 客户端只实现一套协议 | 非兼容网关需加适配层 |

### 7.3 支持矩阵（格式 × 处理等级）

| 格式 | 文本检索 | 表格单元格级 | 备注/条款规则 |
|---|---|---|---|
| PDF（文本层） | ✅ 带真实页码 | ✅ 带 bbox 溯源、跳页拼接 | ✅ |
| PDF（扫描件） | ✅ 降级 OCR 文字 | ✅ 前 3 页视觉模型 | ✅ |
| Excel (xlsx/xlsm) | ✅ | ✅ 合并表头/公式/坐标 | ✅ |
| Excel (xls) | ✅ | ⚠️ 无合并拓扑，退化为末行表头 | ✅ |
| Word (docx) | ✅ | ⚠️ 仅文本级（表格按文本抽） | ✅ |
| 图片 (png/jpg/webp/bmp) | ✅ OCR 降级 | ✅ 视觉模型 | ✅ |
| HTML / Markdown / TXT / CSV | ✅ | CSV 按文本；其余不适用 | ✅ |

---

## 8. 快速开始（Docker Compose）

前提：Docker Desktop 已启动。

```bash
cp .env.example .env
# 至少填 LLM_BASE_URL / LLM_API_KEY / EMBEDDING_API_KEY
docker compose up -d --build
docker compose -f docker-compose.yml -f docker-compose.compute.yml up -d   # 需要代码执行层时
```

- 前端 http://localhost:3000 ｜ API 文档 http://localhost:8000/docs ｜ 指标 http://localhost:8000/metrics
- 首个注册用户自动成为管理员（也可用 `.env` 里的 `ADMIN_EMAIL` / `ADMIN_PASSWORD` 预先创建）

数据库与向量：

```bash
docker compose exec db psql -U rag -d rag -c "select count(*) from documents"
```

换向量模型（维度变化必须重建索引）：

```bash
# 1) 改 .env 里的 EMBEDDING_MODEL / EMBEDDING_DIM
# 2) 逐文档重建（或写脚本遍历列表接口）
curl -X POST http://localhost:8000/api/documents/<doc_id>/reindex -H "Authorization: Bearer <token>"
```

> 向量列带维度约束，改了 `EMBEDDING_DIM` 需要重建 `chunks.embedding` 列（删表重建或写迁移脚本），
> 否则入库会报维度不匹配。

---

## 9. API 一览

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/auth/register` | 注册（首个用户自动成为管理员） |
| POST | `/api/auth/login` | 登录（JWT + httpOnly Cookie） |
| GET | `/api/auth/me` | 当前用户 |
| GET | `/api/auth/users` | 用户列表（管理员） |
| PATCH | `/api/auth/users/{user_id}` | 停用 / 改角色（管理员） |
| POST | `/api/auth/change-password` | 改密（递增 token_version，旧会话立即失效） |
| POST | `/api/auth/logout` | 登出（清 Cookie） |
| POST | `/api/documents` | 批量上传（multipart，字段 `files`，一次 ≤20 个 / 单个 ≤50MB） |
| GET | `/api/documents` | 文档列表（`keyword` / `doc_status`） |
| GET | `/api/documents/{id}` | 文档详情 |
| GET | `/api/documents/trash/list` | 回收站列表（软删文档） |
| POST | `/api/documents/{id}/restore` | 从回收站恢复 |
| DELETE | `/api/documents/{id}/purge` | 彻底删除 |
| GET | `/api/documents/meta/supported` | 支持的格式与限制 |
| GET | `/api/documents/{id}/chunks` | 切片预览（`heading` / 页码 / 内容） |
| POST | `/api/documents/{id}/reindex` | 重建索引 |
| DELETE | `/api/documents/{id}` | 删除文档（默认软删，回收站可恢复） |
| POST | `/api/chat` | SSE 问答：`meta / citations / plan / step_done / token / tool_start / tool_result / warnings / done / error` |
| GET | `/api/conversations` · `/api/conversations/{id}` | 会话列表 / 消息 |
| GET | `/api/stats` | 知识库统计、当前检索后端 |
| GET | `/api/audit/logs` | 审计日志（管理员，可按 action 筛选） |
| GET | `/api/llm/usage` | LLM 用量与成本 |
| POST/GET | `/api/feedback` · `/api/feedback/stats` | 答案点赞/点踩与统计 |
| POST | `/api/compute/run` | 计算执行（登录 + 限流 + 审计） |
| GET | `/api/compute/limits` · `/api/compute/health` | 硬限额 / 执行层健康 |
| GET | `/health` · `/metrics` | 依赖矩阵 / Prometheus |

---

## 10. 目录结构

```
backend/app
├── main.py            FastAPI 入口（lifespan：建池/迁移/探测检索后端/种子管理员）
├── config.py          全部配置（环境变量）
├── db.py              连接池、schema、BM25 索引与 score 函数探测
├── acl.py             三档可见性的 SQL 条件（检索/引用/删除共用）
├── security.py        bcrypt + JWT + 权限依赖
├── ratelimit.py       滑动窗口限流（单进程假设）
├── metrics.py         Prometheus 指标（低基数标签）
├── audit.py           侧路审计（不阻塞主链路）
├── api/               auth / documents / chat / compute / audit / llm / feedback
├── rag/parser.py      文档解析（markitdown + PyMuPDF 页码）
├── rag/chunker.py     结构感知切分 + 页码定位
├── rag/search.py      BM25 ∥ 向量 → RRF → 重排
├── rag/generate.py    提示词 + 流式生成（含 tool_calls 分片合并）
├── rag/agent.py       工具循环（最多 2 轮、失败回灌、降级、聚合预取）
├── rag/planner.py     显式计划：JSON DAG 校验（白名单/参数/无环/预算）
├── rag/dag.py         按依赖分层并行执行（缓存、重试、失败隔离）
├── rag/analyst.py     分析型问答：计划 → 执行 → 结论回灌
├── rag/citecheck.py   引用编号校验
├── rag/indexer.py     入库流水线（含表格结构化分流）
├── compute/           两级计算：expr / policy / executor / service / tool
├── tables/            表格结构化：xlsx|xls|pdf|image loader、reconstruct、roles、knowledge、schema、rules、build、store、tool
└── worker.py          ARQ worker
```

---

## 11. 常见问题

**1. `docker info` 报连不上 daemon**
Docker Desktop 没启动。

**2. ParadeDB 镜像拉不下来**
换 tag（如 `paradedb/paradedb:0.20.0-pg18`），或临时用 `postgres:16` + 手动装 pgvector——此时 BM25 自动走 `tsvector` 回退路径。

**3. 上传扫描版 PDF 报「未能提取到文字」**
无文本层时走图片通道（需要配 `VISION_*`）；图片里没有表格则降级为 OCR 文字入库。

**4. 回答质量差**
先看 `/api/stats` 的 `search_backend`；再调 `TOP_K_BM25` / `TOP_K_VECTOR` / `CHUNK_SIZE`；最后看引用面板里 `关键词 #n / 语义 #n` 判断哪一路没命中。

**5. 浏览器登录报 `Failed to fetch`**
前端用 cookie 鉴权（`credentials: include`），CORS 规范不允许「通配符 + 带凭据」共存。配好实际前端地址：

```bash
CORS_ORIGINS=http://localhost:3000,http://127.0.0.1:3000
```

**6. 表格解析出来是空的 / 缺列**
用 `python scripts/parse_rate_sheet.py 文件.xlsx` 单独跑一遍看 issues；`column_unmapped` 说明列名没被规则覆盖，可在 `tables/roles.py` 加关键词，或让模型裁决（`TABLE_LLM_ARBITRATION=true`）。

---

## 12. 验证脚本

```bash
python scripts/make_rate_samples.py     # 造样本（多级表头/透视/多 sheet/PDF/图片）+ 真值
python scripts/make_scanned_pdf.py      # 图片包成无文本层 PDF，验证扫描件通道
python scripts/parse_rate_sheet.py f    # 单文件解析：xlsx/xls/pdf/png 均可
python scripts/eval_rate_parse.py       # 工整样本回放：P/R/F1、合计勾稽、指纹稳定性
python scripts/eval_table_hard.py       # 10 版式硬样本：字段准确率、漏项清单
python scripts/eval_citation.py         # 引用可核验率（数字 → 引用全文/工具输出）
python scripts/make_eval_corpus.py      # 造检索评测语料 + golden set（30 文档 / 113 题，幂等）
python scripts/eval_retrieval.py ingest  # 灌进独立评测库 rag_eval（不碰线上库）
python scripts/eval_retrieval.py run --k 6    # 检索评测：hybrid / bm25 / vector 三路消融
python scripts/eval_retrieval.py run --ragas  # 追加 ragas 语义判分（慢，花钱）
python scripts/bench_agent_tokens.py     # 单步循环 vs 显式计划的 token 对比
python scripts/agent_tool_demo.py        # 假上游 LLM 跑真链路（工具调用/回灌/再生成）
```
