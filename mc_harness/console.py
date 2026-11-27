import os
import sys
from datetime import datetime

from .strategy import LABELS, ROUTES


MATERIALS = {"raw_iron": "粗铁", "iron_ingot": "铁锭", "coal": "煤炭", "charcoal": "木炭"}
SLOTS = {"input": "原料槽", "fuel": "燃料槽", "output": "产物槽"}
COORDINATES = {"坐标", "起点", "矿点", "下一站", "交会点", "目标"}
COLORS = {
    "成就选择": "35",
    "模型请求": "35",
    "模型回执": "35",
    "路线选择": "36",
    "成就完成": "32",
    "循环检测": "33",
    "卡关改道": "33",
    "等待": "33",
    "生存接管": "33",
    "前置检查未通过": "33",
    "接口异常": "31",
    "死亡": "31",
}


def format_decision(data):
    target = data["目标"]
    if achievement := data.get("成就名称"):
        goal = f"当前成就 {achievement} ({target})"
    else:
        goal = f"当前目标 {data.get('目标名称', target)}"
    decision = f"[{data['来源']}] {goal} · 决策 {data['说明']} ({data['动作']})"
    if route := data.get("路线"):
        if route.get("kind") == "passage":
            decision += f" · 矿点 {tuple(route['target'])}"
        decision += f" · 下一站 {tuple(route['landing'])}"
        if route.get("complete") is False:
            decision += " · 先走已核对路段"
        else:
            decision += f" · 目标站位 {tuple(route['goal'])} · {route['reason']}"
    return decision


def objective_name(objective):
    route = ROUTES.get(objective)
    return LABELS.get(route[0] if route else objective, objective)


def format_value(value):
    if value is None:
        return ""
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, float):
        return f"{value:.2f}".rstrip("0").rstrip(".")
    if isinstance(value, (list, tuple)):
        return "、".join(format_value(item) for item in value)
    if isinstance(value, dict):
        return " / ".join(format_fields(value))
    return str(value)


def format_position(value):
    return "(" + ", ".join(format_value(axis) for axis in value) + ")"


def format_fields(data):
    for key, value in data.items():
        if (key in COORDINATES and isinstance(value, (tuple, list)) and len(value) == 3
                and all(type(axis) in (int, float) for axis in value)):
            formatted = format_position(value)
        else:
            formatted = format_value(value)
        if formatted:
            yield f"{key} {formatted}"


def format_operation(operation):
    match operation["op"]:
        case "put":
            material = MATERIALS.get(operation["item"], operation["item"])
            slot = SLOTS.get(operation["to"], operation["to"])
            return f"{material} ×{operation['count']} → {slot}"
        case "take":
            slot = SLOTS.get(operation["from"], operation["from"])
            return f"{slot} → 背包"
        case name:
            return name


def format_action(data):
    action = data["动作"]
    args = action["args"]
    details = [f"#{data['编号']} {action['summary']}"]
    pos = args.get("pos")
    target = args.get("target")
    if pos is None and isinstance(target, dict):
        pos = target.get("pos")
    if pos is None and all(axis in args for axis in "xyz"):
        pos = [args[axis] for axis in "xyz"]
    if pos is None and action["name"] == "control":
        pos = action.get("evidence")
    if pos:
        details.append(f"坐标 {format_position(pos)}")
    if (entity := action.get("target_entity")) is not None:
        details.append(f"实体 #{entity}")
    if item := args.get("item"):
        material = MATERIALS.get(item, item)
        details.append(f"{material} ×{args['count']}" if "count" in args else material)
    if "ms" in args:
        details.append(f"{args['ms']} 毫秒")
    details.extend(format_operation(operation) for operation in args.get("ops", ()))
    return " · ".join(details)


def event_detail(kind, data):
    match kind:
        case "动作执行":
            return format_action(data)
        case "动作结果":
            details = [f"#{data['编号']} {data['状态']}"]
            if data.get("原因"):
                details.append(data["原因"])
            if data.get("耗时") is not None:
                details.append(f"{data['耗时']:.2f} 秒")
        case "选定任务":
            return format_decision(data)
        case "模型请求":
            return f"比较 {data['候选数']} 个候选"
        case "模型回执":
            outcome = "有效选项" if data["有效"] else "无效选项"
            if data["有效"] and not data["三秒内"]:
                outcome = "有效选项，超过决策时限"
            return f"{outcome} · {data['耗时'] * 1000:.0f} 毫秒"
        case "成就选择":
            details = [data["来源"], data["成就名称"]]
            if "共备铁锭" in data:
                details.append(f"共备 {data['共备铁锭']} 块铁锭")
            if followup := data.get("后续成就"):
                details.append(f"接续 {objective_name(followup)}")
        case "成就完成":
            return f"{objective_name(data['进度'])} · +{data['点数']} 分"
        case "路线选择":
            return f"{data['来源']} · {objective_name(data['目标'])} · {data['方式']} · 矿点 {format_position(data['矿点'])}"
        case "循环检测":
            actions = " → ".join(data["动作"])
            return f"重复 {data['重复轮数']} 轮 · 起点 {format_position(data['起点'])} · {actions}"
        case "卡关改道":
            details = [data["来源"], objective_name(data["目标"]), data["动作"]]
            if failed := data.get("失败落脚点"):
                details.append("排除 " + "、".join(format_position(point) for point in failed))
        case "等待":
            details = [data["原因"], *format_fields({key: value for key, value in data.items() if key != "原因"})]
        case "矿物扫描":
            details = list(format_fields({key: value for key, value in data.items() if key != "接口"}))
        case _:
            details = list(format_fields(data))
    return " · ".join(details)


def print_live_event(at, kind, data):
    if kind == "动作准备":
        return
    clock = datetime.fromtimestamp(at).strftime("[%H:%M:%S]")
    badge = f"[{kind}]"
    supports_ansi = (os.name != "nt" or os.getenv("WT_SESSION") or os.getenv("ANSICON")
                     or os.getenv("TERM", "").startswith(("xterm", "screen", "tmux")))
    if sys.stdout.isatty() and supports_ansi and "NO_COLOR" not in os.environ and os.getenv("TERM") != "dumb":
        color = COLORS.get(kind, "36")
        if kind == "动作结果":
            color = "32" if data["状态"] == "已确认" else "33"
        clock = f"\x1b[2m{clock}\x1b[0m"
        badge = f"\x1b[{color}m{badge}\x1b[0m"
    detail = event_detail(kind, data)
    print(f"{clock} {badge} {detail}".rstrip(), flush=True)
