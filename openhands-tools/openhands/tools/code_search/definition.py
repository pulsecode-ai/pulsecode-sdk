"""Code search tool over the workspace retrieval index."""

from collections.abc import Sequence
from typing import TYPE_CHECKING, ClassVar, Literal

from pydantic import Field

from openhands.sdk.tool import (
    Action,
    DeclaredResources,
    Observation,
    ToolAnnotations,
    ToolDefinition,
    register_tool,
)


if TYPE_CHECKING:
    from openhands.sdk.conversation.state import ConversationState


class CodeSearchAction(Action):
    """Schema for code_search operations."""

    action: Literal["search", "status", "rebuild"] = Field(
        description=(
            "Operation to run: 'search' for retrieval, 'status' for index coverage, "
            "or 'rebuild' for a full re-index."
        )
    )
    query: str | None = Field(
        default=None,
        description="Search query; required when action is 'search'.",
    )
    mode: Literal["hybrid", "lexical", "vector", "graph"] = Field(
        default="hybrid",
        description="Retrieval mode; 'hybrid' fuses lexical, vector and graph.",
    )
    top_k: int = Field(
        default=10,
        ge=1,
        le=50,
        description="Maximum number of hits to return (1-50).",
    )
    path_filter: str | None = Field(
        default=None,
        description="Optional substring filter applied to result paths.",
    )


class CodeSearchObservation(Observation):
    """Observation from code_search operations."""

    action: str = Field(description="The action that was executed")
    results_count: int = Field(
        default=0, description="Number of hits returned by a search"
    )


TOOL_DESCRIPTION = """Search the workspace code index.
* action="search" runs a retrieval and renders hits as
  `path:start-end (score=..., sources=...)` followed by a code snippet.
* action="status" reports index coverage, channel health, and the last error.
* action="rebuild" rebuilds the whole index; use it when results look stale.
* Optional filters: mode (hybrid/lexical/vector/graph), top_k (1-50), path_filter.
* When nothing matches, try action="rebuild" and search again.
"""


CODE_SEARCH_PROMPT_GUIDANCE = """\
<CODE_SEARCH>
**MANDATORY RULE — READ THIS BEFORE CALLING ANY OTHER TOOL.**
* You MUST call `code_search` FIRST for every code-location task, including:
  finding where something is implemented, how a feature works, a function /
  class / symbol / definition / call site, or answering "where is X" and
  "how does Y work".
* You MUST NOT use `terminal` to locate code. `grep`, `rg`, `ag`, `find`,
  `select-string`, recursive PowerShell `Get-ChildItem`, `dir /s`, `ls -R`,
  `Get-Content`, `cat`, or `type` over source files are FORBIDDEN for locating
  code or reading source. On workspaces with a ready index the terminal guard
  blocks these commands and answers them with `code_search` results instead.
* This workspace has a persistent, three-channel code index (lexical +
  vector + graph). `code_search` queries it and returns ranked
  `path:start-end` hits in milliseconds, which is orders of magnitude faster
  and more precise than scanning the whole repository.
* `mode` is auto-routed: OMIT it in almost every call. The platform classifies
  the query and selects the channels for you:
  - exact symbols / structural relations (callers, references, dependencies,
    impact) run lexical + graph, which resolves the symbol and follows its
    dependency edges;
  - natural-language questions run all three channels
    (lexical + vector + graph), keeping semantic recall.
* Only when you already know the exact symbol and need maximum speed, pass
  `mode="lexical"` explicitly.
* After a search, use `read_file` / `file_editor` to inspect the best hits.
* Only AFTER `code_search` returns nothing useful may you fall back to
  `grep` / `glob` / filesystem listing, and only when you need an exact byte
  pattern the index cannot express. Prefer several focused `code_search`
  queries over one broad filesystem search.
</CODE_SEARCH>"""  # noqa: E501


class CodeSearchTool(ToolDefinition[CodeSearchAction, CodeSearchObservation]):
    """A ToolDefinition that automatically initializes a CodeSearchExecutor."""

    catalog_description: ClassVar[str] = (
        "Search the workspace code index by keywords or intent."
    )

    def declared_resources(self, action: Action) -> DeclaredResources:
        """Declare resource usage for parallel execution.

        The index manager serializes its own reads/writes with an in-process
        lock plus a project-level file lock, so all actions can run lock-free
        at the framework level.
        """
        if not isinstance(action, CodeSearchAction):
            raise TypeError(f"Expected CodeSearchAction, got {type(action).__name__}")
        return DeclaredResources(keys=(), declared=True)

    @classmethod
    def create(
        cls,
        conv_state: "ConversationState",
    ) -> Sequence["CodeSearchTool"]:
        """Initialize CodeSearchTool with a CodeSearchExecutor.

        Args:
            conv_state: Conversation state to get the working directory from.
        """
        # Import here to avoid circular imports
        from openhands.tools.code_search.impl import CodeSearchExecutor

        workspace = conv_state.workspace
        working_dir = workspace.working_dir if workspace is not None else None
        executor = CodeSearchExecutor(working_dir=working_dir)

        description = TOOL_DESCRIPTION
        if working_dir:
            description += (
                f"\n\nYour current working directory is: {working_dir}\n"
                "The index covers this workspace."
            )

        return [
            cls(
                description=description,
                action_type=CodeSearchAction,
                observation_type=CodeSearchObservation,
                annotations=ToolAnnotations(
                    title="code_search",
                    readOnlyHint=False,
                    destructiveHint=False,
                    idempotentHint=True,
                    openWorldHint=False,
                ),
                prompt_guidance=CODE_SEARCH_PROMPT_GUIDANCE,
                executor=executor,
            )
        ]


# Automatically register the tool when this module is imported
register_tool(CodeSearchTool.name, CodeSearchTool)
