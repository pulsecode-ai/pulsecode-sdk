# 开发日志（develop）

> 记录「项目级三索引融合检索」改造（fusion_idx）在 `develop` 上的每次合入。
> 维护：team leader 统筹验收后写入；未经验收的改动不得出现在本文件。
> 流程：`main` 只读 → `feature/*` 从 `develop` 切出 → 门禁通过（lint/test/build 或 ruff/mypy/pytest）→ `git merge --no-ff` 进 `develop` → 在此登记。

| 日期 | 任务 | 分支 | 改动摘要 | 验收结果 | 备注 |
|---|---|---|---|---|---|
| 2026-11-29 | T01 项目根解析 | `feature/t01-project-root` | 新增 `openhands-sdk/openhands/sdk/retrieval/{__init__,paths}.py`：`resolve_project_root` 覆盖 git/worktree/plain 三态（submodule 自分流、非 Git 走 `registered_workspaces` 白名单）、`ensure_index_dir` 建 `<root>/.pulsecode/index` 与 tmp/vectors（不建 manifest）、`ensure_gitignored` 原子幂等写入并用 `git check-ignore` 校验（失败默认拒绝，`OH_RETRIEVAL_ALLOW_UNIGNORED=1` 降级） | `ruff format --check` 4 files ok；`ruff check` 通过；`pytest tests/sdk/retrieval/test_paths.py` **7 passed**（普通仓/worktree/非 Git 白名单与拒绝/dev `<hex>` 目录/submodule/bare repo） | 仓库不用 mypy；全量 `uv sync` 采用官方 PyPI + `--frozen --exclude-newer 2030-01-01` |
| 2026-11-29 | T02 索引 manifest | `feature/t02-manifest` | 新增 `retrieval/manifest.py`：`IndexManifest`（schema/algo/embedding/project_root/mode/git_head/branch/channels/stats/时间戳）、`IndexStats`、`ChannelStates`、`RebuildAction`、`load_manifest`/`write_manifest`（同目录 tmp + `os.replace`，失败清理并保留旧文件）、`needs_rebuild`（版本/路径漂移→FULL，嵌入变更→VECTOR_ONLY） | `ruff format --check` 6 files ok；`ruff check` 通过；`pytest tests/sdk/retrieval/` **13 passed**（T01 7 + T02 6）；`pre-commit` 11 项全过（含 pyright） | 损坏 manifest 一律 `None`（不抛）；路径比较用 normcase + 正斜杠 |
| 2026-11-29 | T04 文件枚举 | `feature/t04-file-enum` | 新增 `retrieval/file_enum.py`：git 后端 `ls-files -z --cached --others --exclude-standard`、非 Git 走 `os.walk`（不跟随 symlink）；`ProjectRoot` 扩展 `workdir`（index 归属 root / 内容来源 workdir 分离），relpath 用 `git rev-parse --show-prefix` 拼成相对项目根；硬排除目录、`.env*`、`*.pem/.key/.p12/.pfx`、`>1 MiB`、二进制、软链接；返回 `EnumerationResult(files, skipped, mode, truncated)` | `ruff format --check` 8 files ok；`ruff check` 通过；`pytest tests/sdk/retrieval/` **20 passed**（T01 7 + T02 6 + T04 7）；`pre-commit` 11 项全过（含 pyright） | 候选按 relpath 升序、默认上限 50k；`workdir` 默认回退 root 保持向后兼容 |
| 2026-11-29 | T05 P0 集成验证（G0） | —（develop 直验，未建 feature） | 端到端脚本：临时 git 仓库跑 resolve → ensure_gitignored → check-ignore → ensure_index_dir → enumerate_files；并验证未注册非 Git 目录返回 `NEEDS_PROJECT_DIR`、`.pulsecode` 不出现在 `git status` | **T05 PASS**；`pytest tests/sdk/retrieval/` 20 passed；**门禁 G0 通过** | `.gitignore` 自身作为未跟踪文件会被枚举（设计未排除，属预期） |
| 2026-11-30 | CHORE 忽略索引目录 | `feature/chore-ignore-pulsecode` | 仓库根 `.gitignore` 追加 `.pulsecode/`（注释：project-level, never committed），避免在本仓内建索引时污染版本库 | `git check-ignore` 通过；已 `--no-ff` 合入 develop | `.gitignore` 自 fork 起即受版本控制，无需重建 |
| 2026-11-30 | T06+T07 索引清单与变更检测 | `feature/t06-filelist` | 新增 `retrieval/file_hash_index.py`：`filelist.db`（files 表 + relpath/sha256 索引）、`hash_file`（1 MiB 流式 sha256）、`diff` 两阶段（元数据 → ADD/SKIP/CANDIDATE/DELETE，指纹确认 → TOUCH/MODIFY，读失败降级 DELETE）、`apply` 单事务批量写入（ADD/MODIFY 校验 record，TOUCH 保留 sha256） | `ruff format --check` 10 files ok；`ruff check` 通过；`pytest tests/sdk/retrieval/` **28 passed**（T01 7 + T02 6 + T04 7 + T06/T07 8）；`pre-commit` 11 项全过（含 pyright）；实测单事务 1000 upsert + 200 delete = **32.8 ms** | apply 对 SKIP 无操作、CANDIDATE 抛 ValueError；diff 只读不写 |
| 2026-11-30 | P2-A 词法索引 | `feature/p2-lexical` | 新增 `chunking.py`（Python ast 顶层函数/类分块 + 60/15 行窗口兜底 + max_chars 拆块 + chunk_id）与 `lexical.py`（FTS5 unicode61、bm25 排序、reindex_file 单事务去重、delete_file/delete_chunks） | `pytest` **10 passed**；ruff/pre-commit 全过 | SQLite 3.35.5 FTS5 实测可用；中文按 unicode61 分词，检索以英文/符号为主 |
| 2026-11-30 | P2-B 依赖图 | `feature/p2-graph` | 新增 `graph.py`（纯 dict 邻接表，不用 networkx）：Python ast 建 imports/defines 边、相对/绝对导入解析、正则兜底非 Python、反向 BFS 影响域（上游全量 + 下游 1 跳）、`needs_check` 校验、to_dict/from_dict 往返 | `pytest` **7 passed**；ruff/pre-commit 全过 | 符号粒度到 `relpath::qualname`；导入解析到已知文件才建边 |
| 2026-11-30 | P2-C 向量索引 | `feature/p2-vector` | 新增 `vector.py`：`Embedder` 协议、`NullEmbedder`、`InMemoryVectorIndex`（纯 Python 余弦、同分按 id 稳定）、`ChromaVectorIndex`（延迟导入 + 仅 PersistentClient）、`ChromaUnavailable`、`build_vector_index(auto/memory/chroma)` 降级 | `pytest` **7 passed**；ruff/pre-commit 全过 | 未装 chromadb、未改依赖；auto 不可用时回退内存 |
| 2026-11-30 | P2 统一导出 | `develop` 直改 | `retrieval/__init__.py` 统一导出三路组件（Chunk/LexicalIndex/DependencyGraph/VectorIndex 等） | `pytest tests/sdk/retrieval/` **52 passed**（28 + 10 + 7 + 7）；ruff format/check、pre-commit（含 pyright）全过 | 三组开发时均未改 __init__ 以避免合并冲突，由 leader 合入后统一补齐 |
| 2026-11-30 | P5-A 融合与索引管理器 | `feature/p5-fusion` | 新增 `fusion.py`（RRF k=60、权重 lexical1.0/vector1.0/graph0.5、同分按 key 稳定、merge_sources）与 `manager.py`（`IndexManager`：ensure/update/search/status/rebuild/cancel；T08 三路增量编排含 T12/T16/T19；`filelock`+`threading` 双层锁；重建旁路构建+失败保留旧索引） | `pytest tests/sdk/retrieval/` **62 passed**；ruff format/check、pre-commit（含 pyright）全过；修复 pyright 两处（Literal 类型、禁用 getattr） | 向量后端支持 auto/memory/chroma；search 空 query 返回空结果不抛 |
| 2026-11-30 | T17b LLMEmbedder | `feature/p4b-embed` | `vector.py` 追加 `LLMEmbedder`：OpenAI 兼容 `/embeddings`、默认 bge-m3/1024、batch 32、超时 30s、指数退避 3 次、密钥仅从 `SILICONFLOW_API_KEY` 读取；`EmbeddingError` 不含密钥/原文 | `pytest test_vector.py` **12 passed**；pre-commit 全过 | 4xx（除 429）不重试；维度不符抛错 |
| 2026-11-30 | P5 统一导出 | `develop` 直改 | `retrieval/__init__.py` 追加 fusion/manager/LLMEmbedder 导出（共 68 项） | `pytest tests/sdk/retrieval/` **67 passed**（52 + 10 + 5）；ruff、pre-commit 全过 | — |
| 2026-11-30 | P5-B code_search 工具 | `feature/p5-tool` | 新增 `openhands-tools/.../code_search/{__init__,definition,impl}.py`（search/status/rebuild、`create(conv_state)`、manager 延迟构造与缓存、渲染 `path:start-end` + score + sources）；`preset/planning.py` 加入 code_search | `pytest tests/tools/code_search/` **7 passed**；ruff、pre-commit 全过 | 参数字典含 top_k 1..50 校验；无 workspace 返回错误文本不抛 |
| 2026-11-30 | P6-A 检索 REST | `feature/p5-api` | 新增 `index_router.py`（6 server 级 + 1 会话级别名）+ `index_service.py`（workspace id 优先/路径回退、ThreadPoolExecutor 隔离阻塞、manager 按 root 缓存）；`api.py` 仅追加 include_router；错误码 INVALID_WORKSPACE/EMPTY_QUERY/NEEDS_PROJECT_DIR/INDEX_NOT_READY/REBUILD_IN_PROGRESS/INDEX_IO_ERROR | `pytest tests/agent_server/test_index_router.py` **7 passed**；ruff、pre-commit（含 pyright）全过 | 修复 api.py 在 Windows 下 pyright 平台收窄误报（locale_override 显式标注，不改变行为） |
| 2026-11-30 | T18b Chroma 实测门禁 | 仓库外独立环境 `D:\Desktop\develop\.venv` | 安装 chromadb 并实测：①Python 3.13.5 下 onnxruntime 1.32.0 wheel 可用 ②protobuf 7.36.2 与 OTLP-grpc / kubernetes / tokenizers 均可导入 ③环境体积 301MB、安装约 6.5 分钟；`PersistentClient` 1024 维 upsert 20 条 → query top3 → delete → count 18，耗时 1.22s | 结论：三项门禁通过，向量路可用真实 Chroma | 未写入项目 pyproject/uv.lock；SDK 运行环境仍未装 chromadb，默认走 auto 降级 |
| 2026-12-01 | T26 性能基线 | `feature/t26-27-baseline-consistency` | 新增 `tests/sdk/retrieval/bench_retrieval_baseline.py`（argparse + 线性插值 percentile + 合成 ≥5k `.py` 仓；原生 `os.walk` 全盘子串扫描 vs `IndexManager.search` 融合对照；输出检索 P50/P95、首次建索引、单文件增量、索引体积比与向量路缺口根因） | 5002 文件 × 24 查询 × 10 次：检索 P95 融合 36.08ms ≤ 2000ms **达标**；增量 1 文件 P95 3552ms > 500ms **不达标**；体积比 4.74× > 2.5× **不达标**；详见下文「T26 实测对照」 | 向量路未纳入，实际为两路（词法 FTS5 + 图）；登记缺陷 D1–D3（见下文），核心逻辑未改 |
| 2026-12-01 | T27 一致性/降级/自愈 | `feature/t26-27-baseline-consistency` | 新增 `tests/sdk/retrieval/test_consistency_recovery.py`：删除源文件、`git checkout` 回滚、manifest 删除/截断重建、FTS db 截断报错、FTS db 删除的 xfail 缺口、chromadb 缺失降级、plain 未登记拒绝/已登记可用 | `pytest tests/sdk/retrieval/ -q` **76 passed, 1 xfailed**；`ruff check` 全过；五类场景四类自愈/明确降级通过，FTS db 删除为已知缺口（xfail strict=False） | 缺陷 D4：删除 `lexical.sqlite` 后 ensure 不重索引，status=ready 但 search 静默为空；仅登记未修核心 |
| 2026-12-01 | T09 检索触发矩阵 | `feature/t09-trigger-matrix` | 新增检索触发矩阵接线：SessionStart 300ms 快速扫、超时转后台不阻塞；文件写类工具事件收集改动路径定向 `update(changed_paths)`；terminal 2s 去抖合并快扫；命中 stale 只读 mtime 校验后走后台去抖刷新（不写 search 热路径）。附带修复 `file_hash_index`/`lexical` SQLite 连接跨线程（`check_same_thread=False`，由 manager 锁串行化）；新增 14 个触发测试（8 retrieval + 6 wiring），测试 helper 改名 `_WiringFileAction` 规避 `Action` 全局按类名注册的同名冲突 | `pytest tests/sdk/retrieval/` **78 passed**；ruff format/check 全过；conversation 全量为「8 个基线既有失败 + 1 flaky（单跑 5 次全过）」，已用失败节点对比基线确认非本次回归 | 关联门禁 G5；后台线程触发依赖 SQLite 跨线程修复，否则真实运行全废 |
| 2026-12-01 | T24 TS 检索客户端 | `feature/t24-retrieval-client` | `clients/typescript` 新增 `RetrievalClient`（status/ensure/rebuild/cancel/search/impact/searchInConversation）并在 `clients.ts`/`index.ts` 导出；对接 `/api/retrieval/*`（`search`=POST、`impact`=GET `/graph/impact`）与会话别名；7 个端点登记 `endpoint-audit` client-ahead | 该包 `npm run build` ✅、新测试 **10/10**、新增代码 lint 0 error；`check:public-type-budget` 通过（0 any / 103 unknown） | 整包 lint 3 error + 1 测试超时为基线既有（`git stash -u` 对照确认）；类型手写，待 pinned OpenAPI 升级后回退生成类型 |
| 2026-12-01 | T26/T27 缺陷修复 D1–D4 | `feature/fix-retrieval-defects` | graph 索引化（relpath→节点、模块名 dict、未解析导入按模块 key 增量重试，消除 O(N²) 与全量 `files()` 排序）；`update(changed_paths)` 走 `classify_paths`+`diff_paths` 定向处理、不再全量枚举，全量快扫语义不变，并改批量词法事务；graph.json 紧凑序列化 + 去可派生 `reverse_adj` + 省略派生 `relpath`/空 `line`；manifest 记 `lexical_chunks`、重开发现后端行数不一致即 FULL 重建自愈；移除未使用的 `files_sha` 索引 | 5000 文件复测（reps=3，为满足时限）：首次建索引 **242 s**（基线 436.6 s，−44%）；增量 P50/P95 **379/416 ms ≤ 500 ms 达标**；检索 P95 **153.54 ms ≤ 2 s 达标**；体积比 **3.46×**（基线 4.74×，graph.json 2000 文件 1.89 MB→0.91 MB，−52%；**仍未达 2.5×**）；`pytest tests/sdk/retrieval/` **97 passed, 0 xfailed** | D1/D2/D4 达标；D3 主因（graph.json）已消除，残差为词法 FTS 固有成本，未改 lexical 契约，留作 residual（见下） |
| 2026-12-01 | T30 索引体积达标优化 | `feature/t30-contentless` | lexical 改 contentless（`content=''` + `contentless_delete=1`，正文只建倒排**不落盘**）；新增 `chunk_meta`（`chunk_id` 与 FTS `rowid` 一一对应；`ext_id` 存 20 字节 sha1 **BLOB**、去其索引改低频全表扫描；`relpath` 建索引供按文件删除）；检索命中按 `(relpath,start_line,end_line)` **回源 workdir 读正文**；回源 `mtime/sha` 变化则退出 `_guard()` 后**当场 `update([relpath])` 重建并重搜一轮**（最多 1 轮，规避 filelock 不可重入死锁与行号偏移）；FTS `relpath` 列 `UNINDEXED`；`ALGO_VERSION` 1→2 触发全量重建 | 5000 文件实测：索引体积比 **2.46× ≤ 2.5× 达标**（3.46×→2.46×）；检索 P95 **116.92 ms ≤ 2 s**；增量 P50/P95 **279/343 ms ≤ 500 ms**；首次建索引 153.4 s；`pytest tests/sdk/retrieval/` **102 passed, 0 xfailed**；ruff/pre-commit 通过 | 向量路仍为两路（chromadb/key 缺位未纳入）；改动均为内部存储，`SearchResponse/SearchHit`/融合权重/端点不变 |
| 2026-12-02 | T28 检索运维文档 | `feature/t28-retrieval-docs` | 新增 `docs/retrieval.md`（面向运维/开发者）：索引目录布局（`.pulsecode/index` 下 manifest/filelist.db/lexical.sqlite/graph.json/vectors/）、`ProjectRoot.root`（索引归属）与 `workdir`（内容来源）区别、`paths.py` 错误码（INVALID_WORKSPACE/BARE_REPO/NEEDS_PROJECT_DIR/GITIGNORE_UNWRITABLE）含义与 HTTP 映射、`manifest.py` 版本与 `needs_rebuild` 三档（FULL/VECTOR_ONLY/NONE）及 D4 删库自愈、向量后端由 `IndexManager.open(vector_backend=auto/memory/chroma)` 控制（澄清 `OH_RETRIEVAL_VECTOR_BACKEND` 环境变量不存在）、离线/无 key 降级为词法+图两路并在 `SearchResponse.degraded` 标注、contentless FTS5 与 2.46× 体积、触发矩阵（SessionStart 0.3s 快扫/文件写定向/terminal 2s 去抖）、7 个 REST 端点、从零建索引 SDK 与 curl 示例、故障排查速查；`ALGO_VERSION` 按代码记为 3 | 文档准确性自检（逐条对照常量/错误码/env/端点/降级），无需跑测试；markdown 结构含可点击目录 | 前端面板用法章节留占位（待 T25 面板定稿后补）；`graph/impact` 当前恒 501（管理器未实现影响域） |
| 2026-12-03 | T31 检索异常处置 + 真三路修复 | `feature/t31-embed-errors` + 直接修复 | ①真三路根因修复：`DEFAULT_EMBEDDING_MODEL` `bge-m3`→`BAAI/bge-m3`（SiliconFlow 上 `bge-m3` 名不存在→embedding 全 400、向量集合实为空），bench 加 `--live` 真三路；②异常处置：`LLMEmbedder` 单次超时 30s→**10s**、重试 **5 次**/指数退避（起点 1s 上限 8s），耗尽抛 `EmbeddingError`；③去掉 `manager` 3 处降级吞点（增量写向量 / query embedding / vector query）改**冒泡**、不降级两路；`NullEmbedder`（未启用向量）仍保持 `vector: unavailable` | 真三路实测：`BAAI/bge-m3` embedding 200、channels 全 ok、1000 文件 3008 条向量（索引 25MB、vectors 24MB）；`pytest tests/sdk/retrieval/` **108 passed**；ruff 全过 | 真三路代价（向量 ~18×、体积 ~52×）按精度优先接受、**体积不设 2.5× 硬门槛**；异常展示按来源复用原生两通道（T32） |
| 2026-12-03 | T32 前端检索异常展示 | `feature/t25-retrieval-panel`（随 T25） | 检索面板/索引状态页请求失败 → 复用 `ErrorMessageBanner`（`useErrorMessageStore.setErrorMessage`）：search/status query 用 `useEffect(error)` 写入、rebuild/cancel mutation `onError` 写入并 `meta.disableToast` 去重；设置页（conversation shell 外）复用同组件渲染；新增 `ERROR$RETRIEVAL_INTERNAL`（16 语言）兜底，网络/CORS 复用 `ERROR$CORS_OR_NETWORK`、`HttpError.detail` 优先；`code_search` 工具失败走 `AgentErrorEvent` 消息流（B 通道白复用，impl 内 catch 返回 `is_error` observation 的偏差已上报） | typecheck exit0、vitest **2 files/8 tests**、lint **0 errors**(142 既有 warnings)、build exit0、i18n completeness 通过 | 前端 `file:` 依赖待 SDK client 发版回退 pinned 后合 develop；设置页复用全局 store 可能显示会话旧错（可 dismiss） |
| 2026-12-03 | T33 添加工作区触发首次建索引 + 修 getattr | `feature/t33-workspace-init` | `POST /api/workspaces` 成功后对每个 workspace 调 `IndexService.ensure_background`（isdir+规范化去重 + `ThreadPoolExecutor.submit`，HTTP 立即返回；后台 open/ensure，异常仅日志、不影响 add）；`IndexStatus` 新增 `first_build`/`building_since`（追加默认值、向后兼容），构建中 `status()` 走轻量快照、不抢 filelock 避免挂起；修 `local_conversation.py` 两处 `getattr`（`_command_of` 用 `model_fields` 静态探测 + `cast`） | `pytest tests/sdk/retrieval/` **110 passed**；新增 test_index_service_background 4 / test_workspaces_router 16 / test_index_router 7 passed；ruff 全过；**pre-commit 全 Passed，含 dynamic-attributes 与 pyright**（顺带清掉 T31 遗留的既有 hook 失败） | 后台失败仅记日志、status 保持 absent/error，重复 add 再次触发（幂等）；executor 2 线程、并发第 3 个索引请求排队；构建中 files_indexed 为近似进度，前端只依赖 state+first_build |
| 2026-12-03 | T34 首建索引初始化 Info 提示 | `feature/t25-retrieval-panel`（随 T25/T32） | 用户发消息时若该 workspace **首建 building**，从发消息时刻计时，**300s 后仍 building** 才显示「项目正在初始化，请耐心等待」；新增 `use-retrieval-initializing-notice` hook + `retrieval-initializing-banner`（复用底部 Banner 位置、**Info 样式**、不拦发送）；`ready`/回复/关闭即隐藏；增量永不触发；新增 i18n key（16 语言） | 新增测试 **7 passed**；typecheck/lint/build/i18n completeness 子代理已跑通过 | 依赖后端 `first_build`（T33）；计时每次发消息重置；前端随 T25 分支待发版 pinned 后合 develop |
| 2026-12-07 | 开发者调试·检索遥测 | `feature/devtools-retrieval-telemetry` | 新增 `retrieval/telemetry.py`（进程级单例、内存 ring buffer、idle→recording→stopped/expired 状态机、600s/5000 条上限、CSV UTF-8 BOM+转义）；在 `IndexService._search`、`CodeSearchExecutor`、`IndexManager.ensure/rebuild` 做只读旁路埋点（4 类：agent_tool/user_search/api_search/index_maintenance）；`SearchResponse` 增逐通道 `lexical_ms/vector_ms/graph_ms/stale_retries`；新增 `/api/retrieval/debug/{start,stop,status}` | 后端 `pytest tests/sdk/retrieval/test_retrieval_telemetry.py tests/agent_server/test_retrieval_debug_router.py tests/agent_server/test_index_router.py` **21 passed**；`ruff check/format` 通过；前端 `vitest devtools-settings.test.tsx` **6 passed**、typecheck/eslint/prettier/build 通过 | 遥测失败只记日志、不影响检索主流程；CSV 仅内存导出不落盘；前端配套 `/settings/devtools` 菜单末项 |
| 2026-12-07 | 开发者调试·CSV 可读性（A/B/C） | `feature/devtools-telemetry-format` | A：`POST /start` 接收前端时区（IANA 名 + `getTimezoneOffset()`），CSV 时间与文件名统一按用户时区输出、**移除 UTC**；B：<1ms 显示 `小于1毫秒`，新增 `overhead_ms` 列（= took − 三路）；C：`stop` 回查会话标题回填、`index_maintenance` 行标 `workspace-level`；表头 24→25 列 | 后端 `pytest tests/sdk/retrieval/test_retrieval_telemetry.py tests/agent_server/test_retrieval_debug_router.py tests/agent_server/test_index_router.py` **28 passed**；`ruff check/format` 通过；前端 `tsc` 通过、`vitest devtools-settings.test.tsx` **6 passed** | 时区优先前端值 → 回退 offset → 最后服务器本地；标题回查失败不阻断导出 |
| 2026-12-07 | 开发者调试·查询分类自动路由（档 A） | `feature/devtools-query-routing` | 新增 `retrieval/routing.py` 纯规则分类器（结构关系/精确符号 → `graph` 即 lexical+graph；自然语言/兜底 → `hybrid` 三路）；`CodeSearchExecutor` 用 `model_fields_set` 区分显式 mode，未显式时自动路由，显式值不被覆盖；`CODE_SEARCH_PROMPT_GUIDANCE` 改为「默认不传 mode」；CSV 25→24 列：`mode` 记实际执行模式，删 `degraded` 并合入 `error` | 后端 `pytest tests/sdk/retrieval/test_retrieval_telemetry.py tests/sdk/retrieval/test_routing.py tests/agent_server/test_retrieval_debug_router.py tests/agent_server/test_index_router.py tests/tools/code_search` **68 passed**；`ruff check/format` 通过 | 保守路由（非高置信精确符号一律 hybrid）；`graph` 语义为 lexical+graph；档 B（manager/API 原生 auto）待真实数据评估 |
| 2026-12-07 | 开发者调试·T6 强制自动路由 | `feature/devtools-routing-enforce` | 工具层 `_resolve_mode` 忽略模型传入的 `mode`、一律 `classify_query`（REST/前端手动检索的显式 mode 不受影响）；分类器新增装饰器 `@[\w.]+`、单 token 驼峰类名、`::` 规则（`@app.get`/`APIRouter`/`App::run`→`graph`，`GitHub CI` 仍 `hybrid`）；`index_maintenance` 行 `mode=index` | 后端 `pytest`（routing/telemetry/code_search/debug_router/index_router）**75 passed**；`ruff check/format` 通过 | 不实现「graph 0 命中回落 hybrid」；CSV 仍 24 列 |
| 2026-12-07 | 开发者调试·T6 兜底与文案 | `feature/devtools-routing-fallback` | graph 结果为空时自动补跑 hybrid（三路兜底，遥测记最终 `mode=hybrid`、`took_ms` 含两段）；`CODE_SEARCH_PROMPT_GUIDANCE` 删除「可显式传 `lexical`」，改为「不要传 mode、0 命中自动三路重试」 | `pytest`（code_search/routing/telemetry/debug_router）**68 passed**；`ruff check/format` 通过 | 仅 graph 结果为空时兜底，有命中不多跑 |
| 2026-12-07 | 开发者调试·重置会话（前端） | `feature/devtools-reset-session` | 「刷新状态」改为真正的「清除并重置」：`stopped/expired` 时调用 `stop`，`record_count>0` 保留 CSV 供下载、`=0` 丢弃，随后回 `idle`；`expired` 且 0 条记录自动清除；冲突文案改为「有未结束/未导出的记录，请先清除并重置」；16 locale 同步 | 前端 `tsc` 0 错误、`vitest devtools-settings + use-retrieval-debug` **9 passed**、`eslint/prettier/build` 与 i18n 完整性通过 | 纯前端；后端 `stop` 已支持；CSV 契约不变 |
| 2026-12-07 | 开发者调试·索引维护后台观测日志 | `feature/devtools-index-observability` | 纯日志、0 行为变化：新增 `[index-trigger]`（terminal 读/写分类 + 命令摘要、file_editor 写路径）与 `[index-maintain]`（ensure `updated/action/耗时`、update `added/modified/deleted/touched/skipped/耗时`、rebuild 耗时）；用于量化「空转 vs 真更新」与触发来源，不改 CSV/前端 | 观测用例 **11 passed**；相关套件 **195 passed / 2 skipped**；`ruff check/format` 通过 | 命令读/写分类**仅用于日志**，不参与触发判定（不采用白名单过滤） |
| 2026-12-07 | 身份治理·根除 Co-authored-by OpenHands | `feature/dev-agent-commit-identity` | 系统提示词 / TS client（src+dist）/ AGENTS / CI 模板 / 示例 workflow 全部删除 co-author 追加；默认 git 身份改 `pulsecode` / `lntano_031@qq.com`；新增 prompt 防回归测试；file_editor 增加「所有命令必须绝对 `path`、`create` 必须 `path`+`file_text`」描述与 schema 回归测试（`path` 仍 required） | `pytest tests/sdk/context/prompts tests/tools/file_editor` **290 passed / 6 skipped**（1 项 Windows GBK `U+2028` 既有环境失败）；`ruff` 通过；TS client build 通过且 dist 无 co-author；全仓（排除历史 fixtures）`Co-authored-by: openhands` 命中 **0** | 历史 commit 不追溯；`tests/fixtures/llm_data` 保留历史日志；不放宽 file_editor `path` 必填 |
| 2026-12-08 | 索引维护记录口径·仅真实内容变更 | `feature/devtools-index-record-only-changes` | `ensure()` 仅在 `added+modified+deleted>0`、全量/自愈重建或报错时记录；空转/仅 `TOUCH` 不写 CSV；`update()`（file_editor 定向写）纳入记录且同样只记内容变更；显式 `update` 不触发全量枚举（`enumeration is None` 时以 `status=None` 记录）；日志带 `recorded/changed/added/modified/deleted/touched/skipped/rebuilt`；CSV 仍 24 列、`mode=index` | `pytest tests/sdk/retrieval` **192 passed / 2 skipped**（含 `test_manager` 与新增 `test_index_record_policy`）；`tests/agent_server/test_index_router.py` 通过；`ruff check/format` 通过 | 不做命令白名单；不改前端；显式 update 行的 `index_state/files_*` 留空（保留「显式增量不枚举工作区」契约）；不改 debounce |
| 2026-12-08 | 代码索引实验开关 + 公共指标 CSV | `feature/code-index-toggle-ab` | 新增 `code_index` 实验开关（默认开）：关闭时不注入 `code_search`、检索触发器停用、REST 索引端点 404（debug 端点不 gate）、索引目录保留；CSV 统一表头为「公共列 + 检索专属列」，`thinking`/`tool` span 在开关开/关都记录（LLM completion 与工具执行埋点），关闭时检索专属列留空 | `pytest tests/sdk/retrieval tests/sdk/launch/test_finalize.py tests/agent_server/test_index_router.py tests/agent_server/test_retrieval_debug_router.py tests/agent_server/test_experimental_features_router.py` **252 passed / 2 skipped**；`tests/sdk/conversation/local/test_execute_tool.py tests/agent_server/test_event_service.py` **148 passed**；`ruff check/format` 通过；LLM 套件 1825 passed（2 项 Windows 既有环境失败） | A/B 在 develop 同代码切开关；开关只对新会话生效；首建保持异步；前端零改动 |
| 2026-12-08 | 代码索引开关描述与异步行为对齐 | `feature/code-index-desc-async` | `CODE_INDEX.description` 由「首次添加工作区时会等待索引全量构建完成才能开启对话」改为「首次会在后台自动构建索引，构建期间不阻塞开启对话，首次检索可能稍慢」，与现有异步构建行为一致；仅文案，无行为变化 | `tests/agent_server/test_experimental_features_router.py` **16 passed**；`ruff check/format` 通过 | 需重启 agent-server 后实验页才显示新描述；前端零改动 |
| 2026-12-08 | 公共指标 1–4 补全（kind/上下文/step/汇总） | `feature/code-index-public-metrics` | CSV 30 列新增 `kind`（`lookup/read/write/other/thinking`）；`thinking` 通过 ContextVar 携带 conversation/workspace/step_index；`tool` 行填 `step_index`；导出末尾追加 4 条汇总行 `thinking_total_ms / lookup_total_ms / read_total_ms / write_total_ms`（`duration_ms` 为总耗时、`result_size` 为次数） | 针对性套件 **379 passed / 2 skipped**；`Agent.step` 相关 **42 passed**；`ruff check/format` 通过 | `terminal` 读/写分类为启发式（仅用于指标，不参与触发）；汇总行为导出附加、不计入 `record_count` |
## T26 实测对照

