"""New multi-module agent framework (13 modules, see docs/MODULE_ARCHITECTURE.md).

Read-only modules run against a shared blackboard snapshot; the three executors
(mine/combat/navigate) share one action lock so the server never sees two
state-changing actions at once.  The engine loop never exits on failure.
"""
from .blackboard import Blackboard, Snapshot
from .action_lock import ActionLock
from .engine import Engine

__all__ = ["Blackboard", "Snapshot", "ActionLock", "Engine"]
