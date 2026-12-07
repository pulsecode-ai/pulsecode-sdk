"""按查询类型选择检索通道的轻量分类器。

该模块只做纯字符串/正则判断，不调用 LLM、不引入新依赖。返回值直接对应
``IndexManager.search`` 已有的 ``mode`` 取值：

- ``"graph"``：跑 lexical + graph 两路。适合精确符号与结构关系查询：词法
  通道命中符号/路径，图通道沿着已索引的依赖边扩展调用方与被调用方。
- ``"hybrid"``：跑 lexical + vector + graph 三路。适合自然语言与无法确定
  意图的查询，保留语义向量召回的兜底能力。

分类是保守的：只有高置信的符号/结构线索才判 ``"graph"``，其余一律
``"hybrid"``，避免为了省一次向量召回而丢失语义命中。
"""

from __future__ import annotations

import re


# 结构关系：调用链、引用、依赖与影响面分析。中英文混排均可命中。
_STRUCTURAL_RE = re.compile(
    r"调用|引用|依赖|影响|谁用|被谁|上游|下游"
    r"|callers?|callees?|references?|depends(?:\s+on)?|impact"
    r"|used\s+by|who\s+calls|call\s+sites?|dependenc(?:y|ies)",
    re.IGNORECASE,
)

# 精确符号：被引号/反引号包裹的片段。
_QUOTED_RE = re.compile(r"\"[^\"\n]+\"|'[^'\n]+'|`[^`\n]+`")

# 下划线/驼峰风格的标识符，允许出现在中文句子里。
_IDENTIFIER_RE = re.compile(r"[A-Za-z][A-Za-z0-9]*_[A-Za-z0-9_]+")

# 无空白单 token：只允许常见路径/命名空间分隔符，且必须含其中之一。
_SINGLE_TOKEN_RE = re.compile(r"^[A-Za-z0-9_./\\:$-]{1,64}$")
_SINGLE_TOKEN_DELIM_RE = re.compile(r"[_.:/\\-]")
_WHITESPACE_RE = re.compile(r"\s")

# 装饰器 token（如 ``@app.get``、``@app.post``）。
_DECORATOR_RE = re.compile(r"@[\w.]+")

# 整条查询是单个驼峰类名；连续大写缩写段（如 ``APIRouter``）也允许。
_CAMEL_CLASS_RE = re.compile(r"^[A-Z][A-Za-z0-9]*(?:[A-Z][A-Za-z0-9]*)+$")

# 源码声明语句：def/class/import/from/...。
_CODE_DECL_RE = re.compile(
    r"^(?:def|class|import|from|func|function|const|let|var)\s+\w+",
    re.IGNORECASE,
)

# 全大写常量/错误码，以及连字符错误码（如 SH-S001）。
_UPPER_CONSTANT_RE = re.compile(r"^[A-Z][A-Z0-9_]{2,}$")
_ERROR_CODE_RE = re.compile(r"-[A-Z0-9]{2,}")

# 源码扩展名与显式路径分隔符。
_SOURCE_EXT_RE = re.compile(
    r"\.(?:py|ts|tsx|js|java|go|rs|cpp|c|h)\b",
    re.IGNORECASE,
)

# 自然语言：问句与句子长度。
_CN_QUESTION_RE = re.compile(
    r"怎么|如何|为什么|为何|哪里|在哪|哪个|哪些|是否|能不能|可以吗|是什么|多少"
)
_EN_QUESTION_RE = re.compile(
    r"\b(?:how|why|where|what|which|who|when|can|should|does|is|are)\b",
    re.IGNORECASE,
)
_CN_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")


def _looks_like_exact_symbol(text: str) -> bool:
    """高置信精确符号：标识符、声明、常量、路径、装饰器或引号包裹片段。"""
    stripped = text.strip()
    if _QUOTED_RE.search(text):
        return True
    if _DECORATOR_RE.search(text):
        return True
    if "::" in text:
        return True
    if _IDENTIFIER_RE.search(text):
        return True
    if _CODE_DECL_RE.search(text):
        return True
    if _UPPER_CONSTANT_RE.fullmatch(text):
        return True
    if _ERROR_CODE_RE.search(text):
        return True
    if _SOURCE_EXT_RE.search(text):
        return True
    if "/" in text or "\\" in text:
        return True
    # 驼峰类名只在整条查询无空白（单 token）时生效，避免把句子里的
    # 驼峰词误判为精确符号。
    if not _WHITESPACE_RE.search(stripped) and _CAMEL_CLASS_RE.fullmatch(stripped):
        return True
    return bool(
        not _WHITESPACE_RE.search(stripped)
        and _SINGLE_TOKEN_RE.fullmatch(stripped)
        and _SINGLE_TOKEN_DELIM_RE.search(stripped)
    )


def _looks_like_natural_language(text: str) -> bool:
    """自然语言查询：问句、较长的空格分词或较长的中文句子。"""
    if "?" in text or "？" in text:
        return True
    if _CN_QUESTION_RE.search(text):
        return True
    if _EN_QUESTION_RE.search(text):
        return True
    if len(text.split()) >= 4:
        return True
    return len(_CN_CHAR_RE.findall(text)) >= 12


def classify_query(query: str) -> str:
    """把查询分类为 ``"graph"`` 或 ``"hybrid"`` 检索模式。

    ``"graph"`` 表示 lexical + graph 两路（词法命中符号，图扩依赖）；
    ``"hybrid"`` 表示 lexical + vector + graph 三路（保留语义召回）。

    判定顺序为结构关系 → 精确符号 → 自然语言 → 保守兜底；命中即返回，
    因此精确符号优先于疑问词，符合「已知符号即走图」的意图。
    """
    text = (query or "").strip()
    if not text:
        return "hybrid"
    if _STRUCTURAL_RE.search(text):
        return "graph"
    if _looks_like_exact_symbol(text):
        return "graph"
    if _looks_like_natural_language(text):
        return "hybrid"
    return "hybrid"