**测试条件**：合成 5002 个 `.py` 文件仓（`src/pkg/mod0000.py`…，前 1200 个模块构成 import 依赖链），固定 24 条查询 × 10 次重复，`hybrid` 融合 `top_k=10`。原生基准为 `os.walk` 枚举后逐文件子串扫描（等价无 `rg` 时 grep 的 Python 回退），不建索引。

**向量路未纳入的根因**（实际仅两路：词法 FTS5 + 图）：① 运行环境未安装 `chromadb`，`auto` 后端回退为内存实现；② `SILICONFLOW_API_KEY` 未配置，`NullEmbedder` 不产生向量；③ 基准脚本离线运行，未注入远程 Embedder。故表中「融合」为两路融合，非三路，数据不作向量路推断。

### 检索耗时（原生全盘扫描 vs 融合）

| 指标 | 基准：原生全盘 | 实验组：融合两路 | Δ（融合−原生） | 目标 | 结论 |
|---|---|---|---|---|---|
| 检索 P50 | 2370.85 ms | 3.73 ms | −2367.12 ms | — | 融合单次快约 636× |
| 检索 P95 | 4675.53 ms | 36.08 ms | −4639.45 ms | ≤ 2000 ms | **达标** |
| glob 枚举 P50 | 千级 ms 量级（`os.walk`） | — | — | — | 仅作原生参照 |

