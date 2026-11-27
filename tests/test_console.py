import io
import json
import os
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from mc_harness.console import print_live_event
from mc_harness.journal import LiveTestLog


class Terminal(io.StringIO):
    def isatty(self):
        return True


class ConsoleTests(unittest.TestCase):
    def test_human_summary_keeps_original_jsonl_event(self):
        data = {"编号": 3, "动作": {"name": "window/act", "summary": "投入熔炼原料", "args": {
            "target": {"pos": [-1, 64, 0]},
            "ops": [{"op": "put", "item": "raw_iron", "count": 7, "to": "input"}],
        }}}
        output = io.StringIO()
        log = io.StringIO()
        with redirect_stdout(output):
            LiveTestLog(log, "练习")(0, "动作执行", data)
        self.assertIn("[动作执行] #3 投入熔炼原料 · 坐标 (-1, 64, 0) · 粗铁 ×7 → 原料槽", output.getvalue())
        self.assertNotIn("\x1b", output.getvalue())
        self.assertEqual(json.loads(log.getvalue()), {"时间": 0, "场次": "练习", "类型": "动作执行", "数据": data})

    def test_partial_route_shows_progress_and_keeps_diagnostics_in_jsonl(self):
        data = {"目标": "diamond", "来源": "规则", "说明": "开路", "动作": "dig",
                "路线": {"kind": "passage", "target": [7, 64, 0], "landing": [1, 64, 0],
                       "goal": [2, 64, 0], "complete": False, "reason": "达到寻路时间上限"}}
        output, log = io.StringIO(), io.StringIO()
        with redirect_stdout(output):
            LiveTestLog(log, "练习")(0, "选定任务", data)
        self.assertIn("下一站 (1, 64, 0) · 先走已核对路段", output.getvalue())
        self.assertNotIn("达到寻路时间上限", output.getvalue())
        self.assertEqual(json.loads(log.getvalue())["数据"], data)

    def test_color_applies_to_interactive_status_and_can_be_disabled(self):
        data = {"编号": 3, "状态": "已确认", "耗时": 0.1}
        enabled, disabled = Terminal(), Terminal()
        with patch.dict(os.environ, {"TERM": "xterm-256color"}, clear=True):
            with redirect_stdout(enabled):
                print_live_event(0, "动作结果", data)
            with patch.dict(os.environ, {"NO_COLOR": "1"}), redirect_stdout(disabled):
                print_live_event(0, "动作结果", data)
        self.assertIn("\x1b[32m[动作结果]\x1b[0m", enabled.getvalue())
        self.assertNotIn("\x1b", disabled.getvalue())
        self.assertIn("[动作结果] #3 已确认 · 0.10 秒", disabled.getvalue())

    def test_model_selection_shows_human_goal_labels(self):
        output = io.StringIO()
        with redirect_stdout(output):
            print_live_event(0, "成就选择", {
                "成就": "minecraft:story/iron_tools", "成就名称": "制作铁镐", "来源": "模型",
                "共备铁锭": 7, "后续成就": "minecraft:story/obtain_armor",
            })
        self.assertIn("[成就选择] 模型 · 制作铁镐 · 共备 7 块铁锭 · 接续 制作铁靴", output.getvalue())
