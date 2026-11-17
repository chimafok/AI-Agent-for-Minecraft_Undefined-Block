"""成员 C 的角色运行锁；锁由操作系统在进程退出时释放。"""
from __future__ import annotations

import hashlib
import os
import tempfile
from pathlib import Path

from .api import MinecraftError


class RunnerLease:
    """同一电脑上的正式入口在登录前取得角色锁，避免重复登录挤掉 Token。"""

    def __init__(self, username, *, directory=None):
        if not isinstance(username, str) or not username.strip():
            raise ValueError("角色锁需要非空用户名")
        identity = hashlib.sha256(username.strip().casefold().encode("utf-8")).hexdigest()
        self.path = Path(directory or Path(tempfile.gettempdir()) / "mcagent-runner-locks") / f"{identity}.lock"
        self.file = None

    def acquire(self):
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