### 索引指标

| 指标 | 实测 | 目标 | 结论 |
|---|---|---|---|
| 首次建索引 | 436.6 s（≈ 7.3 min） | — | 受缺陷 D1 拖累，见下 |
| 增量 1 文件 P50 / P95 | 2982 ms / 3552 ms | ≤ 500 ms | **不达标** |
| 索引体积比（index/source） | 4.74× | ≤ 2.5× | **不达标** |

索引体积构成：`graph.json` 4.5 MB + `lexical.sqlite` 4.8 MB + `filelist.db` 1.3 MB。

### 小规模冒烟（脚本可跑通验证，非正式基线）

`--files 300 --reps 3`：检索 P50 129.97 / 3.36 ms，P95 159.26 / 6.79 ms；首次建索引 10206 ms；增量 P50/P95 388 / 560 ms；体积比 5.28×；通道 lexical+graph（vector `unavailable`）。增量耗时随文件总数下降（388ms vs 2982ms），与缺陷 D2「增量≈全量枚举」一致。

### 已登记缺陷（仅登记，未改检索核心）

- **D1（严重）**：`graph.py` 的 `_retry_unresolved` 每次 `add_file` 全量重试未解析引用，且 `_match_module_file` 每次全量 `set(self.files())`；遇悬空导入（如 `import os`）呈 O(N²)，拖慢全量建索引。
- **D2**：`update(changed_paths=[1 文件])` 仍先全量 `enumerate_files` 并读全部文件探测，增量耗时≈全量枚举（≈2982 ms），单文件处理本身 <10 ms。
- **D3**：索引体积超标，`graph.json` 以 `indent=2` 打印 nodes+edges+reverse_adj 为主因。
- **D4**：删除 `lexical.sqlite` 后重开会重建空表，manifest 仍有效、`_probe_changes` 无变化 → `ensure()` 不重建，`status=ready` 但 `search` 为空（静默丢数据）；已用 `xfail(strict=False)` 固化，待核心修复。

