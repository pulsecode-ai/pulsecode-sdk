# 开发日志（develop）

> 记录「项目级三索引融合检索」改造（fusion_idx）在 `develop` 上的每次合入。
> 维护：team leader 统筹验收后写入；未经验收的改动不得出现在本文件。
> 流程：`main` 只读 → `feature/*` 从 `develop` 切出 → 门禁通过（lint/test/build 或 ruff/mypy/pytest）→ `git merge --no-ff` 进 `develop` → 在此登记。

| 日期 | 任务 | 分支 | 改动摘要 | 验收结果 | 备注 |
|---|---|---|---|---|---|| 2026-11-29 | T01 项目根解析 | `feature/t01-project-root` | 新增 `openhands-sdk/openhands/sdk/retrieval/{__init__,paths}.py`：`resolve_project_root` 覆盖 git/worktree/plain 三态（submodule 自分流、非 Git 走 `registered_workspaces` 白名单）、`ensure_index_dir` 建 `<root>/.pulsecode/index` 与 tmp/vectors（不建 manifest）、`ensure_gitignored` 原子幂等写入并用 `git check-ignore` 校验（失败默认拒绝，`OH_RETRIEVAL_ALLOW_UNIGNORED=1` 降级） | `ruff format --check` 4 files ok；`ruff check` 通过；`pytest tests/sdk/retrieval/test_paths.py` **7 passed**（普通仓/worktree/非 Git 白名单与拒绝/dev `<hex>` 目录/submodule/bare repo） | 仓库不用 mypy；全量 `uv sync` 采用官方 PyPI + `--frozen --exclude-newer 2030-01-01` |