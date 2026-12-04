import asyncio
from contextlib import asynccontextmanager, redirect_stdout
import io
import json
import math
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from mc_harness.journal import Journal
from tests.lan import run_local


class LocalFullTest(IsolatedAsyncioTestCase):
    async def test_same_run_continues_after_pause_with_a_new_lan_port(self):
        first_score = min(run_local.REQUIRED)
        attempts = []
        observed_inventory = []
        windows = []

        class Game:
            token = None

            async def login(self):
                pass

            async def observe(self, endpoint, params=None):
                if endpoint == "status":
                    return {"ready": True, "alive": True, "gamemode": "survival",
                            "dimension": "overworld" if len(attempts) == 1 else "nether"}
                if endpoint == "inventory":
                    observed_inventory.append(len(attempts))
                    return {"items": []}
                return {"ready": True, "advancements": []}

        @asynccontextmanager
        async def connect(args, settings):
            attempts.append((args.lan_bot_name, args.lan_auth, args.mode, args.lan_port))
            yield Game()

        def make_runtime(api, observer, probe, journal, **kwargs):
            async def run(start, finish, *, route_finished):
                windows.append((start, finish))
                if len(windows) == 1:
                    await journal.event("成就路线检查点", state={"stage": 9, "nether_started": time.time()})
                    await journal.score([(first_score, start, 5)])
                    raise asyncio.CancelledError
                checkpoint = await journal.achievement_checkpoint()
                self.assertEqual(checkpoint["stage"], 9)
                self.assertGreater(checkpoint["nether_started"], start + 3000)
                checkpoint.update(stage=13, nether_returned=True)
                self.assertFalse(await route_finished(checkpoint, run_local.REQUIRED))
                await journal.score([(name, start, 5) for name in run_local.REQUIRED])
                await journal.event("成就路线检查点", state=checkpoint)
                self.assertTrue(await route_finished(checkpoint, run_local.REQUIRED))
                return "目标完成"

            return SimpleNamespace(run=run)

        with TemporaryDirectory() as directory:
            state_dir = Path(directory)
            first = run_local.options(["--lan-port", "12345", "--mode", "hybrid", "--lan-auth", "offline"])
            first.state_dir = state_dir
            resumed = run_local.options(["--lan-port", "12346"])
            resumed.state_dir = state_dir
            with (redirect_stdout(io.StringIO()), patch.object(run_local, "game_connection", connect),
                  patch.object(run_local, "Runtime", make_runtime), patch.object(run_local, "Advisor") as advisor):
                advisor.from_settings.return_value.close = AsyncMock()
                with self.assertRaises(asyncio.CancelledError):
                    await run_local.run_live(first)
                folder = state_dir / first.run_id
                result_path = folder / "result.json"
                self.assertEqual(json.loads(result_path.read_text(encoding="utf-8"))["驗收"], "已暫停")
                with patch.object(run_local, "time") as later:
                    later.time.return_value = time.time() + 3600
                    self.assertEqual(await run_local.run_live(resumed), 0)
                self.assertEqual(await run_local.run_live(resumed), 0)
            self.assertEqual(json.loads(result_path.read_text(encoding="utf-8"))["驗收"], "PASS")
            events = [json.loads(line)["类型"] for line in
                      (folder / "events.jsonl").read_text(encoding="utf-8").splitlines()]
            self.assertEqual(events.count("測試空背包開局"), 1)
            self.assertEqual(events.count("本機測試續跑"), 1)
            self.assertEqual(events.count("成就完成"), len(run_local.REQUIRED))

        self.assertEqual(observed_inventory, [1])
        self.assertEqual(attempts, [(first.lan_bot_name, "offline", "hybrid", port) for port in (12345, 12346)])
        self.assertEqual(windows[0], windows[1])
        self.assertTrue(math.isinf(windows[1][1]))

    async def test_legacy_profile_keeps_its_role_when_reopening_without_a_deadline(self):
        with TemporaryDirectory() as directory:
            journal = Journal(Path(directory) / "runtime.sqlite3", "local-old")
            await journal.initialize()
            profile = {"角色": "LocalOld", "模式": "hybrid", "連接埠": 12345}
            start, _ = await journal.open_run(time.time() - 3600, 1, profile)
            _, finish, saved, last_activity = await journal.run_configuration()
            args = run_local.options(["--lan-port", "12346", "--lan-auth", "offline", "--duration", "0"])
            run_local.configure_bot(args, saved)
            self.assertLess(finish, time.time())
            self.assertEqual(last_activity, start)
            self.assertEqual((args.lan_bot_name, args.mode, args.lan_auth), ("LocalOld", "hybrid", "offline"))
            self.assertEqual(await journal.open_run(start, args.duration, saved), (start, math.inf))