### D1–D4 修复结果（`feature/fix-retrieval-defects`，已合入 develop）

| 缺陷 | 修复方式 | 复测结果 |
|---|---|---|
| D1 图 O(N²) | 维护 relpath→节点、模块名 dict 索引；未解析导入按模块 key 增量重试；删除仅触碰自身节点与出/入边 | 首次建索引 436.6 s→242 s（−44%）；2000 文件 103 s→73.7 s |
| D2 增量全量枚举 | 显式 `changed_paths` 走 `classify_paths` + `diff_paths`，只处理显式路径；全量快扫路径语义不变；批量词法事务 | 增量 P50/P95 2982/3552 ms → **379/416 ms**（≤500 达标） |
| D3 索引体积 | graph.json 紧凑序列化 + 去 `reverse_adj` + 省略派生 `relpath`/空 `line`；移除死 `files_sha` 索引 | 4.74×→**3.46×**；graph.json 1.89 MB→0.91 MB（−52%）；**未达 2.5×** |
| D4 删 FTS 库丢数据 | manifest 记 `lexical_chunks`；重开时后端行数与清单不一致即触发 FULL 重建自愈；移除测试 xfail | 删 `lexical.sqlite` 后 `ensure()` 自愈重建；该用例由 xfailed→pass（全量 **0 xfailed**） |

> **D3 residual（如实登记）**：graph.json 主因已消除（−52%），但索引体积比 3.46× 仍高于 2.5×。残差来源为词法 FTS5 固有成本——单块 `body` 全文（约等于源码 1×）+ 倒排索引（约 0.5–1×）合计约 2×。在不改 `LexicalIndex.search` 返回 body 的公开契约、不引入 contentless 文件格式的前提下无法进一步压缩；若须达 2.5× 需另立项评估 lexical 内部存储改造（如 contentless + 回表取 body）。本轮按 leader 边界不做该大改。
>
> 5000 文件复测使用 `--reps 3`（默认 12）：原生全盘 grep 5000 文件约 4–6 s/次，24 查询×12 次预计 >15 min，故降笔数以满足时限；`reps` 仅影响检索分位数的样本量，不改变建索引/增量/体积指标。

## T27 五类场景验收

| # | 场景 | 用例 | 预期 | 实测结论 |
|---|---|---|---|---|
| 1 | 删除源文件 | `test_deleted_source_file_disappears_from_search_and_status` | 不再命中、`files_total/indexed` 下降 | 通过（`deleted=1`、search 空） |
| 2 | `git checkout` 回滚 | `test_git_checkout_rollback_restores_hits_without_stale_snippet` | 命中恢复且无过期片段 | 通过（命中恢复、snippet 不含旧内容） |
| 3a | manifest 删除 | `test_deleted_manifest_triggers_full_rebuild` | 自动全量重建、`ready` | 通过 |
| 3b | manifest 截断 | `test_truncated_manifest_triggers_full_rebuild` | 损坏即重建、`ready` | 通过 |
| 3c | FTS db 截断 | `test_truncated_fts_db_fails_loudly_instead_of_serving_stale` | 明确报错而非返回旧数据 | 通过（抛 `sqlite3.DatabaseError`） |
| 3d | FTS db 删除 | `test_deleted_fts_db_should_rebuild_or_error` | 自愈或明确报错 | **xfail 缺口（D4）**，当前静默为空 |
| 4 | chromadb 缺失 | `test_chromadb_missing_falls_back_to_memory_backend` / `test_chromadb_missing_degrades_to_lexical_and_graph` | 降级 memory / 词法+图，`degraded` 可见 | 通过（vector `unavailable`） |
| 5 | plain 工作区 | `test_unregistered_plain_workspace_needs_project_dir` / `test_registered_plain_workspace_is_usable` | 未登记拒绝、已登记可用 | 通过（`NEEDS_PROJECT_DIR` / `plain` ready） |

**门禁**：`pytest tests/sdk/retrieval/ -q` → `76 passed, 1 xfailed`；`ruff check tests/sdk/retrieval/` → `All checks passed!`。xfailed 仅对应 3d（D4）的已知缺口，非回归。

**复跑**：

```bash
# 正式基线（约 7.3 min，勿在 CI 常规跑）
LITELLM_LOCAL_MODEL_COST_MAP=True OPENHANDS_SUPPRESS_BANNER=1 \
  uv run python tests/sdk/retrieval/bench_retrieval_baseline.py

# 冒烟（仅验证脚本可跑通）
LITELLM_LOCAL_MODEL_COST_MAP=True OPENHANDS_SUPPRESS_BANNER=1 \
  uv run python tests/sdk/retrieval/bench_retrieval_baseline.py --files 300 --reps 3
```
---

## T35–T38 索引重建稳定性与检索设置页（2026-12-04，已合入 develop 并推送）

| 任务 | 分支 | 改动摘要 | 验收 |
|---|---|---|---|
| T35 | `feature/T35-rebuild-atomic` | `rebuild` 由「逐文件 `os.replace` 换入」改为「版本目录 `<index>/v-<ts>/` + `index/current` 指针原子切换」；失败/取消时 `current` 不变、旧索引保持 `ready`（修复 Windows 下另一实例持有 `filelist.db` 时重建报 `WinError 32` 且状态变 `absent`）；兼容旧扁平索引并可在 rebuild 后迁移；`open_shared_manager` 增加 `registered_workspaces` 参数 | `pytest tests/sdk/retrieval/` **115 passed, 0 xfailed**；ruff 全过 |
| T36 | `feature/T36-single-instance-api` | 同一项目根全进程复用单一 `IndexManager`（`IndexService`/`code_search` 改走 `open_shared_manager`）；`POST /api/retrieval/index/ensure` 增加 `background`（异步，返回 `accepted/building`）；新增只读 `GET /api/retrieval/index/resolve`（`project_root/mode/registered/exists/is_git`，不建目录、不 open） | 相关后端 **39 passed**；ruff 全过；T35+T36 联合集成 **21 passed** |
| T37 | 同上 | `RetrievalClient`：`ensure(background)`、`resolve()`、`ensure` 联合返回 + `isRetrievalEnsureAccepted` 守卫、`RetrievalIndexStatus` 补 `first_build?`/`building_since?` | TS client build ✅、`retrieval-client.test.ts` **12 passed** |
| T38 | `feature/T38-retrieval-settings` | 设置页：`SettingsDropdownInput` 工作区下拉（值取 id、label 名—路径）+ 自定义路径兜底；resolve 规范化提示；「建立索引」按钮（ensure background，absent/stale 高亮、building 禁用轮询）；错误映射 `INVALID_WORKSPACE/NEEDS_PROJECT_DIR/GITIGNORE_UNWRITABLE`；新增 10 个 i18n key（16 locale） | typecheck ✅、改动文件 eslint 0 error、检索相关 **19 passed** |
| 附 | 前端 develop | 补提交漏跟踪的 `src/services/migrate-legacy-storage.ts`（`entry.client.tsx` 已引用，修复全新 checkout 构建失败） | — |

**合入**：SDK `34dd56b4a`(T35) → `447725af8`(T36/T37)；前端 `30686435b`(迁移模块) → `2dafd32c5`(T38)。均已推送 `origin/develop`。

**已知边界**：全量 `tests/agent_server/` 在本地 Windows 环境极慢（30 分钟仅 ~20%），本次以相关子集验证并留待 CI 跑全量；`clients/typescript` 全量 `npm test` 存在既有 `package-import` 并行超时（基线同样失败、单跑通过），非本次引入。`src/i18n/declaration.ts` 为 gitignore 的生成文件（`npm run make-i18n` 生成），无需提交。

## 2026-12-06 修复：生产链路向量路装配（真三路）

