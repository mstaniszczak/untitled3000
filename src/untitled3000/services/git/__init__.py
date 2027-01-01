"""Git service: CLI runner with a command log, repository discovery and operations.

wx-free; everything runs on the AsyncRuntime loop. See ``docs/dev/git.md``.
"""

from untitled3000.services.git.commandlog import CommandLog, CommandRecord, format_command
from untitled3000.services.git.config import GitSettings, settings_from
from untitled3000.services.git.errors import (
    GitError,
    GitException,
    GitNotFound,
    GitTimeout,
    NotARepository,
)
from untitled3000.services.git.graph import GraphLayout, RowGraph, Segment
from untitled3000.services.git.history import (
    LogFilters,
    LogParser,
    LogQuery,
    group_refs,
    log_args,
)
from untitled3000.services.git.models import (
    BlameCommit,
    BlameLine,
    Branch,
    BranchStatus,
    ChangedFile,
    Commit,
    LogRow,
    MergeState,
    PickResult,
    PushRef,
    PushResult,
    RefInfo,
    RefLabel,
    RefNode,
    RefSnapshot,
    Remote,
    RepoWatch,
    Status,
    StatusEntry,
    SubmoduleState,
)
from untitled3000.services.git.repo import GitRepo, RepoLocation, discover
from untitled3000.services.git.runner import GitOutput, GitRunner, Progress, parse_progress

__all__ = [
    "BlameCommit",
    "BlameLine",
    "Branch",
    "BranchStatus",
    "ChangedFile",
    "CommandLog",
    "CommandRecord",
    "Commit",
    "GitError",
    "GitException",
    "GitNotFound",
    "GitOutput",
    "GitRepo",
    "GitRunner",
    "GitSettings",
    "GitTimeout",
    "GraphLayout",
    "LogFilters",
    "LogParser",
    "LogQuery",
    "LogRow",
    "MergeState",
    "NotARepository",
    "PickResult",
    "Progress",
    "PushRef",
    "PushResult",
    "RefInfo",
    "RefLabel",
    "RefNode",
    "RefSnapshot",
    "Remote",
    "RepoLocation",
    "RepoWatch",
    "RowGraph",
    "Segment",
    "Status",
    "StatusEntry",
    "SubmoduleState",
    "discover",
    "format_command",
    "group_refs",
    "log_args",
    "parse_progress",
    "settings_from",
]
