"""Human-readable live view of what the agent is doing.

JSON lines are precise but unreadable while a run is in progress.  This module
prints two things per step, and nothing else:

  * what member B decided (the strategy's reason and the chosen action)
  * what member C's executor then did with it (success, failure, timing)

Enable with ``--pretty`` on the runner.
"""
from __future__ import annotations

import shutil
import sys
import time

RESET = "\033[0m"
DIM = "\033[2m"
BOLD = "\033[1m"
CYAN = "\033[36m"     # B: planning
GREEN = "\033[32m"    # C: success
RED = "\033[31m"      # C: failure
YELLOW = "\033[33m"   # C: uncertain / skipped
MAGENTA = "\033[35m"  # goal / milestones


def _supports_color(stream):
    return bool(getattr(stream, "isatty", lambda: False)())


class WatchPrinter:
    def __init__(self, stream=None, width=None):
        self.stream = stream or sys.stdout
        self.color = _supports_color(self.stream)
        self.width = width or shutil.get_terminal_size((100, 20)).columns
        self._last_step = None
        self._started = time.monotonic()

    # -- internals ---------------------------------------------------------
    def _c(self, code, text):
        return f"{code}{text}{RESET}" if self.color else text

    def _rule(self, label, code=DIM):
        label = f" {label} "
        side = max(0, self.width - len(label) - 2)
        left = side // 2
        return self._c(code, "─" * left + label + "─" * (side - left))

    def _write(self, text):
        self.stream.write(text + "\n")
        self.stream.flush()

    # -- public ------------------------------------------------------------
    def planning(self, step, source=None):
        """Called just before the decision is made."""
        if step != self._last_step:
            self._last_step = step
            self._write(self._rule(f"步骤 {step}"))

    @staticmethod
    def _clean_reason(reason):
        """Drop the layer tags the strategy prefixes so the line reads as prose."""
        text = str(reason or "").strip()
        for prefix in ("[strategy] ", "[trapped] ", "[rescue] "):
            while text.startswith(prefix):
                text = text[len(prefix):]
        # "[iron_ingot 5分] " style goal tags
        if text.startswith("[") and "] " in text[:40]:
            text = text.split("] ", 1)[1]
        return text.strip()

    def decision(self, step, decision, source=None):
        """Member B's answer: why + what."""
        reason = self._clean_reason(decision.get("reason"))
        action = decision.get("action")
        args = decision.get("args") or {}
        tag = {"skill": "技能", "model": "模型",
               "skill_fallback": "技能(兜底)"}.get(source or "", source or "?")
        self._write(self._c(CYAN, f"  B 想   {reason}"))
        self._write(self._c(CYAN, f"  B 做   {action} {self._fmt_args(action, args)}")
                    + self._c(DIM, f"   [{tag}]"))

    def action(self, step, execution, result=None, error=None):
        """Member C's executor outcome."""
        status = (execution or {}).get("status") or "?"
        elapsed = (execution or {}).get("elapsed_ms")
        took = self._c(DIM, f" ({elapsed:.0f}ms)" if isinstance(elapsed, (int, float)) else "")
        if status == "success":
            detail = self._result_summary(result)
            self._write(self._c(GREEN, f"  C 行   ✅ {detail}") + took)
        elif status == "unknown":
            code = (error or {}).get("code") or "unconfirmed"
            self._write(self._c(YELLOW, f"  C 行   ⚠️  结果未确认（{code}）") + took)
        else:
            code = (error or {}).get("code") or "failed"
            message = str((error or {}).get("message") or "")[:60]
            self._write(self._c(RED, f"  C 行   ❌ {code}") +
                        (self._c(DIM, f"  {message}") if message else "") + took)

    def note(self, text, code=MAGENTA):
        self._write(self._c(code, f"  ★ {text}"))

    # -- formatting helpers ------------------------------------------------
    @staticmethod
    def _fmt_args(action, args):
        if not isinstance(args, dict):
            return ""
        if action in ("dig", "place") and args.get("pos"):
            pos = args["pos"]
            return f"@{pos[0]},{pos[1]},{pos[2]}"
        if action == "move_to":
            pos = args.get("pos")
            if pos:
                return f"→ {pos[0]},{pos[1]},{pos[2]}"
            if args.get("entity_id") is not None:
                return f"→ 实体 {args['entity_id']}"
        if action == "craft":
            return f"{args.get('item')} ×{args.get('count', 1)}"
        if action in ("place", "equip", "use_item"):
            return str(args.get("item"))
        if action == "attack":
            return f"实体 {args.get('entity_id')}"
        if action == "window/act":
            target = (args.get("target") or {}).get("pos")
            return f"@{target}" if target else ""
        shown = {k: args[k] for k in list(args)[:2]}
        return str(shown) if shown else ""

    @staticmethod
    def _result_summary(result):
        if not isinstance(result, dict):
            return "完成"
        for key in ("dug", "crafted", "placed", "equipped", "used", "attacked",
                    "waited", "sent"):
            if result.get(key) is not None:
                value = result[key]
                if key == "dug":
                    return f"挖掉 {value}"
                if key == "crafted":
                    count = result.get("gained")
                    return f"合成 {value}" + (f" ×{count}" if count else "")
                if key == "placed":
                    return f"放下 {value}"
                if key == "waited":
                    return f"等待 {value}s"
                return f"{key} {value}"
        pos = result.get("pos")
        if isinstance(pos, list) and len(pos) == 3:
            return f"到位 {round(pos[0])},{round(pos[1])},{round(pos[2])}"
        blocks = result.get("blocks")
        if isinstance(blocks, list):
            return f"找到 {len(blocks)} 个"
        return "完成"