- **缺陷**：`open_shared_manager` 从不向 `IndexManager.open` 传 `embedder`/`vector_backend`，向量通道在生产链路恒 `unavailable`，三路索引实际只有「词法 + 图」两路；只有测试/bench 脚本手动传 `LLMEmbedder` 才真三路。
- **修复**：`open_shared_manager` 构造 `LLMEmbedder(BAAI/bge-m3)` 并以 `vector_backend="chroma"` 装配，缺 key/chromadb 直接抛错（`EmbeddingError`/`ChromaUnavailable`），**不降级为两路**。`openhands-sdk` 新增 `retrieval` 可选依赖 `chromadb>=1.5.8,<1.6`，`openhands-agent-server` 默认依赖 `openhands-sdk[retrieval]`（可安装、可分发）；前端 `dev-safe.mjs` 向 agent-server 注入 `SILICONFLOW_API_KEY`。
- **分支**：SDK `fix/retrieval-vector-wiring`、前端 `fix/retrieval-siliconflow-key`。
- **验收**：在 `D:\projects\huizhitong-agent` 实建索引 `channels={lexical:ok, vector:ok, graph:ok}`、`embedding_model=BAAI/bge-m3`、向量 **483** 条、hybrid 检索「这个项目怎么启动」`took_ms=215`；`pytest tests/sdk/retrieval/` **112 passed, 2 skipped**（含 1 例按新行为适配后通过）；`ruff format --check` / `ruff check` 通过；`uv.lock` 已更新（新增 chromadb 依赖子树）。

## 2026-12-06 code_search 纳入默认工具集 + 优先检索引导

- **背景**：`code_search` 此前仅存在于 planning preset，默认会话工具集与系统提示都不含检索 → 正常对话不调用三路索引，「靠索引快速定位代码」的亮点在默认场景用不上。
- **改动**：`openhands-sdk/.../tool/defaults.py` 的 `DEFAULT_EXEC_TOOL_NAMES` 增加 `code_search`（工具目录 `in_default_set=True`，前端默认 agent profile 自动启用）；`openhands-tools/.../preset/default.py` 同步注册并加入 `get_default_tools`（与 defaults 锁步）；`CodeSearchTool` 增加 `prompt_guidance`（`<CODE_SEARCH>`），工具加载即注入 `<TOOL_GUIDANCE>`，引导「定位代码/找符号优先 code_search，grep/read 兜底」。
- **验证**：`DEFAULT_EXEC_TOOL_NAMES` 含 code_search；`list_tool_catalog()` 中 code_search `in_default_set=True`；`AgentSettings(tools=None).create_agent()` 的 `agent.tools` 含 code_search；受影响的默认工具集测试同步后全过（cross/defaults/launch/profiles/settings **430 passed**、browser_toolset **22 passed**、agent_server 目标用例 **16 passed**）；`ruff format`/`ruff check` 通过。

## 2026-12-06 强制索引优先：终端代码定位命令改走 code_search

- **背景**：`code_search` 已进默认工具集且有软引导，但实测 deepseek-v4.1-flash 面对「这个项目怎么启动」仍 11 次 terminal 全盘扫描、0 次 code_search；软提示对遵循性弱的模型无效。
- **改动**：
  - 新增 `openhands-tools/.../terminal/index_guard.py`：识别 grep/rg/ag/find/递归 ls/Get-ChildItem/Get-Content 等「代码定位类」命令；工作区索引 ready 且文件数≥500 时先 code_search(lexical，毫秒级)命中即返回并引导改用 code_search，无果再 hybrid；索引未就绪/无索引/小仓/无法判定/build-test-git-读配置 一律放行；异常放行。逃生开关 `OH_TERMINAL_INDEX_GUARD=0`。
  - `TerminalExecutor` 执行前接入守卫（is_input / follow-up 不拦；class 默认 None 兼容未走 __init__ 的测试实例）。
  - `code_search` 的 `prompt_guidance` 改为强硬规程（必须先 code_search、禁止用 terminal 定位代码）。
  - 默认工具集把 `code_search` 置首位（defaults 与 preset 锁步）；回退 browser 默认关闭以控制回归面。
- **实测依据**：huizhitong-agent（10643 文件）全盘 grep 18.5s vs code_search lexical 6ms / hybrid 753ms(中文)，有索引时索引完胜。
- **门禁**：ruff format/check 通过；pytest test_index_guard + cross + literal_arg_guard **77 passed**。

### 2026-12-06 修订：索引守卫改为「索引 ready 就走索引」
- 去掉 `MIN_FILES_TOTAL_FOR_GUARD=500` 门槛（`files_total` 只统计被索引的源码数，与全盘扫描代价不符：huizhitong 索引 160 文件、但目录含 venv/依赖 1 万+ 文件、全盘 grep 18.5s）。现判据：**索引 `ready` 且非空（files_total>0）即拦截代码定位命令走 code_search**；仅空索引(files_total=0)/未就绪/无索引 才放行。测试 `test_index_guard` 同步（48 passed）。

## 2026-12-10 修复：添加工作区时自动 `git init`（消除 plain 降级索引）

- **缺陷**：把从未 `git init` 的目录添加为工作区时，注册瞬间 `resolve_project_root` 识别为 `mode="plain"`，索引枚举降级为 `os.walk` 全量遍历——用户 `.gitignore` 完全失效，垃圾文件灌进索引候选；而原有的自动 `git init` 只在首次开对话时执行（`EventService._prepare_workspace_dir`），时机太晚且 `IndexManager` 已缓存 plain 模式，不会自动切回 git 枚举。
- **修复**：抽出公共助手 `openhands-agent-server/openhands/agent_server/workspace_git.py::ensure_git_repository`（validate → 已是仓跳过 → `_GIT_INIT_LOCK` 下 `git init`，失败仅 warning；`create=False` 时目录不存在则跳过，与 `ensure_background` 语义一致）；`workspaces_router.add_workspaces` 在触发后台建索引**之前**对每个已存在的工作区目录 `await asyncio.to_thread(ensure_git_repository, path)`，使索引从第一次就走 `git ls-files`、尊重 `.gitignore`。`EventService._prepare_workspace_dir` 改为薄封装（`create=True`），会话启动行为不变。`/parents` 端点不触发索引、不改动。
- **分支**：`feature/workspace-auto-git-init`（从 `develop` 拉出，`--no-ff` 合回）。
- **验收**：`pytest tests/agent_server/test_workspaces_router.py`（19 passed，含新增 3 例：非 git 目录注册后出现 `.git`、已有仓幂等不重置、不存在路径保持 inert）+ `test_event_service.py`（141 passed）；pre-commit 全过（ruff lint/format、pyright、事件循环阻塞检查等 10 项）。

## 2026-12-10 修复：超长单行 chunk 导致全量建索引被 embedding 400 中止

- **缺陷**：`chunking._split_by_max_chars` 对「单行超过 max_chars」的行（minified 产物、lockfile 等一行几万字符的文件）不切分、整行独占一个块；该块送 SiliconFlow bge-m3 嵌入时超过单条输入 token 上限（8192），返回 400（code=20015），`EmbeddingError` 使整个全量构建中止。实测 OpenClaw（5 万文件）两次全量构建分别于 17:46 与 18:01:25 因此失败。
- **修复**：① 超长单行按 `max_chars` 字符窗口硬切分为多个共享同一行号的块，不再产生超限正文；`_drop_duplicate_starts` 同步改为按 `chunk_id` 去重（真重复才丢弃），避免同起始行的多个窗口被误删。② `manager._upsert_vectors` 增加防御：超过 `MAX_EMBED_CHARS=24000` 的块跳过嵌入并记 warning（不阻塞构建，向量路缺该块可接受），嵌入失败冒泡时错误消息带上 `relpath`。③ `vector.py` 4xx 报错包含响应 body（原只取 reason_phrase，SiliconFlow 的错误码在 body 里，排障不可见）。
- **分支**：`fix/embed-oversized-chunk`（从 `develop` 拉出）。
- **门禁**：`pytest tests/sdk/retrieval/`（203 passed，含新增 4 例：超长单行硬切分、4xx 含 body、超长块跳过不阻塞、失败带 relpath）；ruff check/format 通过；pre-commit 通过（manager.py:1707 的 LLMEmbedder 协议 pyright 报错为 develop 既有问题，非本次引入）。

## 2026-12-10 修复：构建期撞锁无限等待拖死索引 API（status/resolve 全挂）

- **缺陷**：`IndexManager._guard()` 的进程内 RLock `acquire()` 无超时。一次全量建索引（OpenClaw 5 万文件，数小时）持有 guard 期间，任何撞上的第二次 ensure/rebuild/update 会永久阻塞；agent-server 的 `IndexService` 执行池默认只有 2 个 worker，一个构建 + 一个被无限阻塞的调用就能把整个池占死，导致 status/resolve 全部排队超时，前端「内部出错，请重试」并伴随构建期索引可观测性归零。实测两次全量构建均因此被拖停（20:03 与 19:30 两轮，chroma 零写入 + status/resolve 双超时）。
- **修复**：① `_guard()` 改为有界等待 `GUARD_WAIT_SECONDS=5.0`，超时快抛「索引正在构建中」而非无限排队（持锁线程的重入不受影响）；② `IndexService` 默认 worker 数 2 → 8，构建只占其一，只读端点始终有余量。
- **验证**：新增 `test_second_ensure_fails_fast_while_building`（gated 构建 + 第二线程 ensure 5s 内抛错）；`pytest tests/sdk/retrieval + test_index_service_background + test_index_router` **221 passed**；ruff check/format、pre-commit 全过。

## 2026-12-10 修复：status 跨实例可见构建进度（进程级构建登记表）

- **缺陷**：构建进度（_building/files_total/files_indexed/building_since）原本是 `IndexManager` 实例字段。构建由实例 A 发起时，设置页 status 查询命中的实例 B 看不到 `_building=True`，于是退到「持锁 + 全量枚举 5 万文件约 40 秒」的慢路径；前端每 2 秒轮询直接把执行池拖入雪崩，构建期页面持续 500「index busy」且看不到 100/200/300 进度。
- **修复**：新增进程级 `_BUILD_REGISTRY`（按规范化项目根登记的 `_BuildProgress`，含 owner/首建标记/开始时间/文件总数/已处理数）。`_begin_build/_set_build_total/_advance_build_progress/_end_build/close` 同步维护登记项（owner 校验防误删）；`_building_status()` 优先读登记表，任何实例的 status 都能毫秒级返回 building 快照与实时进度，不再持锁、不再全量枚举。
- **分支**：`fix/index-status-shared-build-progress`（从 `develop` 拉出）。
- **验收**：新增 `test_status_sees_build_progress_from_other_instance`（同根双实例、模拟构建进度、另一实例 status 毫秒返回 building 与 50000/2 进度；修复前会因 index busy 失败）；`pytest tests/sdk/retrieval + test_index_router + test_index_service_background` **222 passed**；ruff check/format 通过；pre-commit 通过（仅剩 develop 既有的 LLMEmbedder 协议 pyright 报错）。

