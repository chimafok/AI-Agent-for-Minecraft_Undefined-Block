"""成员 C 的角色锁与安全事件游标；进程退出时由操作系统释放锁。"""
from __future__ import annotations

import hashlib
import os
import tempfile
from pathlib import Path

from .api import MinecraftError, TransportError


def normalize_event_window(raw, since):
    """严格消费本次安全检查的事件窗口，不重置会话游标。"""
    items = raw.get("events")
    cursor = raw.get("last_seq", since)
    if (not isinstance(items, list) or not isinstance(cursor, int) or isinstance(cursor, bool)
            or cursor < since):
        raise TransportError("events: 无法取得有效安全事件窗口")
    events, seen = [], set()
    for event in items:
        seq = event.get("seq") if isinstance(event, dict) else None
        if not isinstance(seq, int) or isinstance(seq, bool) or seq < 0:
            raise TransportError("events: 事件序号无效")
        if seq > since and seq not in seen:
            events.append(event)
            seen.add(seq)
    return {**raw, "events": events, "last_seq": max([cursor, since, *seen])}


class RunnerLease:
    """同一电脑上的正式入口在登录前取得角色锁，避免重复登录挤掉 Token。"""

    def __init__(self, username, *, directory=None):
        if not isinstance(username, str) or not username.strip():
            raise ValueError("角色锁需要非空用户名")
        identity = hashlib.sha256(username.strip().casefold().encode("utf-8")).hexdigest()
        self.path = Path(directory or Path(tempfile.gettempdir()) / "mcagent-runner-locks") / f"{identity}.lock"
        self.file = None

    def acquire(self):
        if os.environ.get("MC_AGENT_SKIP_LEASE") == "1":
            # Local test escape hatch: on Windows a crashed run can leave the
            # file lock held by a dead process handle until the machine clears
            # it, which makes the harness unusable.  Never set this on a shared
            # machine.
            return self
        if self.file is not None:
            raise RuntimeError("当前实例已持有角色锁")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        file = self.path.open("a+b")
        try:
            if self.path.stat().st_size == 0:
                file.write(b"0")
                file.flush()
            file.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            file.close()
            raise MinecraftError("runner_active", "该角色已有运行中的 Agent，请先结束原进程") from None
        self.file = file
        return self

    def release(self):
        file, self.file = self.file, None
        if file is None:
            return
        try:
            file.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(file.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(file.fileno(), fcntl.LOCK_UN)
        finally:
            file.close()

    def __enter__(self):
        return self.acquire()

    def __exit__(self, *_):
        self.release()
