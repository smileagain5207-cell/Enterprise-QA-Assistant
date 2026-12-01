# 企业知识库 RAG 系统

BM25 关键词检索 + 向量语义检索的混合检索知识库，支持上百份文档批量上传、多用户并发问答、答案引用溯源。

```
┌──────────────┐   SSE 流式问答   ┌────────────────────────┐
│  Next.js 15  │ ───────────────► │  FastAPI (2 workers)   │
│  对话 / 知识库 │ ◄─────────────── │  鉴权 / 上传 / 检索/生成 │
└──────────────┘                  └───────┬──────────┬─────┘
                                          │          │ 入队
                              ┌───────────▼──┐   ┌───▼──────────────┐
                              │  PostgreSQL  │   │ Redis(队列/限流)  │
                              │  ParadeDB:   │   └───┬──────────────┘
                              │  · pgvector  │       │ 消费
                              │  · pg_search │   ┌───▼──────────────┐
                              │    (BM25)    │   │ ARQ worker       │
                              └──────────────┘   │ 解析→切分→向量化  │
                                                 └──────────────────┘
```

## 技术选型

| 层 | 选择 | 理由 |
|---|---|---|
| 数据库 | PostgreSQL + pgvector + pg_search(ParadeDB) | 一个库同时提供向量检索与**真 BM25**，`pdb.jieba` 中文分词；百份文档量级无需 ES/Milvus |
| 检索 | BM25 Top50 ∥ 向量 Top50 → RRF(k=60) → 可选重排 → Top6 | RRF 无需分数归一化，对中英混排、专有名词与口语化提问都稳 |
| 后端 | FastAPI + asyncpg（手写 SQL，无 ORM） | 全异步，100 用户/10+ 并发下连接池稳定可控 |
| 异步任务 | ARQ（Redis） | 解析+向量化不阻塞 HTTP；100 份文件可一次性提交后离开页面 |
| 解析 | markitdown（pdf/docx/xlsx/pptx/html）+ PyMuPDF 兜底 | 统一入口，PDF 抽不出文字时自动换引擎 |
| 向量 | 云端 OpenAI 兼容 API 为主，本地 fastembed(ONNX) 兜底 | 本机无 GPU，CPU 跑生成模型不可行，但向量化可以本地做 |
| 前端 | Next.js 15 + Tailwind | 流式渲染、引用角标、上传进度全部自控 |

### 检索后端有两条路径

启动时自动探测：

1. **pg_search（推荐，ParadeDB 镜像自带）** —— Tantivy 实现的 BM25，索引使用 `pdb.jieba` 中文分词器。
2. **tsvector 回退** —— 入库时用 jieba 预分词写入 `chunks.content_seg`，查询走 `plainto_tsquery + ts_rank_cd`。

二者的切换对上层透明，`GET /api/stats` 的 `search_backend` 字段可见当前生效路径。

## 目录结构

```
backend/app
├── main.py            FastAPI 入口（lifespan：建池 / 建表 / 探测检索后端 / 种子管理员）
├── config.py          全部配置（环境变量）
├── db.py              连接池、schema 初始化、BM25 索引与 score 函数探测
├── schema.sql         表结构（幂等）
├── security.py        bcrypt + JWT + 鉴权依赖
├── storage.py         流式落盘 + sha256 去重
├── api/auth.py        注册 / 登录 / 用户管理
├── api/documents.py   批量上传、列表、切片预览、重建、删除
├── api/chat.py        SSE 流式问答、会话历史、统计
├── rag/parser.py      文档解析
├── rag/chunker.py     结构感知切分（标题层级 + 段落 + 句子）
├── rag/embedder.py    向量化（云端 / 本地）
├── rag/indexer.py     入库流水线（带进度落库）
├── rag/search.py      混合检索 + RRF + 重排
├── rag/generate.py    提示词组装 + 流式生成
├── compute/expr.py    第一级：纯算术表达式求值（AST 白名单，不起容器）
├── compute/policy.py  进容器前的静态筛子（AST 白名单，**不是**安全边界）
├── compute/executor.py 第二级：一次性容器隔离执行（四道门）
├── compute/service.py 两级编排 + 指标（path=expr|sandbox）
├── compute/tool.py    run_compute 的 function calling schema（接 agent 用）
├── compute/...        见下方「代码执行层」
├── rag/agent.py       工具循环：模型决定要不要算，算完回灌再生成（最多 2 轮）
├── tables/xlsx_loader.py  xlsx 读取：合并拓扑 + 公式原文 + 缓存值
├── tables/pdf_loader.py   pdfplumber 抽带 bbox 的表格
├── tables/reconstruct.py  合并填充 / 多层表头扁平化 / 透视转二维 / 特殊行识别
├── tables/roles.py        列角色映射 + 箱型归一化
├── tables/knowledge.py    船司/港口别名词典（表里没写的从标题/文件名认回）
├── tables/schema.py       运价 JSON schema + 校验（合计勾稽/公式/区间）
├── tables/build.py        条目组装 + provenance + 模板指纹 + 文本化
├── tables/store.py        doc_tables / doc_rate_rows 落库与 SQL 聚合
├── api/compute.py     计算接口（登录 / 限流 / 审计）
└── worker.py          ARQ worker
```