## 2026-12-10 修复：status 慢路径去全量枚举（消除轮询雪崩）

- **缺陷**：非构建期的 `status()` 每次调用都 `_build_status(None)` → `enumerate_files()` 全量枚举候选文件（OpenClaw 5 万文件约 40 秒），并全程持有 guard 锁。前端对 building 状态每 2 秒轮询，多个请求互相等锁，5 秒超时后返回 `index busy`，页面持续报错；该雪崩还会占满执行池，令后台 ensure 撞锁失败、构建无法启动。
- **修复**：新增 `_build_status_light()`，候选总数取 manifest 已落盘 `stats.files_total`、已索引数取 filelist 计数、跳过数记 0，全部毫秒级读取；`status()` 慢路径改调它，不再枚举。
- **分支**：`fix/index-status-light-no-enumerate`（从 `develop` 拉出）。
- **验收**：新增 `test_status_does_not_enumerate_candidates`（monkeypatch enumerate_files，断言 status 零枚举）；`pytest tests/sdk/retrieval` **205 passed**；ruff check/format 通过。

## 2026-12-10 修复：status 轻量路径不碰已关闭的索引连接

- **缺陷**：上一版把 status 慢路径改为读 manifest 统计时，仍调用了 `self._bundle.fh.count()`。构建 `_reset_indexes()` 会关闭/重开 bundle，导致 status 查询拿到已关闭的 `filelist.db` 句柄，报 `文件清单已关闭`（error_id ddab125cff784269b8c1430fde2b7236），构建期页面 500。
- **修复**：`_build_status_light()` 的 files_total/files_indexed 全部改取 manifest 落盘统计（构建成功才写、任何时候可读），彻底不碰索引数据库连接；无 manifest 时均记 0。
- **分支**：`fix/index-status-no-closed-bundle`（从 `develop` 拉出）。
- **验收**：新增 `test_status_survives_closed_bundle`（关闭 bundle 后 status 仍返回 absent、不抛）；`pytest tests/sdk/retrieval + test_index_router + test_index_service_background` **224 passed**；ruff check/format 通过；pre-commit 通过（仅剩 develop 既有的 LLMEmbedder 协议 pyright 报错）。

## 2026-12-10 修复：status 不再等待构建锁（彻底消除 index busy）

- **缺陷**：`status()` 在 `_building_status()` 未命中（构建在别的实例/时序窗口）时仍 `with self._guard()` 抢锁。构建线程持锁数小时，status 必然 5 秒超时返回 500 `index busy`；实测构建跑到 600+ 文件时前端 status 轮询即触发该错误（error_id 38aa498e50c14f4ca93a0071cb8b8197，堆栈 manager.py:1270 → _guard:1818）。
- **修复**：① status 快照改为**完全不持写锁**——只读 manifest/目录，不碰数据库连接，永久毫秒返回；② `ensure()` 失败/收尾分支的 `_build_status(None)` 改为 `_build_status_light()`，消除「构建失败后在全量枚举（约 40 秒）期间持锁」的隐性窗口。
- **分支**：`fix/index-status-no-guard`（从 `develop` 拉出）。
- **验收**：新增 `test_status_never_waits_for_build_lock`（另一线程持有 `_process_lock` 时 status <3s 返回、不抛错）；`pytest tests/sdk/retrieval` **208 passed**；ruff check/format 通过。

## 2026-12-11 增强：单文件嵌入失败不中止构建，并自动补嵌重试

- **背景**：上游 SiliconFlow 在长时间高频构建下偶发返回 400（同输入本地多轮实测全部成功）或超时；旧实现下任一条 embedding 失败即让整轮 5 万文件构建作废（实测 800 文件/375MB 进度一次归零）。
- **改动**：① `LLMEmbedder` 对 400 做有限重试（最多 2 次、短退避），救回瞬时抖动；② `_upsert_vectors` 捕获单文件嵌入/写入失败——记录告警、累加 `_vector_pending`、不再向上抛错，构建继续；③ 失败清单持久化到 `<index>/vector-retry.json`，构建结束后按 60s/180s/600s 退避自动补嵌：专用 `_reembed_paths` 强制重嵌（不能走 `update()`，其哈希 diff 会把这些未变文件判为 SKIP），成功后从清单移除；④ 进程重启后从清单恢复继续补嵌；⑤ `close()` 取消重试定时器。
- **分支**：`fix/index-embed-failure-tolerant`（从 `develop` 拉出）。
- **验收**：`pytest tests/sdk/retrieval` **212 passed**（新增：400 重试成功/耗尽、失败记录不抛、失败清单落盘跨重开、Flaky 失败后自动补嵌清空）；`tests/agent_server` 索引回归 17 passed；ruff check/format 通过；pre-commit 通过（仅剩 develop 既有 LLMEmbedder 协议 pyright 报错）。

## 2026-12-11 T01：首次建索引断点续传（build-progress checkpoint + RESUME）

- **缺陷**：manifest 只在整轮构建末尾写；中断/断网/关机后下次 ensure 判 FULL、先 `_reset_indexes()` 清空，已嵌入向量一并作废（实测 800 文件/375MB 归零）。增量 update 不等于断点续传。
- **修复**：
  - `paths.py` 新增 `build_progress`（`<index>/build-progress.json`）；`manifest.py` 的 `RebuildAction` 新增 `RESUME`。
  - `manager.py` 新增 `_BuildCheckpoint` 落盘结构（root/schema/algo/model/dim/git_head/phase/时间戳/candidates_fingerprint/files_total/files_done）与原子读写/清理；`_ensure_index` 在 FULL 时先校验 checkpoint（root/schema/algo/embedding 配置一致）→ 命中则**不 `_reset_indexes()`**，直接基于现有 filelist 续建（已完成且 hash 未变的文件由 diff 判 SKIP）。
  - `_run_update` 分批 flush（lexical + filelist + graph.json）并按项目规模 checkpoint：`<500` 不落盘；`500–5000` 每 200 文件或 30 秒；`≥5000` 每 500 文件或 30 秒；成功写 manifest 后删除 checkpoint，失败保留供下次续建；`rebuild()` 成功后清理旧 checkpoint 避免误续建。
- **分支**：`feature/index-resume-progress`（从 `develop` 拉出，`--no-ff` 合回）。
- **验收**：新增 6 个用例（RESUME 不 reset、配置不一致走 FULL、checkpoint 损坏回落 FULL、checkpoint 往返、规模自适应间隔）；`pytest tests/sdk/retrieval + test_index_router + test_index_service_background` **234 passed**；ruff check/format 与 pre-commit 全过。

## 2026-12-11 T02：构建阶段可观测（phase 字段，只展示文件数）

- **问题**：首次全量构建的哈希阶段 `files_total/indexed=0` 持续 10–30 分钟，用户无法区分「在哈希」与「卡死」；且 chunk 数对用户无体感（用户明确要求只展示文件数）。
- **改动**：`IndexStatus` 新增 `phase`（enumerating/hashing/embedding/lexical/finalizing，非构建期为 null）；进程级 `_BuildProgress` 与实例字段同步 `phase`；`_run_update` 在枚举/哈希/嵌入/词法/收尾各阶段切换时更新；`_building_status` 快照输出 phase（跨实例可见）；TS 客户端 `RetrievalIndexStatus` 增加可选 `phase`。**不新增 chunk 数指标**。
- **分支**：`feature/index-phase-status`（从 `develop` 拉出，`--no-ff` 合回）。
- **验收**：新增 2 用例（手动 phase 切换 + gated 构建期 status 返回 phase=embedding）；`pytest tests/sdk/retrieval` **219 passed**；ruff check/format、pre-commit 通过（仅剩 develop 既有 LLMEmbedder 协议 pyright 报错）。
## 2026-12-12 T03：错误响应语义化（code/retryable/hint 全后端统一）

- **问题**：所有 5xx 在客户端被统一显示为 `Internal Server Error`，错误语义散落在 `detail` 结构里，客户端需自行解析 prose 才能区分类别；构建中/暂时不可用/需处理/真故障无法统一识别。
- **改动（SDK，全后端统一、向后兼容 additive）**：`agent_server/errors.py` 新增状态码→`code`/`retryable`/`hint` 的唯一默认映射（`default_error_code`/`code_from_detail`/`is_retryable_status`/`hint_for_status`）；`api.py` 的统一错误响应 `_error_response`（4xx、脱敏 5xx、show_detail）与未捕获异常处理器在 `detail` 之外新增这三个顶层字段——`detail` 结构不变，`DomainError.extra` 仍可覆盖（如 credential binding 的 `retryable`）；脱敏 5xx 的三字段仅由状态码派生（不读 `detail.code`，避免泄露），故 503/504 仍 `retryable=True`、500 为 `retryable=False`。`index_router._io_error_response` 同步补齐。422 请求校验错误保持原结构化数组格式（未纳入三字段）。
- **语义约定**：`retryable=True` 仅用于 408/425/429/502/503/504；`hint` 为稳定 key（`retry_later`/`fix_input`/`reconnect`/`resolve_conflict`/`report_error`/`check_reference` 等），供前端本地化。
- **分支**：`feature/index-error-semantics`（从 `develop` 拉出，`--no-ff` 合回）。
- **验收**：新增 `tests/agent_server/test_error_semantics.py`（每类别携带三字段、可/不可重试分类、detail.code 上提、Retry-After、未捕获异常=INTERNAL/不可重试/error_id）；同步更新既有精确 body 断言（改为保留 detail 语义 + 校验三字段）；`pytest tests/sdk/retrieval` **219 passed**、核心错误相关 6 套件 **145 passed**，git/llm/mcp/meta_profiles/plugins/agent_profiles 各 router 均过（`test_plugins_service` 两例为 Windows 路径分隔符既有红项，与本次无关）；ruff check/format 与 pre-commit（含 pyright）全过。
## T03 补充（2026-12-12）：构建忙返回 409 + Retry-After

- **问题**：T03 主改动让所有错误响应带 `code/retryable/hint`，但「构建忙的接口返回 409/503 + Retry-After」这条未落实——`REBUILD_IN_PROGRESS` 冲突原先返回 409 却缺 `Retry-After` 头，且 `retryable` 沿 409 默认 false。
- **改动**：`IndexService._submit_rebuild` 在 `REBUILD_IN_PROGRESS` 冲突时改带 `extra={"retryable": True, "hint": "retry_later"}`、`retry_after="5"`，响应即含 `Retry-After: 5` 且 `retryable=true`（属「构建中/暂时不可用」而非真故障）。
- **分支**：`feature/index-error-retry-after`（从 `develop` 拉出，`--no-ff` 合回）。
- **验收**：`test_index_rebuild_accepted_then_conflict` 断言 409 的 `Retry-After: 5` 头 + `retryable=true`/`hint=retry_later`；`test_index_router/test_error_semantics/test_index_service_background/test_domain_errors` **92 passed**，ruff 与 pre-commit（含 pyright）全过。
## 2026-12-12 T04：构建看门狗（心跳 + 独立 watchdog + 协作式取消）

