"""索引清单（``manifest.json``）的模型、原子读写与重建判定。

清单只承载元数据：结构/算法版本、项目根与 VCS 身份、嵌入模型、各检索
通道状态和统计。它不包含任何索引数据，因此损坏时一律按"未就绪"处理，
由 :func:`needs_rebuild` 判为全量重建，避免把半截状态当作可用索引。
"""

import json
import logging
import os
import uuid
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ValidationError


logger = logging.getLogger(__name__)

SCHEMA_VERSION = 1
# 3：词法索引 contentless + chunk_meta(ext_id 存 BLOB、无 ext 索引、relpath
# UNINDEXED)，旧索引需全量重建。
ALGO_VERSION = 3

ChannelState = Literal["ok", "unavailable", "degraded", "pending"]
ManifestMode = Literal["git", "worktree", "plain"]


class IndexStats(BaseModel):
    """索引覆盖文件数与体积的快照。"""

    files_total: int = 0
    files_indexed: int = 0
    files_pending: int = 0
    size_bytes: int = 0
    # 词法通道的块总数；用于重开索引时识别 FTS 数据被删除/截断。
    lexical_chunks: int = 0


class ChannelStates(BaseModel):
    """词法、向量、图三个检索通道的可用状态。"""

    lexical: ChannelState = "pending"
    vector: ChannelState = "pending"
    graph: ChannelState = "pending"


class IndexManifest(BaseModel):
    """``manifest.json`` 的完整结构。"""

    schema_version: int = SCHEMA_VERSION
    algo_version: int = ALGO_VERSION
    embedding_model: str | None = None
    embedding_dim: int | None = None
    project_root: str
    mode: ManifestMode
    git_head: str | None = None
    branch: str | None = None
    channels: ChannelStates
    stats: IndexStats
    created_at: str
    updated_at: str

    @classmethod
    def new(
        cls,
        project_root: str | Path,
        mode: ManifestMode,
        *,
        git_head: str | None = None,
        branch: str | None = None,
        embedding_model: str | None = None,
        embedding_dim: int | None = None,
    ) -> "IndexManifest":
        """构造一份全新的清单，``created_at`` 与 ``updated_at`` 同值。"""
        now = _utc_now()
        return cls(
            project_root=_canonical_root(project_root),
            mode=mode,
            git_head=git_head,
            branch=branch,
            embedding_model=embedding_model,
            embedding_dim=embedding_dim,
            channels=ChannelStates(),
            stats=IndexStats(),
            created_at=now,
            updated_at=now,
        )


class RebuildAction(str, Enum):
    """重建判定结果：不重建、仅重建向量通道、整体重建、或续建未完成构建。"""

    NONE = "none"
    VECTOR_ONLY = "vector_only"
    FULL = "full"
    RESUME = "resume"


def _utc_now() -> str:
    """UTC ISO8601 时间戳（带时区偏移），可被 ``datetime.fromisoformat`` 解析。"""
    return datetime.now(UTC).isoformat()


def _canonical_root(project_root: str | Path) -> str:
    """清单里落盘的绝对项目根，统一为 POSIX 形式。"""
    return Path(project_root).resolve().as_posix()


def _comparable_root(project_root: str | Path) -> str:
    """比较用的项目根：解析绝对路径 + 平台大小写规范化 + 正斜杠。"""
    return os.path.normcase(str(Path(project_root).resolve())).replace("\\", "/")


def load_manifest(path: str | Path) -> IndexManifest | None:
    """读取并校验清单；不存在、不可解析或校验失败都返回 ``None``。

    日志只记录路径与异常类型，绝不输出文件内容（可能包含用户路径等信息）。
    """
    manifest_path = Path(path)
    try:
        raw = manifest_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as exc:
        logger.warning(
            "读取 manifest 失败：path=%s error=%s", manifest_path, type(exc).__name__
        )
        return None

    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        logger.warning(
            "manifest JSON 解析失败：path=%s error=%s",
            manifest_path,
            type(exc).__name__,
        )
        return None

    try:
        return IndexManifest.model_validate(payload)
    except ValidationError as exc:
        logger.warning(
            "manifest 校验失败：path=%s error=%s", manifest_path, type(exc).__name__
        )
        return None


def write_manifest(path: str | Path, manifest: IndexManifest) -> None:
    """原子写入清单：同目录临时文件 + ``os.replace``。

    失败时清理临时文件并原样抛出；由于替换是最后一步，既有的旧清单在
    失败后仍保持完整可读。
    """
    manifest_path = Path(path)
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    payload = manifest.model_dump_json(indent=2) + "\n"
    tmp_path = manifest_path.with_name(f".{manifest_path.name}.{uuid.uuid4().hex}.tmp")
    try:
        tmp_path.write_text(payload, encoding="utf-8")
        os.replace(tmp_path, manifest_path)
    finally:
        tmp_path.unlink(missing_ok=True)


def needs_rebuild(
    manifest: IndexManifest | None,
    *,
    project_root: str | Path,
    embedding_model: str | None = None,
    embedding_dim: int | None = None,
) -> RebuildAction:
    """判定当前清单相对当前项目/配置需要何种重建。

    ``FULL`` 覆盖清单缺失、结构/算法版本漂移、项目根不是同一个；
    ``VECTOR_ONLY`` 只覆盖嵌入模型/维度变化（词法/图索引不受影响）。
    """
    if manifest is None:
        logger.debug("manifest 缺失，需要全量重建")
        return RebuildAction.FULL

    if (
        manifest.schema_version != SCHEMA_VERSION
        or manifest.algo_version != ALGO_VERSION
    ):
        logger.debug(
            "manifest 版本漂移，需要全量重建：path_root=%s schema=%s algo=%s",
            manifest.project_root,
            manifest.schema_version,
            manifest.algo_version,
        )
        return RebuildAction.FULL

    if _comparable_root(manifest.project_root) != _comparable_root(project_root):
        logger.debug(
            "manifest 项目根不匹配，需要全量重建：manifest=%s current=%s",
            manifest.project_root,
            _canonical_root(project_root),
        )
        return RebuildAction.FULL

    if (
        manifest.embedding_model != embedding_model
        or manifest.embedding_dim != embedding_dim
    ):
        logger.debug(
            "嵌入配置变化，仅需重建向量通道：model=%s->%s dim=%s->%s",
            manifest.embedding_model,
            embedding_model,
            manifest.embedding_dim,
            embedding_dim,
        )
        return RebuildAction.VECTOR_ONLY

    return RebuildAction.NONE