## 快速开始（Docker Compose）

前提：Docker Desktop 已启动。

```powershell
cd F:\ai-demo
Copy-Item .env.example .env
# 编辑 .env：至少填 LLM_API_KEY、EMBEDDING_API_KEY
docker compose up -d --build
docker compose logs -f api
```

- 前端：http://localhost:3000
- 接口文档：http://localhost:8000/docs
- 健康检查：http://localhost:8000/health

首次登录用 `.env` 里的 `ADMIN_EMAIL` / `ADMIN_PASSWORD`（默认 `admin@example.com` / `admin12345`），登录后请在数据库改密或重新注册。

### 环境注意事项（实测踩过的坑）

**1. Docker Hub 拉不动镜像**

用镜像加速，或先拉再打 tag（不用改 compose 文件）：

```powershell
docker pull docker.m.daocloud.io/library/redis:7-alpine
docker tag docker.m.daocloud.io/library/redis:7-alpine redis:7-alpine
docker pull docker.m.daocloud.io/paradedb/paradedb:latest
docker tag docker.m.daocloud.io/paradedb/paradedb:latest paradedb/paradedb:latest
```

**2. 应用镜像构建慢（pypi / npm）**

`.env` 里已经带好了 `UV_DEFAULT_INDEX` 与 `NPM_REGISTRY`，compose 会作为 build-arg 传进去。

**3. `docker info` 报 `Docker Desktop is unable to start`**

多半是 WSL2 后端卡住，重置一次即可：

```powershell
Get-Process -Name "Docker Desktop","com.docker.backend" | Stop-Process -Force
wsl --shutdown
Start-Process "C:\Program Files\Docker\Docker\Docker Desktop.exe"
```

**4. ParadeDB 用的是 PG18**

PG18 官方镜像要求数据卷挂到 `/var/lib/postgresql`（不是 `/var/lib/postgresql/data`），本项目的 compose 已按这个来。若手动改成 PG16 镜像，要把挂载点改回 `/var/lib/postgresql/data`。

**5. 本机实测版本**

PostgreSQL 18.6 · pgvector 0.8.6 · pg_search 0.26.6（`paradedb/paradedb:latest`），BM25 索引自动使用 `pdb.jieba` 分词器。

## 本地开发（不用容器跑应用）

```powershell
cd F:\ai-demo\backend
uv venv --python 3.12
uv pip install -r pyproject.toml
# 可选：本地向量模型兜底
# uv pip install "fastembed>=0.3.0"

# 只把数据库和 Redis 跑在容器里
docker compose up -d db redis

uv run uvicorn app.main:app --reload --port 8000
# 另开一个窗口跑 worker
uv run python -m app.worker
```

前端：

```powershell
cd F:\ai-demo\frontend
npm install
npm run dev
```

## 配置模型

任意 OpenAI 兼容服务都可以，改 `.env` 后重启 `api` 与 `worker`：

```ini
LLM_BASE_URL=https://api.deepseek.com/v1
LLM_MODEL=deepseek-chat

EMBEDDING_BASE_URL=https://api.siliconflow.cn/v1
EMBEDDING_MODEL=BAAI/bge-m3
EMBEDDING_DIM=1024
```

**注意 `EMBEDDING_DIM` 必须等于模型实际输出维度**，否则启动时会报维度不匹配。

### 更换向量模型 / 维度

```sql
-- 换模型后（维度不同时）先清空索引，再启动服务让它按新维度重建
TRUNCATE chunks;
UPDATE documents SET status='queued', progress=0, chunk_count=0;
-- 然后在页面上逐个「重建」，或调用 POST /api/documents/{id}/reindex
```

### 本地向量兜底（断网/隐私）

