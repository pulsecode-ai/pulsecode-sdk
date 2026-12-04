# 检索索引运维与开发说明

> 面向运维与开发者，说明 PulseCode SDK 三路检索索引的目录布局、
> 工作区解析、版本重建、降级开关、索引形态、触发时机、REST 端点、从零建索引
> 与故障排查。
>
> 本文档所有常量、错误码、环境变量、端点路径均以代码为准（基线提交
> `8200a4f09`，模块 `openhands-sdk/openhands/sdk/retrieval/` 与
> `openhands-agent-server/openhands/agent_server/index_{router,service}.py`）。
> 与任务书 / 早期 changelog 记录不一致处以代码为准，详见
> [§12 与历史记录的差异](#12-与历史记录的差异)。

## 目录

1. [概览](#1-概览)
2. [索引目录结构](#2-索引目录结构)
3. [项目根与工作区解析规则](#3-项目根与工作区解析规则)
4. [索引版本与重建规则](#4-索引版本与重建规则)
5. [降级开关与离线行为](#5-降级开关与离线行为)
6. [索引形态与资源约束](#6-索引形态与资源约束)
7. [触发时机](#7-触发时机)
8. [REST 端点](#8-rest-端点)
9. [从零建立索引（可复现）](#9-从零建立索引可复现)
10. [故障排查](#10-故障排查)
11. [前端检索面板（待 T25）](#11-前端检索面板待-t25)
12. [与历史记录的差异](#12-与历史记录的差异)
13. [环境变量与关键常量速查](#13-环境变量与关键常量速查)

---

## 1. 概览

检索索引把「词法（FTS5）+ 向量 + 依赖图」三路召回用 RRF 融合成统一检索结果，
落在项目根的 `.pulsecode/index` 下。核心组件：

| 组件 | 文件 | 职责 |
|---|---|---|
| 项目根解析 | `paths.py` | 把会话工作目录解析成唯一项目根；准备索引目录；维护 `.gitignore` |
| 清单与重建判定 | `manifest.py` | `manifest.json` 的模型、原子读写与 `needs_rebuild` 三档判定 |
| 文件清单/指纹 | `file_hash_index.py` | `filelist.db`：文件相对路径、mtime、size、sha256、分块数 |
| 文件枚举 | `file_enum.py` | 枚举候选文件、过滤（大小/二进制/敏感/软链/硬排除目录） |
| 词法索引 | `lexical.py` | `lexical.sqlite`：contentless FTS5 倒排 + `chunk_meta` 行区间 |
| 依赖图 | `graph.py` | `graph.json`：纯 dict 邻接表，imports/defines 边，影响域 |
| 向量索引 | `vector.py` | `vectors/`：`ChromaVectorIndex`（PersistentClient）或内存实现；`LLMEmbedder` |
| 融合 | `fusion.py` | RRF（k=60，权重 lexical 1.0 / vector 1.0 / graph 0.5） |
| 编排 | `manager.py` | `IndexManager` 生命周期 + `RetrievalTriggerController` 触发矩阵 |
| REST 封装 | `index_router.py` / `index_service.py` | `/api/retrieval/*` 端点与线程池隔离 |

> 当前向量通道通过 REST 端点访问时**默认不可用**（服务端未注入 embedder，见
> [§5](#5-降级开关与离线行为)）。实际运行的检索通常为「词法 + 图」两路融合。

---

## 2. 索引目录结构

索引物理落盘统一为 **`<项目根>/.pulsecode/index/`**，绝不写进 worktree、会话目录
或系统临时目录（`paths.ensure_index_dir` 有硬约束校验，若索引目录不是项目根
直系子目录会抛 `RuntimeError`）。

```
<项目根>/.pulsecode/
└── index/
    ├── manifest.json     # 清单：schema/algo 版本、项目根与 VCS 身份、嵌入配置、通道状态、统计
    ├── filelist.db       # 文件清单（SQLite）：files 表 + relpath/sha256 索引
    ├── lexical.sqlite    # 词法索引（SQLite FTS5）：contentless chunks 表 + chunk_meta 表
    ├── graph.json        # 依赖图：{"nodes": [...], "edges": [...]} 紧凑 JSON
    ├── vectors/          # 向量后端目录（Chroma PersistentClient 落盘于此；内存后端不使用）
    ├── .index.lock       # 跨进程 filelock（30s 超时）
    └── tmp/              # 临时目录（ensure_index_dir 创建；重建另用 index/tmp-rebuild/ 旁路构建，完成后清理）
```

关键点：

- `ensure_index_dir` 只创建 `index/`、`vectors/`、`tmp/` 三个目录，**不创建**
  `manifest.json`（清单由 `manifest.write_manifest` 负责，首次建索引后才出现）。
- 任务书旧描述中的 `chroma/` 目录，实际目录名为 **`vectors/`**（`manager._VECTORS_DIRNAME`）。
- `graph.json` 仅落盘 `nodes`/`edges`，反向邻接由 `edges` 派生、不重复存储。

### `ProjectRoot.root` 与 `workdir` 的区别

| 字段 | 含义 |
|---|---|
| `root` | **索引逻辑归属**：普通仓库根 / 隔离 worktree 背后的**主仓根** / 非 Git 目录本身 |
| `workdir` | **内容来源**：实际检出的工作目录，也是文件枚举起点；非 Git/Git 普通模式下等于 `root` |

- git / plain 模式下 `root == workdir`。
- worktree 模式下 `root` 为主仓根、`workdir` 为 worktree 检出目录；枚举从 `workdir`
  开始，再用 `git rev-parse --show-prefix` 把相对路径还原到项目根视角，保证 relpath
  与项目根一致。
- `workdir` 未显式给出时回落到 `root`（向后兼容）。

### `.gitignore` 维护

`ensure_gitignored` 会向 `<项目根>/.gitignore` 幂等、原子地追加：

```
# pulsecode retrieval index
/.pulsecode/
```

- `mode ∈ {git, worktree}`：写入主仓根的 `.gitignore`，并用 `git check-ignore -q`
  校验是否真的被忽略。
- `mode="plain"`：`.gitignore` 不存在则返回 `skipped`；存在则追加成功即返回 `ok`。
- 写入失败或忽略规则未生效时默认**拒绝建索引**（`GITIGNORE_UNWRITABLE`）；设置
  `OH_RETRIEVAL_ALLOW_UNIGNORED=1` 可降级为「仅索引已跟踪文件」（状态 `degraded`）。

---

## 3. 项目根与工作区解析规则

`paths.resolve_project_root(working_dir, registered_workspaces=...)` 的判定顺序
（顺序不可调换）：

1. 工作目录不是目录 → **`INVALID_WORKSPACE`**。
2. bare 仓库（`git rev-parse --is-bare-repository == true`）无工作树 →
   **`BARE_REPO`**。
3. 取 `--show-toplevel` 与 `--git-common-dir`：若存在 superproject 判为 submodule
   （root = submodule 自身顶层）；若 `common.parent == toplevel` 判为普通仓库；
   否则判为**隔离 worktree**（root = 主仓根，workdir = 检出目录）。
4. git 探测失败 → `mode="plain"`，root = 工作目录本身。**此时若给了
   `registered_workspaces` 白名单**，root 必须等于或位于其中任一登记目录之下，
   否则 **`NEEDS_PROJECT_DIR`**（`None` 表示跳过白名单，供内部/测试调用）。

### 错误码含义与处置

| 错误码 | 触发条件 | REST HTTP | 处置 |
|---|---|---|---|
| `INVALID_WORKSPACE` | 工作目录不存在或不是目录 | 400 | 传存在的绝对目录或已登记 workspace id |
| `BARE_REPO` | bare 仓库无工作树 | 409（服务端映射为 `NEEDS_PROJECT_DIR`） | 指向非 bare 的工作树目录 |
| `NEEDS_PROJECT_DIR` | 非 Git 目录且未登记为项目目录 | 409 | 在 workspaces.json 注册该目录，或改用 Git 仓库工作目录 |
| `GITIGNORE_UNWRITABLE` | 无法确保 `.gitignore` 忽略索引目录 | 500（`INDEX_IO_ERROR`） | 修复 `.gitignore` 写权限，或设 `OH_RETRIEVAL_ALLOW_UNIGNORED=1` 降级 |

> `registered_workspaces` 由服务端从 workspaces 存储（已登记 `workspaces` +
> `workspace_parents`）读取，见 `index_router._resolve_workspace` 与
> `index_service._manager_for`。

---

## 4. 索引版本与重建规则

`manifest.json` 承载两个版本号：

| 常量 | 当前值 | 含义 |
|---|---|---|
| `SCHEMA_VERSION` | **1** | 清单结构版本；结构不兼容变更时 bump |
| `ALGO_VERSION` | **3** | 索引算法版本；存储/算法变更时 bump，触发全量重建 |

> `ALGO_VERSION` 演进：`1`（初版）→ `2`（T30 contentless 词法 + 正文回源）→
> **`3`**（T30 追加：`chunk_meta.ext_id` 改 20 字节 BLOB + `relpath` UNINDEXED）。
> 以代码 `manifest.py` 为准，当前为 **3**。

### `needs_rebuild` 三档判定

`manifest.needs_rebuild(manifest, project_root=..., embedding_model=..., embedding_dim=...)`
返回 `RebuildAction`：

| 档位 | 触发条件 | 动作 |
|---|---|---|
| **`FULL`** | `manifest` 缺失；或 `schema_version` / `algo_version` 漂移；或 `project_root` 与当前不是同一个 | 清空全部索引并全量重建 |
| **`VECTOR_ONLY`** | 仅 `embedding_model` 或 `embedding_dim` 变化（词法/图不受影响） | 判定为仅需重建向量；**当前实现**同样走「清空 + 全量重建」（保守实现，结果等价） |
| **`NONE`** | 版本与配置均无变化 | 不重建 |

### 何时自动重建（`IndexManager.ensure()`）

`ensure()` 在持有锁的前提下依次判断：

1. `needs_rebuild` 返回 `FULL`/`VECTOR_ONLY` → `_reset_indexes()` 后全量重建。
2. **后续端数据丢失自愈（D4）**：`_backend_lost_data` 发现「manifest 标记已建索引，
   但 `filelist.db` 文件数或 `lexical.sqlite` 分块数与 manifest 统计对不上」时，
   触发全量重建。典型场景：**手动删除 `lexical.sqlite`** 后重开会得到空表，若只看
   文件指纹会误判「无变化」，导致 `state=ready` 但检索为空；该自愈正是为此设计。
3. 否则 `_probe_changes()` 做只读 stat 快扫，发现任何 mtime/size/新增/删除差异 →
   走增量 `update()`；无差异 → 不做事，返回当前状态。

> `ALGO_VERSION` 提升后，用户升级无需手动操作：下一次 `ensure()`/会话启动快扫会
> 因版本漂移自动全量重建。

---

## 5. 降级开关与离线行为

### 向量后端：由 `IndexManager.open(vector_backend=...)` 控制（**不是**环境变量）

`build_vector_index(path, backend=..., ...)` 的 `backend` 取值类型为
`Literal["auto", "memory", "chroma"]`，默认 **`auto`**：

| 取值 | 行为 |
|---|---|
| `auto` | 优先尝试 `ChromaVectorIndex`；仅当 `ChromaUnavailable`（如未安装 chromadb）时回退 `InMemoryVectorIndex`；其它 IO 异常不吞 |
| `memory` | 始终使用纯 Python 内存余弦实现（忽略 `path`），进程内有效、重启丢失 |
| `chroma` | 强制 Chroma：要求 `path` 非空且能 import `chromadb`，否则抛 `ChromaUnavailable` |

> ⚠️ 任务书提到的环境变量 **`OH_RETRIEVAL_VECTOR_BACKEND` 在代码中并不存在**。
> 向量后端由调用方通过 `IndexManager.open(vector_backend=...)` 显式指定，默认
> `auto`。请勿依赖该环境变量。

- **chromadb 形态**：`ChromaVectorIndex` 仅使用 `chromadb.PersistentClient`（嵌入式，
  非独立服务），采用延迟导入 —— 因此 **chromadb 需在运行该进程的 venv 内可
  `import`**；`HTTPClient`/`CloudClient` 被有意禁止。

### 嵌入器与远程 embedding

- 真实嵌入由 `vector.LLMEmbedder` 提供：OpenAI 兼容 `/embeddings`，默认
  **`bge-m3` / 1024 维**，`base_url = https://api.siliconflow.cn/v1`，batch 32，
  超时 30s，指数退避重试 3 次（429/5xx 重试，其余 4xx 直接失败）。
- 密钥来源：显式 `api_key` 优先，其次环境变量 **`SILICONFLOW_API_KEY`**。
  错误与日志不输出密钥或原文。

### 离线 / 无 key：自动降级为两路 + 响应标 `degraded`

- 未构造真实 embedder 时，`IndexManager` 内部使用 **`NullEmbedder`**（不产生向量），
  `_vector_available()` 为 `False`。
- 检索时 `SearchResponse.degraded` 会标注原因，例如：
  - `vector: embedder unavailable (NullEmbedder)`
  - `vector: query embedding failed`
  - `vector: empty query embedding`
  - `vector: query failed`
- 此时检索实际为**词法 + 图两路**融合，功能不受阻断，只是无向量召回。

### ⚠️ 当前 REST 路径下向量通道默认不接入

`index_service.IndexService._open_manager` 调用
`IndexManager.open(workspace, registered_workspaces=registered)`，**未传入
`embedder` 与 `vector_backend`**，因此：

- REST 端点（`/api/retrieval/*`、会话别名）触发的检索使用 `NullEmbedder` +
  `auto` 向量后端，`ChromaVectorIndex` 即使安装也因无 embedder 而无向量可查；
- 该路径下检索恒为两路，`degraded` 标注 `vector: embedder unavailable`。

如需在 SDK 脚本内启用向量，须自行构造 embedder 并显式传入（见 [§9](#9-从零建立索引可复现)
方式 A 的「启用向量」示例）。

---

## 6. 索引形态与资源约束

### 词法：contentless FTS5

`lexical.py` 的 `chunks` 是 **contentless** FTS5 虚表（`content=''`、
`contentless_delete=1`、`tokenize='unicode61'`）：

- `body` 只用于构建倒排，**明文不落盘**；命中所需行区间与元数据存同库普通表
  `chunk_meta`（`chunk_id` 与 FTS `rowid` 一一对应）。
- `chunk_meta`：`chunk_id`、`ext_id`（sha1 原始 **20 字节 BLOB**）、`relpath`、
  `start_line`、`end_line`、`symbol`；仅 `relpath` 建索引（按文件删除高频）。
- 删除必须经 `chunk_meta` 查 rowid 再按 rowid 删（contentless 不支持按列删）。
- **检索回源切片**：命中后按 `(relpath, start_line, end_line)` 从 `workdir` 读正文
  切片；若回源发现 `mtime/sha` 变化，则退出锁后**当场 `update([relpath])` 重建并
  重搜 1 轮**（最多 1 轮，规避 filelock 不可重入死锁与行号偏移）。
- 查询清洗：仅保留 `\w+` 词项并以 `"token" OR ...` 形式送入 `MATCH`，避免 FTS 语法
  字符报错。

### 依赖图：纯 dict 邻接表

`graph.py` 用 `dict` 维护 `nodes`/`edges`（含派生反向表用于影响域），不依赖
networkx 等第三方图库。节点为文件与顶层符号，边分 `imports`/`defines`。

### 体积

5000 文件实测索引体积约 **2.46×**（index/source，T30 达标 ≤ 2.5×）；优化手段即上述
contentless 词法 + `ext_id` BLOB + `relpath` UNINDEXED + `graph.json` 紧凑序列化。

### 枚举与分块约束（`file_enum.py` / `chunking.py`）

| 约束 | 值 |
|---|---|
| 单文件大小上限 `MAX_FILE_BYTES` | 1 MiB（超出记 `too_large`） |
| 候选文件上限 `DEFAULT_MAX_FILES` | 50,000 |
| 硬排除目录 | `.git`、`.pulsecode`、`node_modules`、`dist`、`build`、`.venv`、`__pycache__`、`.next`、`target`、`.idea`、`.vscode` |
| 敏感文件 | `.env`、`.env.*` 及 `*.pem/*.key/*.p12/*.pfx` 跳过 |
| 其它跳过原因 | 二进制、软链接（不跟随） |
| 分块窗口/重叠/最大字符 | 60 行 / 15 行 / 1500 字符（Python 优先按 AST 顶层函数/类分块） |

---

## 7. 触发时机

`RetrievalTriggerController`（`manager.py`）把会话生命周期事件翻译为轻量索引触发，
所有触发都吞异常、只记日志，**任何索引失败都不影响会话主流程**：

| 触发点 | 方法 | 行为 |
|---|---|---|
| 会话启动 | `start()` | 快扫 `ensure()`，最多阻塞 **0.3s**（`ENSURE_TIMEOUT_SECONDS`），超时转入后台线程继续 |
| 文件写类工具完成 | `on_file_write(relpath)` | 对单个相对路径定向 `update([relpath])` |
| 终端命令完成 | `on_terminal()` | **2s 去抖**（`TERMINAL_DEBOUNCE_SECONDS`）合并窗口内连续命令，只触发一次快扫 |
| 检索命中 stale | `search()` 内置 | 只读 stat 校验，命中 stale 走后台 **0.2s 去抖**（`STALE_REFRESH_DEBOUNCE_SECONDS`）定向刷新，不写检索热路径 |

- 总开关：**`PULSECODE_RETRIEVAL_TRIGGERS`**，默认 `1` 开启；设为
  `0`/`false`/`no`/`off` 关闭全部会话触发的自动索引。
- 共享管理器：`open_shared_manager(working_dir)` 按项目根复用同一 `IndexManager`，
  会话触发与 REST 检索共享打开状态；进程退出经 `atexit` 统一关闭。

---

## 8. REST 端点

服务端 `index_router`（挂在 `api_router` 的 `/api` 前缀下）。**6 个 server 级端点**：

| # | 方法 & 路径 | 请求 | 说明 |
|---|---|---|---|
| 1 | `GET /api/retrieval/index/status` | query `workspace` | 返回 `IndexStatus` 状态快照 |
| 2 | `POST /api/retrieval/index/ensure` | body `{workspace, force?}` | 确保索引；`force=true` 时全量重建 |
| 3 | `POST /api/retrieval/index/rebuild` | body `{workspace, cancel_if_running?}` | 后台全量重建；已在重建且未设 `cancel_if_running` → 409 |
| 4 | `POST /api/retrieval/index/rebuild/cancel` | body `{workspace}` | 请求中止进行中的重建 |
| 5 | `POST /api/retrieval/search` | body `{workspace, query, mode?, top_k?, expand?, path_filter?}` | 融合检索 |
| 6 | `GET /api/retrieval/graph/impact` | query `workspace`, `path` | 影响域；**当前管理器未实现该能力，恒返回 501 `IMPACT_UNSUPPORTED`** |

**1 个会话级别名端点**（调用方无需传 workspace，服务端按会话解析工作目录）：

| # | 方法 & 路径 | 请求 | 说明 |
|---|---|---|---|
| 7 | `POST /api/conversations/{conversation_id}/retrieval/search` | body `{query, mode?, top_k?, expand?, path_filter?}` | 用会话自己的工作目录检索 |

请求字段约束（`index_router` 模型）：`query` 最长 4096；`mode ∈
{hybrid, lexical, vector, graph}` 默认 `hybrid`；`top_k ∈ [1, 50]` 默认 10；
`expand` 当前仅允许 0；`workspace` 为「已登记 workspace id 或存在的绝对目录路径」。

### 错误码与 HTTP 状态

| 错误码 | HTTP | 场景 |
|---|---|---|
| `INVALID_WORKSPACE` | 400 | workspace 标识未知或路径不存在/非目录 |
| `EMPTY_QUERY` | 400 | `query` 为空 |
| `NEEDS_PROJECT_DIR` | 409 | 非 Git 且未登记（含 `BARE_REPO` 映射） |
| `INDEX_NOT_READY` | 409 | 检索时索引尚未建立（`state=absent`），需先 `ensure` |
| `REBUILD_IN_PROGRESS` | 409 | 已有重建在跑且未允许取消重来 |
| `INDEX_IO_ERROR` | 500 | 索引读写/目录准备失败 |
| `IMPACT_UNSUPPORTED` | 501 | 影响域查询不受支持 |

> 状态映射定义于 `openhands-agent-server/openhands/agent_server/errors.py`
> 的 `ERROR_STATUS`（`Invalid→400`、`Conflict→409`、`OperationFailed→500`、
> `NotSupported→501`）。

### `IndexStatus` 主要字段

`workspace`、`project_root`、`mode`、`state`、`files_total`、`files_indexed`、
`files_pending`、`files_skipped`、`size_bytes`、`schema_version`、`algo_version`、
`embedding_model`、`channels{lexical,vector,graph}`、`gitignore`、`updated_at`、
`last_error`、`head_changed`。

`state` 取值：`ready`（可用）、`building`（重建中）、`stale`（有待索引文件）、
`error`（有 `last_error`）、`absent`（无 manifest）。

---

## 9. 从零建立索引（可复现）

> 以下命令中的 `<BASE>` 为 agent-server 地址（常见默认 `http://127.0.0.1:8000`），
> `<REPO>` 为被索引的项目绝对路径（须为 Git 仓库工作目录，或已登记的普通目录）。

### 方式 A：SDK 内建索引（推荐用于脚本/本地）

```python
from openhands.sdk.retrieval import IndexManager

with IndexManager.open("/abs/path/to/repo") as mgr:   # 默认 vector_backend="auto"
    status = mgr.ensure()          # 首次全量建索引；之后版本未变则轻量快扫
    print(status.state, status.files_indexed, status.size_bytes)

    resp = mgr.search("IndexManager", mode="hybrid", top_k=5)
    for hit in resp.results:
        print(f"{hit.path}:{hit.start_line}-{hit.end_line}", hit.sources)
    print("degraded:", resp.degraded)
```

启用向量通道（需已安装 `chromadb` 且配置 `SILICONFLOW_API_KEY`）：

```python
import os
from openhands.sdk.retrieval import IndexManager, LLMEmbedder

embedder = LLMEmbedder(api_key=os.environ["SILICONFLOW_API_KEY"])  # 默认 bge-m3/1024
with IndexManager.open(
    "/abs/path/to/repo",
    embedder=embedder,
    vector_backend="chroma",     # 或 "auto"
) as mgr:
    mgr.ensure()
    resp = mgr.search("query", mode="hybrid", top_k=5)
    print(resp.degraded)         # 向量已接入时通常为 None
```

### 方式 B：REST 端点

```bash
BASE="http://127.0.0.1:8000"
REPO="/abs/path/to/repo"

# 1) 建立/确保索引（首次会全量构建）
curl -sS -X POST "$BASE/api/retrieval/index/ensure" \
  -H "Content-Type: application/json" \
  -d "{\"workspace\": \"$REPO\", \"force\": false}"

# 2) 查看状态（files_indexed / state / size_bytes / channels）
curl -sS "$BASE/api/retrieval/index/status?workspace=$REPO"

# 3) 检索（mode 可选 hybrid/lexical/vector/graph）
curl -sS -X POST "$BASE/api/retrieval/search" \
  -H "Content-Type: application/json" \
  -d "{\"workspace\": \"$REPO\", \"query\": \"IndexManager\", \"mode\": \"hybrid\", \"top_k\": 5}"

# 4) 需要强制全量重建时
curl -sS -X POST "$BASE/api/retrieval/index/rebuild" \
  -H "Content-Type: application/json" \
  -d "{\"workspace\": \"$REPO\"}"

# 5) 中止重建
curl -sS -X POST "$BASE/api/retrieval/index/rebuild/cancel" \
  -H "Content-Type: application/json" \
  -d "{\"workspace\": \"$REPO\"}"
```

建索引成功后，`ls <REPO>/.pulsecode/index` 应能看到 `manifest.json`、`filelist.db`、
`lexical.sqlite`、`graph.json`（以及启用 Chroma 后的 `vectors/`）。首次构建耗时随
文件规模增长（5000 文件量级约 2–3 分钟），此后增量在数百毫秒级。

---

## 10. 故障排查

通用排查顺序：先看 `state` 与 `last_error`（`GET /index/status`），再看响应
`degraded`，最后决定 `ensure` 还是 `rebuild`。

### 10.1 索引不进去 / 状态一直 `absent`

- **现象**：`GET /index/status` 返回 `state=absent`，`files_indexed=0`。
- **排查**：确认 `ensure` 是否成功；`last_error` 是否非空；目录是否可写。
- **处理**：`POST /index/ensure`（必要时 `force=true`）；看服务端日志是否有
  `INDEX_IO_ERROR`。

### 10.2 `state=ready` 但检索命中为空

- **现象**：状态正常但 `search` 返回空 `results`。
- **排查**：
  - 是否刚删过 `lexical.sqlite`（D4 场景）？此时 `ensure` 会因
    `_backend_lost_data` 触发全量重建；若状态因其它路径未跑 `ensure`，手动
    `rebuild`。
  - `query` 是否全是符号（清洗后无 `\w+` 词项）——这类查询恒为空。
  - 是否命中被过滤的文件（超 1 MiB、`.env`、二进制、软链、硬排除目录）。
- **处理**：`POST /index/rebuild` 强制全量重建后重试。

### 10.3 索引体积异常增大

- **现象**：`.pulsecode/index` 体积远大于源码，或 `size_bytes` 异常。
- **排查**：`status.algo_version` 是否仍是旧版本（旧算法体积更大）；`vectors/` 是否
  因大量向量膨胀；`graph.json` 是否异常。
- **处理**：升级到当前 `ALGO_VERSION=3` 后 `ensure` 会自动全量重建；或
  `POST /index/rebuild`。

### 10.4 `NEEDS_PROJECT_DIR`（409）

- **现象**：ensure/status 返回 409，code=`NEEDS_PROJECT_DIR`。
- **原因**：工作目录不是 Git 仓库，且未登记为项目目录。
- **处理**：在 workspaces.json 中把该目录（或其父目录）登记为 workspace，或改用
  Git 仓库工作目录。`BARE_REPO`（bare 仓库无工作树）同样映射到此 409，需指向非 bare
  的检出目录。

### 10.5 向量 `unavailable` / `degraded`

- **现象**：`channels.vector=unavailable`，或 `search.degraded` 含 `vector: ...`。
- **排查**：
  - 运行进程的 venv 内能否 `import chromadb`（嵌入式 PersistentClient，不依赖外部
    服务）；
  - 是否设置了 `SILICONFLOW_API_KEY`；
  - **注意**：REST 端点路径当前不注入 embedder，恒为 `NullEmbedder`（见 §5），
    该路径下向量不可用属预期。
- **处理**：如需向量召回，改用 SDK 脚本显式传入 `LLMEmbedder` +
  `vector_backend="chroma"`；否则接受两路（词法+图）融合结果。

### 10.6 重建中发起检索（`building` / `INDEX_NOT_READY`）

- **现象**：重建期间 `state=building`；若索引从未建立过（`absent`），检索返回 409
  `INDEX_NOT_READY`。
- **排查**：`GET /index/status` 看 `state`。
- **处理**：等待重建完成；或 `POST /index/rebuild/cancel` 中止后重试。

### 10.7 `GITIGNORE_UNWRITABLE`（500）

- **现象**：建索引报 `INDEX_IO_ERROR`，日志提示无法确保 `.gitignore` 忽略索引目录。
- **原因**：`.gitignore` 不可写，或 `git check-ignore` 未生效。
- **处理**：修复 `.gitignore` 写权限/内容；确需继续时设
  `OH_RETRIEVAL_ALLOW_UNIGNORED=1` 降级为仅索引已跟踪文件。

### 10.8 手动清理重来

删除整个 `<REPO>/.pulsecode/index` 目录后再 `ensure`，会视为「清单缺失」触发全量
重建；重建采用旁路临时目录构建 + 原子替换，失败保留旧索引。

---

## 11. 前端检索面板（待 T25）

（待 T25 面板定稿后补充）

本节将在前端检索面板（Agent Canvas UI，独立前端仓）定稿后补全。预计覆盖要点：

- **检索入口**：抽屉新增「检索」tab，输入查询、选择 `mode`（hybrid/lexical/vector/graph）
  与 `top_k`。
- **结果展示**：`path:start_line-end_line` + `score` + `sources`（lexical/vector/graph
  来源标记）；点击结果跳转到文件并高亮对应行区间。
- **状态页**：设置页展示索引状态（`files_total`/`files_indexed`/`mode`/`degraded`/
  `channels`），提供「重建」「取消重建」按钮。
- **降级提示**：当 `degraded` 非空（如向量不可用）时在界面上给出说明。

> 面板调用约定以 T24 `RetrievalClient`（`clients/typescript`）与 §8 端点为准；
> 待 T25 定稿后替换本节占位内容。

---

## 12. 与历史记录的差异

以下三点以**代码为准**，与任务书或早期 changelog 文字记录不一致，特此说明：

1. **`ALGO_VERSION` 当前为 `3`**（不是任务书写的 `2`，也不是 changelog T30 行的
   「1→2」）。`6754df1b1`（ext_id BLOB + relpath UNINDEXED）已将 `2→3`，但该行
   changelog 未同步。本文档按代码记 **3**。
2. **`OH_RETRIEVAL_VECTOR_BACKEND` 环境变量不存在**。向量后端由
   `IndexManager.open(vector_backend="auto"|"memory"|"chroma")` 参数控制，默认
   `auto`。任务书要求的该「环境变量开关」未实现，请勿依赖。
3. **向量目录名为 `vectors/`**（不是 `chroma/`）；且 REST 端点路径当前未注入
   embedder，向量通道在 REST 路径默认不可用（详见 §5）。

> 现有真实环境变量为：`OH_RETRIEVAL_ALLOW_UNIGNORED`、`PULSECODE_RETRIEVAL_TRIGGERS`、
> `SILICONFLOW_API_KEY`。

---

## 13. 环境变量与关键常量速查

### 环境变量

| 变量 | 作用 | 默认 |
|---|---|---|
| `OH_RETRIEVAL_ALLOW_UNIGNORED` | `=1` 时，`.gitignore` 忽略规则无法生效也降级建索引（仅索引已跟踪文件） | 未设置（默认拒绝） |
| `PULSECODE_RETRIEVAL_TRIGGERS` | 会话触发矩阵总开关；`0/false/no/off` 关闭 | `1`（开启） |
| `SILICONFLOW_API_KEY` | `LLMEmbedder` 的远程 embedding 密钥（bge-m3） | 未设置（则用 `NullEmbedder`） |

### 关键常量

| 常量 | 值 | 位置 |
|---|---|---|
| `SCHEMA_VERSION` | 1 | `manifest.py` |
| `ALGO_VERSION` | 3 | `manifest.py` |
| `LOCK_TIMEOUT_SECONDS` | 30.0 | `manager.py` |
| `IndexManager` 重建状态 | `building` | `index_service.py` |
| `RetrievalTriggerController.ENSURE_TIMEOUT_SECONDS` | 0.3 | `manager.py` |
| `RetrievalTriggerController.TERMINAL_DEBOUNCE_SECONDS` | 2.0 | `manager.py` |
| `STALE_REFRESH_DEBOUNCE_SECONDS` | 0.2 | `manager.py` |
| `DEFAULT_RRF_K` / 权重 | 60 / lexical 1.0、vector 1.0、graph 0.5 | `fusion.py` |
| `DEFAULT_EMBEDDING_MODEL` / `DIM` | `bge-m3` / 1024 | `vector.py` |
| `DEFAULT_EMBED_BATCH` / `TIMEOUT` / `RETRIES` | 32 / 30.0s / 3 | `vector.py` |
| `MAX_FILE_BYTES` / `DEFAULT_MAX_FILES` | 1 MiB / 50,000 | `file_enum.py` |
| `DEFAULT_WINDOW_LINES` / `OVERLAP` / `MAX_CHARS` | 60 / 15 / 1500 | `chunking.py` |
| 向量后端取值 | `auto` / `memory` / `chroma` | `vector.build_vector_index` |
---

## 10. 重建原子化与检索设置页（T35–T38，2026-12-04）

### 版本目录 + current 指针

索引正文写入 `<项目根>/.pulsecode/index/v-<毫秒时间戳>/`，`index/current` 是极小的指针文件，记录当前活动版本目录名。

```
<项目根>/.pulsecode/index/
├── current            # 指向活动版本目录名，如 v-1796385578266
├── v-1796385578266/   # 活动版本：manifest.json / filelist.db / lexical.sqlite / graph.json / vectors/
└── v-<older>/         # 旧版本（保留最近 1 个供回滚，更旧的惰性清理）
```

- `IndexManager.open()` 读 `current` 决定活动目录；无 `current`（旧扁平索引）时把 `index/` 本身当活动目录（向后兼容），一次 `rebuild` 后迁移为版本目录。
- `rebuild()` 在 `v-<new>/` 完整构建，成功后**只原子替换 `current`**（`current.tmp` → `os.replace`）。失败/取消时 `current` 不变，旧索引继续 `ready`。
- 由于不再 rename 正被占用的索引文件，Windows 下即使另一实例持有旧版本 `filelist.db`，也不会因 `WinError 32` 破坏索引。

### 新增端点（T36）

- `POST /api/retrieval/index/ensure` 支持 `background: true`：后台构建并立即返回 `{accepted, state:"building"}`；缺省仍为同步。
- `GET /api/retrieval/index/resolve?workspace=`：只读解析，返回 `{project_root, mode, registered, exists, is_git}`，**不**打开索引、不建目录、不写 `.gitignore`。

### 设置页「检索索引」（T38）

设置 → 检索索引。工作区可用下拉（来自 `/api/workspaces`，值取 workspace id）+ 自定义绝对路径；输入下方展示 resolve 规范化根；提供「建立索引」（ensure background）与「重建索引」（rebuild）按钮，`building` 时 2s 轮询状态。

### 故障恢复：重建失败后状态 `absent`

若遇到历史 bug 留下的「manifest 被移走、新索引未换入」半截状态，恢复步骤：

1. **先停 agent-server**（释放 `filelist.db` 句柄），确认没有其它实例/进程持有该项目的 `.pulsecode/index`。
2. 查看 `index/`：若存在 `current` 指向的可用版本目录，索引即有效，只需清理残留 `tmp-rebuild/`、空 `old-*` 目录。
3. 若 `current`/可用版本目录/`manifest.json` 均缺失：删除整个 `.pulsecode/index` 目录，重启后点「建立索引」（或重新添加工作区/发消息）触发一次全量重建。索引可重建，删除不丢失源码数据。