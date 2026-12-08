# 企业多源文档 RAG 平台

把散在 PDF / Word / Excel / 扫描件 / 截图里的企业资料，变成**可检索、可计算、可溯源**的答案：
每个数字都能点回原始单元格或页码，聚合类问题走 SQL 而不是让模型读片段累加。

单机部署：5 个容器（db / redis / api / worker / web，可选的 MinIO 按需开启）、30 个 API、159 个自动化用例。

## 关键结果

| 指标 | 数值 | 口径 |
|---|---|---|
| 表格结构化（5 类载体） | 字段级 F1 **1.000** | 6 个自造样本 + 真值对比；xlsx / 透视 / 多 sheet / PDF / PNG / 扫描件 |
| 单元格溯源 | xlsx `F4`，PDF `p1:r3c6`，图片 `img:p1:r3c6` | 每个字段都带坐标，可点回原文 |
| 数值计算（纯算术） | **0 ms**，不起容器 | 表达式求值路径 |
| 数值计算（现算代码） | **~0.7 s** | 一次性容器，四道隔离 |
| 聚合问答 | 从「答空 / 差 2.3 倍」→ **答对**（10920 / 20910） | 改造前后对比，见 §1 |
| 检索 | BM25 Top50 ∥ 向量 Top50 → RRF(k=60) → Top6 | 双路召回 + 排名融合 |
| 测试 | **159 passed**（含 3 个容器用例） | `pytest tests -q`；无 Docker 时 156 passed / 3 skipped |
| 规模 | 后端 54 文件 / 6596 行，前端 11 文件 / 2007 行 | 应用代码，不含依赖 |

> F1=1.0 的边界要说清楚：样本是按真实版式自造的，规则也对着样本写——这叫「规则覆盖了自家样本」，不是泛化能力。
> 真实文件必然下降，模板覆盖率与人工复核率只有真实样本能算（见 §7）。

---

## 1. 问题与判断

**痛点一：找得到，但算不准。**
传统 RAG 只能返回一段文字。业务问「三份合同税额合计多少」，模型要么口算（错得自信），要么从 top-k 片段里挑数字相加（必然漏行）。实测：40 行表格求部门合计，只拿到部分行，**结果与真值差 2.3 倍**；问全表合计，**直接答空**。

**痛点二：入库即失真。**
一份 40 行 × 6 列的报价单，按 700 字切片后是 6 个片段，**只有第 1 片带表头**，其余每片首行都是半截行（`2026-09-23 |`）。模型看到的是碎片，不是「行」。问题不在模型能力，在数据入口。

判断：**两个问题不能靠同一个手段解决**，所以拆成两条平行流水线——

```
文本类 → 文档级检索：chunk + 混合检索 + 引用溯源
表格类 → 单元格级结构化：还原表格 → 业务映射 → 校验 → 落库（SQL 可聚合）
数值类 → 计算执行：表达式（0ms）→ 容器沙箱（~0.7s）
问答时由 Agent 统一调度：模型自己决定调哪个工具。
```

---

## 2. 架构

```
┌────────────┐  SSE 流式问答   ┌──────────────────────────────┐
│ Next.js 15 │ ──────────────► │ FastAPI（单进程异步，30 个 API）│
│ 问答/知识库 │ ◄────────────── │ 鉴权/上传/检索/生成/工具编排     │
└────────────┘                 └───┬──────────┬───────────┬───┘
                                   │          │           │
                     ┌─────────────▼──┐  ┌────▼─────┐  ┌──▼─────────────┐
                     │ PostgreSQL     │  │ Redis    │  │ Docker 沙箱     │
                     │ ParadeDB:      │  │ 队列/限流 │  │ 一次性容器      │
                     │  pg_search BM25│  └────┬─────┘  │ 四道门隔离      │
                     │  pgvector      │       │        └────────────────┘
                     │  业务表/审计/用量 │  ┌────▼─────────┐
                     └────────────────┘  │ ARQ worker    │
                                          │ 解析→切分→    │
                                          │ 结构化→向量化 │
                                          └──────────────┘
```

---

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

- **两路都留**：BM25 抓编号与专有名词（`HT-2026-017`、「等保三级」），向量抓语义改写（「报销多久到账」/「费用核销时限」）
- **RRF 而不是加权求和**：两路分数量纲不同，归一化参数随语料漂；RRF 只吃排名，换语料不用重调
- **权限在 SQL 层**：三档可见性（公开/部门/仅自己）条件拼进检索 SQL，不是查完再过滤
- **缓存**：检索结果缓存 300s，索引变更即失效
- **后端可降级**：`pg_search`（Tantivy BM25 + `pdb.jieba` 分词）不可用时回退 `tsvector`，对上层透明，`/api/stats` 可见当前路径

### 3.3 问答：Agent 工具编排

```
检索资料 → 生成(带 tools) ──有 tool_calls──► 执行工具 ──结果回灌──┐
              ▲                                                │
              └──────────── 再生成一次（最多 2 轮）◄─────────────┘
```