```ini
EMBEDDING_PROVIDER=local
LOCAL_EMBEDDING_MODEL=BAAI/bge-small-zh-v1.5
EMBEDDING_DIM=512
HF_ENDPOINT=https://hf-mirror.com   # 国内网络
```

本地模型首次运行会下载权重（`BAAI/bge-m3` 在 4 核 CPU 上约 1~2 条/秒，适合小批量；`bge-small-zh-v1.5` 快 10 倍以上）。

## 表格结构化（运价文件）

`app/tables/` 是另一条平行流水线：`rag/` 解决「这段文字能不能被找到」，它解决
「这个价格到底是哪一格、能不能被机器算准」。

```
上传 ─┬─ xlsx/xls → openpyxl / xlrd（合并拓扑 + 公式 + 坐标）
      ├─ pdf      → pdfplumber（带 bbox 的表格，自动跳页拼接）
      └─ 图片/扫描件 → 视觉模型（只读版面，不做业务映射）
               ↓
      ① 表格还原（确定性代码）
         合并单元格填充 → 多层表头扁平化 → 透视转二维 → 合计行/备注行识别
               ↓
      ② 列角色映射（规则优先；认不出的列交模型裁决一次，按模板指纹缓存）+ 船司从标题/文件名认回
      + 备注/条款编译成规则（附加费、限重）
               ↓
      ③ 校验（合计勾稽 / 公式缓存值 / 价格区间 / 有效期）
               ↓
      ④ 双产物：doc_tables + doc_rate_rows（可 SQL 聚合，带 provenance）
               同时 textify 成规范句子写进 chunks（问答侧零改动）
```

示例输出（每个值都能指回单元格）：

```json
{"origin":"上海","dest":"洛杉矶","carrier":"MAERSK",
 "box_prices":{"20GP":1850,"40GP":2300,"40HQ":2350},
 "currency":"USD","valid_from":"2026-01-01","valid_to":"2026-02-15",
 "provenance":{"origin":"A4","box_prices.40HQ":"F4","valid_from":"G4"}}
```

**为什么不靠大模型直接抽表**：不可溯源、改版即崩、错一个数没人发现。
结构化用代码，语义用模型——模型只做「表头在哪」「这列是不是目的港」这类判断。

**为什么聚合必须走 SQL**：向量检索是 top-k 采样，聚合会漏行（实测 40 行表求部门合计，
只拿到部分行，结果差 2.3 倍）。行数据落在 `doc_rate_rows` 后才能算准：

```sql
SELECT count(*), sum((box_prices->>'20GP')::numeric) FROM doc_rate_rows WHERE box_prices ? '20GP';
```

工具与样本：

```bash
python scripts/make_rate_samples.py            # 造样本（多级表头/透视/多 sheet/PDF/图片）+ 真值
python scripts/make_scanned_pdf.py             # 把图片包成无文本层 PDF，验证扫描件通道
python scripts/parse_rate_sheet.py 文件.png    # 单文件解析（xlsx/xls/pdf/png 都行）
python scripts/eval_rate_parse.py              # 回放：字段级 P/R/F1、合计勾稽、指纹稳定性
```

同一份报价单的 5 种载体，四条通道实测：

| 通道 | 结果 | 溯源粒度 |
|---|---|---|
| xlsx | 3 条 + 合计行 | `F4`（单元格） |
| 旧版 xls | 需 xlrd，无合并拓扑（会报 warn） | 单元格 |
| 文本层 PDF | 3 条 + 合计行 | `p1:r3c6`（页-行-列） |
| 图片 PNG | 3 条 + 合计行 | `img:p1:r3c6` |
| 扫描件 PDF（无文本层） | 自动转图片通道，3 条 + 合计行 | `img:p1:r3c6` |

> 图片/扫描件需要视觉模型（`VISION_*`）；未配置时退化为纯文本检索，
> 不报错、不花钱。**表格结构由模型读，业务映射与校验仍是确定性代码。**

图片里**没有表格**（拓扑图、流程图、截图）时不会失败：自动降级为 OCR 文字转写，
照常入库检索——它不能回答“20GP 多少钱”，但能回答“这个方案包含哪些设备”。