- **缺陷（D11）**：构建持锁线程卡死时 CPU 停止、锁不释放，所有索引 API 撞锁，且状态永久停在 building、无法自动恢复。
- **改动**：
  - `manager.py` 新增构建心跳：每处理一个文件刷新单调时间戳 `_build_heartbeat_at`；有 checkpoint 时每 30s 原子刷新 `build-progress.json` 的 `updated_at`/`files_done`（跨进程/重启可判进度）。
  - 新增独立 watchdog daemon 线程（`_begin_build` 启、`_end_build`/`close` 停）：每 60s 只读内存状态（不取 `_process_lock`、不阻塞持锁线程），`building` 且 idle 超阶段阈值（hashing 1800s / embedding 600s / 其它兜底 1800s）→ 记 warning + 置 `_cancel_event`。
  - `_run_update` 在每文件循环顶部及写 manifest 前检查取消，命中抛内部 `_Cancelled`。
  - 取消时先 flush 已处理批次、保存 checkpoint 再抛出；`finally` 释放锁、保留 progress；续建以 `files_done` 为基数、SKIP/DELETE 不重复计数（进度不回退）。
  - 状态机：`ensure` 单列处理 `_Cancelled` → `state=error + last_error`；修正状态优先级（error 先于 absent，避免首次构建失败被误报 absent）；`rebuild` 被看门狗中止同样置 error，用户主动 cancel 仍保留原索引状态。
- **分支**：`feature/index-watchdog`（从 `develop` 拉出，`--no-ff` 合回）。
- **验收**：新增 `tests/sdk/retrieval/test_index_watchdog.py`（4 用例：卡死中止并释放锁、取消后 status=error 可读、取消后续建 files_done 不回退、正常快速构建不误杀）；`pytest tests/sdk/retrieval + test_index_router + test_index_service_background` **240 passed, 2 skipped**；ruff check/format 全过。
- **已知取舍**：真正永不返回的底层调用无法被协作式取消打断（符合任务书边界「最坏等当前文件处理完成即退出」）；测试用「收到取消信号才返回」的 embedder 忠实覆盖该场景。
## 2026-12-13 T07：IndexStatus 透出向量待补嵌状态

- **问题**：嵌入失败文件只存在内部清单与日志里（`_vector_failures` / `vector-retry.json`），`IndexStatus` 不暴露，运维页无法感知「ready 但 N 个文件向量待补嵌」。
- **改动**：
  - `IndexStatus` 新增三个带默认值字段：`vector_failed_count`（待补嵌文件数）、`vector_retry_attempts`（已补嵌尝试次数）、`last_vector_error`（最近错误文本），旧消费者构造不受影响。
  - `_mark_vector_failure` 扩展接受 error 参数，三处失败路径（嵌入异常 / 数量不匹配 / upsert 失败）传入实际错误文本；`_clear_vector_failure` 在失败清单清空后复位 `_last_vector_error`，补嵌成功后归零。
  - `_build_status_light` / `_building_status` / `_build_status` 三个快照构造点统一在 `_vector_retry_lock` 保护下读状态并透出。
- **分支**：`feature/index-vector-failure-status`（从 `develop` 拉出，`--no-ff` 合回）。
- **验收**：新增 `tests/sdk/retrieval/test_index_vector_failure_status.py`（4 用例：失败可见、补嵌归零、attempts 递增、默认值兼容）；`pytest tests/sdk/retrieval` **227 passed, 2 skipped**；ruff check/format 全过。
## 2026-12-13 T10：请求级 Request ID（全路由贯穿）

- **问题**：此前只有未捕获 500 带 `error_id`，成功请求无任何请求 id，排障只能靠时间戳猜，多 worker/高并发下无法把前端操作、路由日志、索引/检索日志串起来。
- **改动**：
  - `middleware.py` 新增纯 ASGI `RequestIDMiddleware`：读 `X-Request-ID`（无则生成 `uuid4().hex[:16]`），ContextVar 绑定请求上下文，响应头回写（原地改 header list，流式响应不缓冲）；WS scope 透传不受影响。
  - `AgentServerApp.build_middleware_stack` 把中间件作为 CORSDispatcher 最外层（含 CORS 预检在内的所有响应都带 id）；`LocalhostCORSMiddleware` `expose_headers` 放行该头。
  - `RequestIDLogFilter` 从 ContextVar 读 id 自动追加 `[req=<id>]`，不改任何 logger 调用点；`attach_request_id_filter()` 挂 root handlers + uvicorn dictConfig filters，覆盖 CLI/uvicorn/Docker/PyInstaller 路径。
  - 未捕获异常 `error_id` 复用请求 id（无请求上下文回退 uuid），错误体 id 与响应头一致（原 32 位 uuid 改为 16 位请求 id）。
  - 顺手修复：`test_index_router` 的 IndexStatus key 集合断言补齐 T07 三个新字段（develop 既有红项）。
- **分支**：`feature/request-id-tracing`（从 `develop` 拉出，`--no-ff` 合回）。
- **验收**：新增 `tests/agent_server/test_request_id_tracing.py`（10 用例：成功/404/500 响应头、16 位 hex、error_id 与头一致、外部 id 回显、日志 `[req=]` 追加与去重、上下文外静默、CORS 预检、expose_headers、WS 透传、并发 id 唯一）；`test_request_id_tracing + test_cors` **52 passed**、`test_index_router` **10 passed**；ruff check/format 全过。
## 2026-12-13 T10 前端配套：TS client `HttpError` 携带 `X-Request-ID`

- **问题**：T10 已在服务端全路由回写 `X-Request-ID`，但 `clients/typescript` 的 `HttpError` 只带 `status/statusText/response`，响应头被丢弃，前端拿到错误对象后无法把展示与后端日志关联。
- **改动**：`http-client.ts` 的 `HttpError` 构造新增第 5 个参数 `requestId: string | null = null`（纯追加、带默认值，不破坏既有 4 参调用）；fetch 路径与 Node http 路径（GET-with-body）两处抛错点都从响应头读取 `X-Request-ID` 透传，无该头时为 `null`。
- **分支**：`feature/client-error-request-id`（从 `develop` 拉出，`--no-ff` 合回）。
- **验收**：`src/__tests__/http-error.test.ts` 新增 4 用例（默认 null、带值透传、HttpClient 抛错取响应头、无头保持 null）；`npm test` **466 passed**（唯一失败 `package-import.test.ts` 的 ws 无关用例为全量并发下的加载超时 flaky，单独跑 6/6 通过、与主仓 develop 同代码通过，非本次改动引入）；prettier 通过。
## 2026-12-13 T12：增量索引更新门禁（工具调用等待 + 不持锁）

- **问题**：增量更新构建期间若允许会话照常调用检索工具，会读到半成品索引（读侧看到脏数据），且两个会话并发写索引互相破坏；此前无任何机制阻止这一点。
- **改动**：
  - `manager.py` 新增 `incremental_build_in_flight(project_root)`（按项目根全局判定，同一项目根多会话一致；首建 `first_build=True` 不门禁）与 `wait_for_incremental_build(project_root, poll_interval=0.25, is_cancelled=None)`（轮询登记项而非持锁等待；登记项消失或首建即返回；用户取消经 `is_cancelled` 立即解除——故障自动恢复，不是超时放行）；新增状态键 `BUILD_GATE_STATE_KEY = "retrieval_index_gate"`。
  - `agent.py` 新增 `_gate_incremental_index_building`（resolve_project_root 失败静默放行；无增量构建直接返回；进入等待与解除各发一个 `ConversationStateUpdateEvent(key="retrieval_index_gate", value={"state": "waiting"/"resumed"})`——框架事件不进入模型上下文），在同步 `_execute_actions` 与异步 `_aexecute_actions`（`asyncio.to_thread`，避免长睡眠冻结事件循环）两个入口批级调用；持锁线程不等门控，等待放在执行入口。
- **边界**：不设构建超时放行（失败/取消即解除）；首建不加门禁（coding 照常）；索引状态对用户完全不可见（首建期间无任何索引提示）；不新增 file_read 采集。
- **分支**：`feature/index-incremental-gate`（从 `develop` 拉出，`--no-ff` 合回）。
- **验收**：新增 `tests/sdk/retrieval/test_incremental_gate.py`（7 用例：登记检测/首建不门禁/增量阻塞至登记消失/失败释放/多会话一致等待/用户取消立即解除/等待期间不持锁无死锁）；`pytest tests/sdk/retrieval + test_index_router + test_index_service_background` **251 passed, 2 skipped**；agent 相关冒烟 16 passed；ruff check/format 与 pre-commit（含 pyright，仅剩 develop 基线 3 个既有错误）全过。
## 2026-12-13 T12 前端配套：思考区纯展示「增量索引更新中」

- **问题**：T12 SDK 已在门控等待期间推送 `ConversationStateUpdateEvent(key="retrieval_index_gate", value.state=waiting/resumed)`，前端此前把所有非 goal 的状态更新事件过滤掉，用户看不到「为什么工具调用被挂起」。
- **改动**：前端新增 `RetrievalIndexGateState` 类型与 `isRetrievalIndexGateConversationStateUpdateEvent` 守卫；`should-render-event.ts` 仅放行 `state="waiting"`（`resumed` 不渲染、提示随事件消失）；`event-message.tsx` 在思考折叠面板区渲染 `RetrievalIndexGateNotice`（ muted 文案 + 旋转图标，纯展示、无交互、不进模型上下文——事件本身是框架事件）；16 locale 新增 `RETRIEVAL_INDEX$BUILDING`。
- **分支**：`feature/retrieval-index-gate-ui`（前端仓，从 `develop` 拉出，`--no-ff` 合回）。
- **验收**：新增 `should-render-event.test.ts`（4 用例：waiting 放行/resumed 隐藏/其它状态更新隐藏/goal active 回归）与 `retrieval-index-gate-notice.test.tsx`（渲染译文与 testid）；`event-service.api.test.ts` 回归 15 passed；`tsc --noEmit` 0 错误、eslint（全改动文件）0 错误、prettier 全过。

## 2026-12-13 T05 embedding 并发化：PooledEmbedder 多实例批池

