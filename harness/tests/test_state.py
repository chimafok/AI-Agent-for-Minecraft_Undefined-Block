"""角色锁必须在同账户下互斥，并在退出后允许重新取得。"""
import tempfile
from unittest import TestCase

from mcagent.api import MinecraftError
from mcagent.state import RunnerLease


class RunnerLeaseTest(TestCase):
    def test_same_role_cannot_acquire_second_lock(self):
        with tempfile.TemporaryDirectory() as directory:
            first = RunnerLease("Synthetic-User", directory=directory)
            second = RunnerLease("synthetic-user", directory=directory)
            with first:
                with self.assertRaises(MinecraftError) as error:
                    second.acquire()
                self.assertEqual(error.exception.code, "runner_active")
                self.assertNotIn("synthetic-user", str(first.path))
            with second:
                self.assertIsNotNone(second.file)

    def test_exception_releases_lease_and_different_roles_do_not_conflict(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(RuntimeError):
                with RunnerLease("first", directory=directory):
                    with RunnerLease("second", directory=directory):
                        raise RuntimeError("模拟进程任务异常")
            with RunnerLease("first", directory=directory):
                pass

    def test_invalid_username_and_duplicate_acquire_are_refused(self):
        with self.assertRaises(ValueError):
            RunnerLease("")
        with tempfile.TemporaryDirectory() as directory:
            with RunnerLease("synthetic", directory=directory) as lease:
                with self.assertRaises(RuntimeError):
                    lease.acquire()