## API 一览

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/auth/register` | 注册（首个用户自动成为管理员） |
| POST | `/api/auth/login` | 登录，返回 JWT |
| GET | `/api/auth/me` | 当前用户 |
| GET | `/api/auth/users` | 用户列表（管理员） |
| PATCH | `/api/auth/users/{id}` | 停用/改角色（管理员） |
| POST | `/api/documents` | 批量上传（multipart，字段名 `files`） |
| GET | `/api/documents` | 文档列表（`keyword` / `doc_status`） |
| GET | `/api/documents/{id}/chunks` | 切片预览 |
| POST | `/api/documents/{id}/reindex` | 重建索引 |
| DELETE | `/api/documents/{id}` | 删除文档及切片 |
| POST | `/api/chat` | SSE 流式问答（`event: meta/citations/token/tool_start/tool_result/warnings/done/error`） |
| GET | `/api/conversations` | 会话列表 |
| GET | `/api/conversations/{id}` | 会话消息 |
| GET | `/api/stats` | 知识库统计、当前检索后端 |
| POST | `/api/compute/run` | 计算执行（两级：纯表达式 → 容器），登录 + 限流 + 审计 |
| GET | `/api/compute/limits` | 当前计算的硬限额（内存/CPU/PID/超时/输出上限） |
| GET | `/api/compute/health` | 执行层健康：Docker 是否可用、镜像、runtime |

## 代码执行层（两级计算，`app/compute/`）

模型算不准，但模型能写对代码。所以给它的不是「自己算」的权限，而是「提一个计算方案，由执行层把数算准」。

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

**为什么先问「需不需要执行代码」再谈隔离**：文档问答里「这几项加起来多少」占绝大多数，它们只需要四则运算；
把这些也丢进容器，等于拿 700ms 去换一个不存在的安全性，而且评审会当场问住：「算个加法为什么要起容器？」

实测（真实容器）：

| 场景 | 走的路径 | 结果 | 耗时 |
|---|---|---|---|
| `(128400 + 96000) * 0.06` | expr | 13464.0 | **0 ms** |
| 读 `DATA` 算总额与税额 | sandbox | exit=0，`{"total": 297900.5, ...}` | 704 ms |
| `import os` + 删文件 | 静态策略 | 拦截，`violations=[import]` | **0 ms** |
| `random._os` 绕过策略后读 `/etc/shadow` | sandbox | `BLOCKED PermissionError` | 875 ms |
| `while True: pass` | sandbox | `timed_out=True`，exit=137 | 1344 ms |
| 内存炸弹 | sandbox | `oom=True`，exit=137 | 1202 ms |

> 第 4 行是这个模块的重点：`random` 模块自己 `import os`，所以 `random._os` 是完整的 os 模块，
> AST 白名单**一条违规都报不出来**（`tests/test_compute_policy.py` 里有一条「应当放行」的用例钉住它）。
> 真正的边界在容器 —— 这类代码必须由执行层兜住，而不是指望静态检查。

部署注意：API 跑在容器里时，要让它创建兄弟容器必须挂 `docker.sock`，而**挂了 socket ≈ 宿主 root**。
所以这件事做成了显式开关：

```bash
docker compose -f docker-compose.yml -f docker-compose.compute.yml up -d
```

### 问答链路里怎么用它（`app/rag/agent.py`）

检索完不直接生成，而是给模型一份工具清单，由它自己决定要不要算：

```
检索资料 → 生成(带 tools) ──有 tool_calls──► 执行 compute ──结果回灌──┐
              ▲                                                    │
              └──────────────── 再生成一次（最多 2 轮）◄─────────────┘
```

几个刻意的约束：

- **最多 2 轮**：一轮改正机会够用（参数写错、少个 `round()`）；再往上加只拉长首字延迟，
  还会把「反复调工具也算不对」这种本该暴露的问题盖住。到达上限就停，并告知前端。
- **工具失败不抛错**：超时/OOM/策略拒绝都作为 `tool` 消息回灌给模型，让它选择重试或说明。
  问答不能因为一次计算失败就挂掉。
- **上游不支持 tools 就降级**：兼容层直接 400 时摘掉工具重试，并推一个 `warnings` 事件。
- **`tool_calls` 要按 index 拼**：上游把一次调用切成多个 chunk，`arguments` 是字符串分片，
  拼错了模型收到的就是非法 JSON —— 这段单独抽成了 `merge_tool_delta()` 并有单测。

SSE 新增两个事件，前端用它证明「这个数字是算出来的」：

**当前三个工具**（模型自己选，最多 2 轮）：

| 工具 | 做什么 | 为什么需要 |
|---|---|---|
| `run_compute` | 跑表达式/代码，算数值 | 模型口算会错 |
| `query_rate_table` | 查结构化运价表（SQL） | 检索是 top-k 采样，聚合会漏行 |
| （待做） | 受权限约束的二次检索 | — |

`query_rate_table` 只在**本次检索命中的文档含结构化运价表**时才给模型，且查询范围
限定在这些 doc_ids 内——模型就算改参数也查不到别人的报价。实测：

```
问：所有运价表里 20GP 加起来多少？最低多少、最高多少？
→ query_rate_table {"action":"aggregate","box":"20GP"}
← total=10920.0 min=1790.0 max=1850.0   （6 条，跨 xlsx + pdf）
答：10,920 USD，最低 1,790，最高 1,850
```

```jsonc
// 开始算
event: tool_start
data: {"name":"run_compute","args_preview":"{\"code\": \"(128400 + 96000) * 0.06\"}","round":1}