| 工具 | 做什么 | 为什么需要 |
|---|---|---|
| `run_compute` | 表达式 / 代码执行 | 模型口算会错 |
| `query_rate_table` | 结构化运价表 SQL 查询 | 检索是 top-k 采样，聚合会漏行 |

四条刻意约束：

- **最多 2 轮**：一轮改正机会够用；再多只拉长首字延迟，还会盖住「反复调工具也算不对」这种该暴露的问题
- **工具失败不抛错**：超时/OOM/策略拒绝都作为 tool 消息回灌，让模型选择重试或解释
- **上游不支持 tools 就降级**：仅当 400/422 且报错含 tool/function 才摘掉工具重试（401/429/5xx 照常上报，否则「密钥错」会被误报成「不支持工具」）
- **聚合类做确定性预取**：命中「合计/一共/多少条/最低/最高/平均」时，先用 SQL 算好插进提示词。实测指望模型自觉时，它会拿单份文件的「合计」当全库答案

`query_rate_table` 只在**本次命中的文档含结构化运价表**时才给模型，且查询范围锁死在这些 doc_ids 内——模型改参数也越不过权限。

### 3.4 表格：五类载体 → 标准 JSON + 溯源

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

**测试与卡点**

```bash
pytest tests -q          # 159 passed（无 Docker 时 156 passed / 3 skipped）
ruff check app tests     # 无告警
npx tsc --noEmit         # 前端类型检查
```

> 3 个容器用例（真起沙箱 跑代码 / 超时强杀 / 策略绕过兑底）在无 Docker 环境下自动 skip，
> 不假装通过：`@pytest.mark.skipif` 依赖探测。

覆盖：ACL 越权、切分边界、引用越界、错误出口、迁移幂等、限流、表格还原（合并表头/合计勾稽/指纹）、五类通道（含视觉模型 JSON 解析）、工具循环（分片合并/轮次上限/降级/空响应兜底）。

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
| 表格 6 样本 | 字段级 F1 1.000，合计勾稽通过 | `scripts/eval_rate_parse.py` |
| 表格还原缺陷（改造前） | 40 行 → 6 片，仅 1 片带表头 | 逐切片检查 `content` 首行 |
| 聚合问答（改造前） | 全表合计答空；部门合计差 2.3 倍 | 40 行 xlsx |
| 聚合问答（改造后） | `count=9 / total=20910.0`，答对 | 跨 xlsx + pdf + 图片三份运价表 |
| 非表格图片 | 降级 OCR 后 `ready`，可被问答命中 | 拓扑图实测 |
| 用例 | 159 passed（3 个容器用例随 Docker 可用性 skip） | `pytest tests -q` |

---

## 7. 已知边界（诚实清单）

- **召回率没有严格测过**：`search_logs` 有命中条数与耗时，但没有标注集，算不出 Recall@k。要补：100–200 条 golden set（问题→正确切片），分「编号型/语义型/多跳型」算 Recall@6 与 MRR
- **切分参数没有调参曲线**：700/120 是试点 + 边界用例确定的，没做 512/1024 的 A/B
- **F1=1.0 不泛化**：样本与规则同源；真实文件的模板覆盖率、人工复核率只有真实样本能算
- **Word 表格只做文本抽取**：没有单元格级还原（Excel/PDF/图片才有）
- **扫描件默认只渲染前 3 页**：视觉模型成本随页数线性增长
- **限流是进程内滑动窗口**：单进程假设成立；多副本会变成 N 倍上限，需要换 Redis
- **公式勾稽只覆盖 SUM 与四则**：VLOOKUP 等跨表公式记 warn 交人工
- **规模上限**：千万级切片需要把向量检索拆出去分片，"单库解决一切"的取舍那时不成立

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
| POST | `/api/auth/login` | 登录（JWT + httpOnly Cookie） |
| GET | `/api/auth/me` | 当前用户 |
| GET/PATCH | `/api/auth/users` | 用户列表 / 停用与改角色（管理员） |
| POST | `/api/auth/change-password` | 改密（递增 token_version，旧会话立即失效） |
| POST | `/api/documents` | 批量上传（multipart，字段 `files`，一次 ≤20 个 / 单个 ≤50MB） |
| GET | `/api/documents` | 文档列表（`keyword` / `doc_status`） |
| GET | `/api/documents/{id}/chunks` | 切片预览（`heading` / 页码 / 内容） |
| POST | `/api/documents/{id}/reindex` | 重建索引 |
| DELETE | `/api/documents/{id}` | 删除（默认软删，`purge=true` 彻底删） |
| POST | `/api/chat` | SSE 问答：`meta / citations / token / tool_start / tool_result / warnings / done / error` |
| GET | `/api/conversations` · `/api/conversations/{id}` | 会话列表 / 消息 |
| GET | `/api/stats` | 知识库统计、当前检索后端 |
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
python scripts/eval_rate_parse.py       # 回放评测：P/R/F1、合计勾稽、指纹稳定性
python scripts/agent_tool_demo.py       # 假上游 LLM 跑真链路（工具调用/回灌/再生成）
```
