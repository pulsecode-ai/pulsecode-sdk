"""Shared helpers for making workspace directories valid git repositories."""

import threading
from pathlib import Path

from openhands.sdk.git.exceptions import GitCommandError, GitRepositoryError
from openhands.sdk.git.utils import run_git_command, validate_git_repository
from openhands.sdk.logger import get_logger


logger = get_logger(__name__)

# Conversations starting on the same new directory would otherwise race on
# .git/config.lock; a repeated `git init` is harmless.
_GIT_INIT_LOCK = threading.Lock()


def ensure_git_repository(working_dir: str | Path, *, create: bool = False) -> None:
    """Make ``working_dir`` a git repo if it isn't already one.

    We only run `git init` (no commit) — empty repos are handled by
    `get_valid_ref()` via GIT_EMPTY_TREE_HASH, and untracked files surface
    through `git ls-files --others`. Failures are logged, never raised, so
    callers (conversation startup, workspace registration, first index build)
    are not blocked when git is missing or init fails. With ``create=False``
    a missing directory is skipped silently — registering a typo'd path must
    stay inert, mirroring the ``ensure_background`` skip semantics.
    """
    path = Path(working_dir).expanduser()
    if create:
        path.mkdir(parents=True, exist_ok=True)
    elif not path.is_dir():
        logger.debug("Workspace %s does not exist; skipping git init", path)
        return
    try:
        validate_git_repository(path)
        return  # already a repo
    except GitRepositoryError:
        logger.debug("Workspace %s is not a git repository; running `git init`", path)

    try:
        with _GIT_INIT_LOCK:
            run_git_command(["git", "init"], path)
    except GitCommandError as e:
        # Don't block the caller if git is missing or init fails — the git
        # router is defensive and will return [] anyway.
        logger.warning("Failed to initialize git repository at %s: %s", path, e)