// 算完了：path=expr 是进程内算术（0ms），path=sandbox 是容器里跑
// （注：JSON 里不能写注释，这里只是为了说明字段含义）
event: tool_result
data: {"name":"run_compute","path":"expr","duration_ms":0,"ok":true,"value":13464.0}
```

不用真模型也能验证整条链路（假上游 + 真解析 + 真执行）：

```bash
python scripts/agent_tool_demo.py
# [token]       我算一下。
# [tool_start]  run_compute  args={"code": "(128400 + 96000) * 0.06"}  round=1
# [tool_result] path=expr ok=True 0ms value=13464.0
# [token]       两项合计的税额是 13464.0 元。
```

## 并发与容量（100 用户场景）

| 环节 | 设计 |
|---|---|
| HTTP | uvicorn 单进程（全异步）+ asyncpg 连接池 20 |
| LLM | 进程内信号量 `LLM_CONCURRENCY`（默认 10），超出排队；不是无限打上游 |
| Embedding | 信号量 `EMBEDDING_CONCURRENCY`（默认 4）+ 批量 32 条/次 |
| 入库 | ARQ `max_jobs=2`，文档之间错峰，避免同时占满配额 |
| 检索 | HNSW `m=16, ef_construction=100`，查询 `hnsw.ef_search=100`；10 万切片内单次 <20ms |
| 上传 | 流式落盘 + 单文件 50MB 上限 + 单次 20 个文件 + sha256 去重 |

## 常见问题

**1. `docker info` 报 connect to the docker API failed**
Docker Desktop 没启动，先打开它再执行 `docker compose up -d`。

**2. ParadeDB 镜像拉不下来**
换 tag：`paradedb/paradedb:0.20.0-pg18`，或临时用 `postgres:16` + 手动装 pgvector（此时 BM25 会自动走 tsvector 回退路径）。

**3. 上传扫描版 PDF 报「未能提取到文字」**
当前版本不含 OCR。用带文字层的 PDF，或先 OCR 后再上传。

**4. 回答质量差**
先看 `GET /api/stats` 的 `search_backend`：若是 `tsvector`，确认 ParadeDB 镜像正常；再调 `TOP_K_BM25` / `TOP_K_VECTOR` / `CHUNK_SIZE`。

**5. 想验证检索是否真的混合**
打开前端点引用角标，面板会显示「关键词 #3 · 语义 #7」这类命中来源；只出现在一路的说明另一路没命中。

**6. 浏览器登录报 `Failed to fetch`（控制台是 CORS 错）**
前端用 cookie 鉴权（`credentials: "include"`），而 CORS 规范不允许「通符 `*` + 带凭据」共存：
未配 `CORS_ORIGINS` 时后端降级为 `Access-Control-Allow-Origin: *`，浏览器会直接抦掉响应。
在 `.env` 里写实际前端地址即可（重启 api 生效）：

```bash
CORS_ORIGINS=http://localhost:3000,http://127.0.0.1:3000
```

验证：

```bash
curl -i -X OPTIONS http://localhost:8000/api/auth/login \
  -H "Origin: http://localhost:3000" \
  -H "Access-Control-Request-Method: POST"
# 期望：Access-Control-Allow-Origin: http://localhost:3000
#       Access-Control-Allow-Credentials: true
```

## 验收清单

- [ ] `docker compose up -d --build` 后 5 个服务均 healthy/running
- [ ] `GET /health` 返回 `status: ok` 且 `search_backend` 为 `pg_search`
- [ ] 一次上传 20+ 份文件，列表进度从 `排队中 → 解析 → 向量化 → 已就绪`
- [ ] 提问后答案带 `[1] [2]` 角标，点开有原文片段与页码
- [ ] 同一个问题用「术语/型号」和「口语化描述」各问一次，都能命中
- [ ] `DELETE /api/documents/{id}` 后该文档内容不再出现在答案里