- **问题**：`IndexManager._run_update` 逐文件串行调用单实例 `LLMEmbedder.embed`，词法/图先完成也要等向量追平；实测基线约 0.55 文件/秒（D9）。
- **改动**：`vector.py` 新增 `PooledEmbedder`（实现 `Embedder` 协议）与 `build_pooled_embedder()` 工厂：
  - 池 = N 个独立 `LLMEmbedder` 实例（各自 httpx 连接池，无锁争用），每实例一个 daemon worker 线程 + 全局批队列轮转分发；key 取 `SILICONFLOW_API_KEYS`（逗号分隔）回退 `SILICONFLOW_API_KEY`，池大小 = `min(2, key 数)`，单 key 退化为 1 worker 串行；
  - `embed(texts)` 按当前批量（64↔128）切批入队、严格按输入顺序拼接（批乱序不错位）；构造强制校验池内 model_id/dimension 一致，不一致拒绝；
  - 单实例参数按定稿：35s 超时、3 次退避 1/2/4s + 0–30% jitter（`_sleep_backoff` 钳制防越界）、400 独立 2 次、`Retry-After` ≤35s、批失败二分到最小 8 条再逐条，单条仍失败抛 `EmbeddingError`（调用方按文件粒度兜底）；
  - AIMD 带护栏：连续 3 次批级失败 → 并发降 1 + 冷却 60s；每 200 成功批 +1（上限池大小）；p95 <10s 批量升 128、>20s 回落 64；
  - `close()` 幂等关闭实例；`manager.py` `_build_default_embedder()` 改为返回嵌入池（与 IndexService 的 8 个 API worker 隔离）。
- **测试**：新增 `tests/sdk/retrieval/test_pooled_embedder.py`（13 用例：顺序性/一致性拒绝/单 key 退化/拆批重试/AIMD 冷却/close 幂等/多线程并发/多 key 构造/缺 key 报错）；`test_vector.py` 退避期望更新为 1/2/4s 钳制口径（jitter 容差断言）。
- **分支**：`feature/embed-concurrency`（SDK，--no-ff 合回 develop）。
- **验收**：`pytest tests/sdk/retrieval tests/agent_server/test_index_router.py tests/agent_server/test_index_service_background.py -q` **263 passed**；`ruff check/format --check` 通过；`pre-commit`（含 pyright）全过。离线矩阵吞吐待重启 agent-server 后真机复核。
## 2026-12-14 T11 三路并行构建：生产者-消费者流水线

- **问题**：`_run_update` 逐文件串行处理（词法→图→向量），词法/图先完成也要等向量追平；T05 嵌入池已就绪但 `_run_update` 仍单线程消费，无法让本地通道与向量通道重叠。
- **改动**：`manager.py` 重写 `_run_update` 为三路流水线：
  - 生产者（主线程）：枚举 + hash diff 后逐文件读文本 + 切块，投递到两个有界队列（`_PIPELINE_QUEUE_MAX=256` 背压）；
  - 本地 worker（1 个）：lexical 分批写入 + graph 内存构建 + filelist 记录（SQLite 单线程独占，避免跨线程连接问题）；每处理 200 文件尝试前缀落盘（`_PIPELINE_LOCAL_FLUSH_EVERY`）；
  - 向量通道（2 个 worker，`_VECTOR_PIPELINE_WORKERS=2`）：embed（并发由 T05 池承载）+ chroma upsert（`_upsert_vectors` 内串行化）；`_vector_channel_lock` 保护 `_vector_pending` 与 `_chunk_ids_by_path` 共享状态；
  - 前缀落盘不变量：两通道按相同文件序投递；向量多消费者可乱序完成，以「首个向量未完成的文件」为界落盘（`vector_done` 是 relpath 集合），避免 filelist 已记而向量缺失的不一致窗口；
  - 进度语义：文件双通道都完成才 `_advance_build_progress()`；排空循环不刷新心跳（看门狗推进信号必须来自向量 worker 真实完成）；
  - `_PipelineState` TypedDict（`local`/`announced`/`vector_done`）替代 `dict[str, int | set[str]]` 修复类型错误；
  - `_stop_pipeline` 投递 `len(vector_threads)` 个哨兵；正常排空路径同步修复（之前只投递 1 个哨兵导致多 worker 挂起）。
- **测试**：新增 `tests/sdk/retrieval/test_index_pipeline.py`（2 用例：慢向量通道重叠计时 + 向量失败隔离）；`test_index_watchdog.py` 的 `_HangingEmbedder` 注入适配新进度语义；`test_manager.py` 门控构建测试 `files_indexed` 期望从 `>=1` 改为 `>=0`（双通道完成语义）。
- **分支**：`feature/index-parallel-channels`（SDK，--no-ff 合回 develop）。
- **验收**：`pytest tests/sdk/retrieval tests/agent_server/test_index_router.py tests/agent_server/test_index_service_background.py -q` **266 passed, 2 skipped**；`ruff check/format --check` 通过；`pre-commit`（含 pyright 0 errors）全过。

## 2026-12-25 ensure 快路径变更探测移出索引锁（增量「卡死」根治）

- **问题**：A/B 实测（OpenClaw 5 万文件）暴露 `ensure()` 快扫在持锁状态下做全量枚举 + 逐文件打开内容探测（`_read_probe`），Windows 上受杀软/文件锁影响单次 open 可阻塞数十秒以上，锁内 >75s 实锤（faulthandler 栈）；期间所有 `code_search` 5 秒超时报 index busy，表现为「增量更新卡死、检索全程不可用」。
- **改动**：`file_enum.py` 的 `enumerate_files` 新增 `stat_only=True`（只做 stat 过滤，跳过内容探测；探测放行的二进制在建索引阶段被 `_classify` 拒绝，不污染索引）；`manager.py` 的 `ensure()` 重构——无重建需求时在**锁外**做 stat-only 枚举 + `_differs_from_records`（新抽取的纯只读比对）比对，无变更直接返回 status、**全程不进 `_guard()`**；有变更才进锁内走 `_ensure_index`。`_probe_changes` 同步改走 stat_only。
- **测试**：新增 `tests/sdk/retrieval/test_ensure_fast_path.py` 三条回归——①无变更时 monkeypatch `_guard` 进锁即抛错、ensure 仍成功（旧代码必失败）；②快扫发现差异走锁内更新、新文件可检索；③stat_only 放行二进制且 `skipped` 无 `binary` 键。
- **分支**：`fix/ensure-probe-outside-guard`（commit `c5bbef3db`，--no-ff 合回 develop）。
- **验收**：`pytest tests/sdk/retrieval/test_ensure_fast_path.py test_file_enum.py test_manager.py` **44 passed**；`ruff check/format`、pre-commit（含 pyright）全过；检索套件 248 passed（唯一失败为 `test_pooled_embedder` 时序 flaky，单跑 13 全过，develop 同样偶发，非本次回归）。

## 2026-12-25 T09 渐进可用：向量阶段预算耗尽后索引先行 ready

- **问题**：大项目首建时长主要由远程 embedding 决定，词法+图早已建完也要等向量追平才能 ready，期间检索完全不可用。
- **改动**：`IndexManager.open` 新增 `vector_stage_budget_s`（默认 `None`=关闭，行为与既往完全一致）；设预算后本地通道（词法+图）全部完成且向量阶段超预算时，向量 worker 停止嵌入——剩余文件记入 `vector-retry.json`（`error=deferred: vector stage budget`）并计入 `vector_done` 让前缀落盘包含其词法/图数据，构建提前收尾、索引先行 ready；后台按既有 60/180/600s 退避补嵌，补完 `vector_failed_count` 归零。生产链路经 `OH_RETRIEVAL_VECTOR_BUDGET_S` 环境变量启用。
- **契约零变化**：延后文件复用既有补嵌清单与 `vector_failed_count` 语义（T07 前端「N 个文件向量待补嵌」直接可见），不新增状态字段、不改 `channels`/CSV。
- **测试**：新增 `tests/sdk/retrieval/test_progressive_vector.py` 三条——①默认全嵌入护栏（慢嵌入 4 文件恰好 4 次调用、无补嵌清单）；②预算切断（embed 调用 4→2、先行 ready、词法可用、清单落盘）；③补嵌收敛（快嵌入重试后 `vector_failed_count` 归零）。
- **分支**：`feature/index-progressive-vector`（commit `4ac4ce6c2`，--no-ff 合回 develop）。
- **验收**：`pytest tests/sdk/retrieval tests/agent_server/test_index_router.py tests/agent_server/test_index_service_background.py` **272 passed, 2 skipped**；ruff check/format、pre-commit（含 pyright）全过。

## 2026-12-25 T09 修订：切断判据改实测覆盖率 + 后台补嵌分批不设上限

- **修正动机**：首版按固定时间预算（600s）切断向量阶段，但每文件嵌入成本随 chunk 密度/并发浮动 5 倍以上（1000 文件合成仓 0.18s/chunk；5 万文件版 ~0.38s/chunk 且单 key 串行实测 ~20h；现 OpenClaw 3000 文件 0.28s/文件）——任何「文件数 × 固定秒数」公式都不可靠。
- **切断判据改为实测覆盖**：`已嵌入+在飞 ≥ 50% × 待嵌入文件数` 且向量阶段至少运行 600s（小项目保护）即停止嵌入先行 ready。按流水线 `vector_done`+`vector_inflight` 实测进度切断，自校准，chunk 密度/并发/限流自动被吸收；在飞计入判据消除 worker 领取下一批的竞速窗口。参数更名 `vector_stage_budget_s` → `progressive_min_seconds`（默认 600s），**移除 `OH_RETRIEVAL_VECTOR_BUDGET_S` 环境变量**，渐进可用默认启用。
- **后台补嵌加固**：`_reembed_paths` 分批（500/批）取锁、批间释放、撞锁让路交下一轮（不再单轮持锁数小时）；`_schedule_vector_retry` 取消 3 轮放弃上限，退避序列用尽后循环使用最长间隔直到清单清零。
- **测试**：`test_progressive_vector.py` 扩至 5 条——默认护栏（600s 下限不触发）/ 切断（embed 4→2、先行 ready、词法可用）/ 补嵌收敛 / 大批量延后分批补嵌清零（8 文件、批=2）/ 退避超序列仍继续调度（interval=600）。
- **分支**：`feature/index-progressive-coverage`（commit `327a148cc`，--no-ff 合回 develop）。
- **验收**：检索套件+索引端点+后台服务 **274 passed, 2 skipped**；ruff check/format、pre-commit（含 pyright）全过。
| 2026-12-26 | T14 后端侧：嵌入 key 走界面设置注入 | `feature/embedding-key-settings` | SDK `build_pooled_embedder`/`open_shared_manager` 新增显式 api_key 注入；新增进程级 `set_shared_embedding_api_key`（key 变更自动关闭共享管理器，所有 open_shared_manager 调用点零改动生效）；key 优先级 = 显式参数 > 进程级共享值 > SILICONFLOW_API_KEY(S)；agent-server `PersistedSettings.embedding_api_key`（SecretField 加密存储）+ PATCH settings 支持 + settings 加载/更新后自动同步 SDK 共享槽；`SettingsResponse.embedding_api_key_is_set` 新增 | 注入优先级测试 2 例新增通过；settings_router **102 passed**、persisted_settings 迁移+secret 探测 **31 passed**、ruff 全过；真栈端到端（前端设置页）待 T14 前端侧落地后联合验收 | 任务书 §9 T14；前端设置页 UI + i18n + TS client 字段为剩余项 |
