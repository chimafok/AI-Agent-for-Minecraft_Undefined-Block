import asyncio
import json
import os
import sqlite3
import time
from collections import Counter
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from .world import cell


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def format_decision(data):
    target = data["目标"]
    if achievement := data.get("成就名称"):
        goal = f"当前成就 {achievement} ({target})"
    else:
        goal = f"当前目标 {data.get('目标名称', target)}"
    decision = f"[{data['来源']}] {goal} · 决策 {data['说明']} ({data['动作']})"
    if route := data.get("路线"):
        decision += f" · 下一站 {tuple(route['landing'])} · 目标站位 {tuple(route['goal'])} · {route['reason']}"
    return decision


def print_live_event(at, kind, data):
    if kind == "动作准备":
        return
    if kind == "动作执行":
        action = data["动作"]
        detail = f"#{data['编号']} {action['summary']} ({action['name']}) {encode(action['args'])}"
    elif kind == "动作结果":
        detail = f"#{data['编号']} {data['状态']}"
        if data.get("原因"):
            detail += f" · {data['原因']}"
        if data.get("耗时") is not None:
            detail += f" · {data['耗时']:.2f} 秒"
    elif kind == "选定任务":
        detail = format_decision(data)
    elif kind == "矿物扫描":
        detail = encode({key: value for key, value in data.items() if key != "接口"})
    else:
        detail = encode(data) if data else ""
    clock = datetime.fromtimestamp(at).strftime("%H:%M:%S")
    print(f"[{clock}] [{kind}] {detail}".rstrip(), flush=True)


class LiveTestLog:
    def __init__(self, stream, run_id):
        self.stream = stream
        self.run_id = run_id

    def __call__(self, at, kind, data):
        self.stream.write(encode({"时间": at, "场次": self.run_id, "类型": kind, "数据": data}) + "\n")
        self.stream.flush()
        print_live_event(at, kind, data)


@contextmanager
def lease(path):
    """在同一状态目录内只运行一个控制进程。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        if os.fstat(handle.fileno()).st_size == 0:
            handle.write(b"\0")
            handle.flush()
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RuntimeError("状态目录已有一个运行中的 Harness") from exc
        yield


class Journal:
    def __init__(self, path, run_id, *, live_log=None):
        self.path = Path(path)
        self.run_id = run_id
        self.live_log = live_log
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def _use(self, fn, *args):
        connection = sqlite3.connect(self.path, timeout=8)
        connection.row_factory = sqlite3.Row
        try:
            with connection:
                return fn(connection, *args)
        finally:
            connection.close()

    async def _run(self, fn, *args):
        return await asyncio.to_thread(self._use, fn, *args)

    async def initialize(self):
        def work(db):
            db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS runs (
                name TEXT PRIMARY KEY, start REAL NOT NULL,
                finish REAL NOT NULL, profile TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS actions (
                id INTEGER PRIMARY KEY, run TEXT NOT NULL, at REAL NOT NULL,
                action TEXT NOT NULL, result TEXT
            );
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY, run TEXT NOT NULL, at REAL NOT NULL,
                kind TEXT NOT NULL, data TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS scores (
                run TEXT NOT NULL, advancement TEXT NOT NULL,
                at REAL NOT NULL, points INTEGER NOT NULL, PRIMARY KEY(run, advancement)
            );
            CREATE TABLE IF NOT EXISTS model_requests (
                slot TEXT PRIMARY KEY, run TEXT NOT NULL, expires_at REAL NOT NULL
            );
            """)
            db.execute("BEGIN IMMEDIATE")
            if "expires_at" not in {row["name"] for row in db.execute("PRAGMA table_info(model_requests)")}:
                db.execute("ALTER TABLE model_requests ADD COLUMN expires_at REAL NOT NULL DEFAULT 0")
        await self._run(work)

    async def open_run(self, start, duration, profile):
        def work(db):
            data = encode(profile)
            db.execute("INSERT OR IGNORE INTO runs VALUES (?,?,?,?)",
                       (self.run_id, start, start + duration, data))
            row = db.execute("SELECT * FROM runs WHERE name=?", (self.run_id,)).fetchone()
            if row["profile"] != data:
                raise ValueError("场次设置与检查点不一致，请使用原设置或新场次编号")
            return row["start"], row["finish"]
        return await self._run(work)

    async def event(self, kind, **data):
        await self._run(lambda db: db.execute(
            "INSERT INTO events(run,at,kind,data) VALUES (?,?,?,?)",
            (self.run_id, time.time(), kind, encode(data))))
        self.trace(kind, **data)

    def trace(self, kind, **data):
        if self.live_log is not None:
            self.live_log(time.time(), kind, data)

    async def start_action(self, action):
        ident = await self._run(lambda db: db.execute(
            "INSERT INTO actions(run,at,action) VALUES (?,?,?)",
            (self.run_id, time.time(), encode(action))).lastrowid)
        self.trace("动作准备", 编号=ident, 意图=action)
        return ident

    async def finish_action(self, ident, outcome):
        await self._run(lambda db: db.execute("UPDATE actions SET result=? WHERE id=? AND run=?",
                                              (encode(outcome), ident, self.run_id)))
        self.trace("动作结果", 编号=ident, **outcome)

    async def pending_actions(self):
        def work(db):
            rows = db.execute("SELECT id,action FROM actions WHERE run=? AND result IS NULL ORDER BY id",
                              (self.run_id,))
            return [(row["id"], json.loads(row["action"])) for row in rows]
        return await self._run(work)

    async def confirmed_station_actions(self):
        def work(db):
            rows = db.execute("""
                SELECT action FROM actions WHERE run=? AND json_extract(result, '$.状态')='已确认'
                AND (
                    json_extract(action, '$.action.name') IN ('craft', 'window/act')
                    OR (json_extract(action, '$.action.name')='place'
                        AND json_extract(action, '$.action.item') IN ('crafting_table', 'furnace'))
                    OR (json_extract(action, '$.action.name')='dig'
                        AND json_extract(action, '$.action.block') IN ('crafting_table', 'furnace'))
                ) ORDER BY id
            """, (self.run_id,))
            return [json.loads(row['action']) for row in rows]
        return await self._run(work)

    async def recent_confirmed_walks(self):
        def work(db):
            rows = db.execute("""
                SELECT action FROM actions WHERE run=? AND json_extract(result, '$.状态')='已确认'
                AND json_extract(action, '$.action.name')='move_to'
                AND json_extract(action, '$.action.emergency')=0 ORDER BY id DESC LIMIT 24
            """, (self.run_id,))
            return [json.loads(row["action"]) for row in rows][::-1]
        return await self._run(work)

    async def confirmed_mining_actions(self, passage_summary):
        def work(db):
            rows = db.execute("""
                SELECT action,result FROM actions WHERE run=? AND json_extract(result, '$.状态')='已确认'
                AND (
                    json_extract(action, '$.action.summary')=?
                    OR json_extract(action, '$.action.verify') IN ('mining_passage', 'break_ore')
                    OR json_extract(action, '$.action.summary')='清理误填的已通矿道'
                ) ORDER BY id
            """, (self.run_id, passage_summary))
            records = []
            for row in rows:
                entry = json.loads(row["action"])
                if vein := json.loads(row["result"]).get("矿脉"):
                    entry["vein"] = vein
                records.append(entry)
            return records
        return await self._run(work)

    async def reserve_model(self, slot, expires_at):
        return await self._run(lambda db: db.execute("""
            INSERT INTO model_requests(slot, run, expires_at) VALUES (?, ?, ?)
            ON CONFLICT(slot) DO UPDATE SET run=excluded.run, expires_at=excluded.expires_at
            WHERE model_requests.expires_at <= ?
        """, (slot, self.run_id, expires_at, time.time())).rowcount == 1)

    async def release_model(self, slot, expires_at):
        await self._run(lambda db: db.execute(
            "DELETE FROM model_requests WHERE slot=? AND expires_at=?", (slot, expires_at)))

    async def score(self, rows):
        observed_at = time.time()

        def work(db):
            added = []
            for name, stamp, points in rows:
                recorded = db.execute("INSERT OR IGNORE INTO scores VALUES (?,?,?,?)",
                                      (self.run_id, name, stamp, points))
                if recorded.rowcount:
                    data = {"进度": name, "点数": points}
                    db.execute("INSERT INTO events(run,at,kind,data) VALUES (?,?,?,?)",
                               (self.run_id, observed_at, "成就完成", encode(data)))
                    added.append(data)
            return added

        added = await self._run(work)
        for data in added:
            self.trace("成就完成", **data)
        return added

    async def report(self):
        def work(db):
            run = db.execute("SELECT start,finish FROM runs WHERE name=?", (self.run_id,)).fetchone()
            scores = [dict(row) for row in db.execute(
                "SELECT advancement,at,points FROM scores WHERE run=? ORDER BY at", (self.run_id,))]
            events = dict(db.execute("SELECT kind,COUNT(*) FROM events WHERE run=? GROUP BY kind",
                                     (self.run_id,)))
            elapsed = max(0, min(time.time(), run["finish"]) - run["start"]) if run else 0
            total = sum(score["points"] for score in scores)
            visits = Counter()
            actions = Counter()
            travel = 0.0
            for row in db.execute("""
                SELECT action,result FROM actions WHERE run=? AND json_extract(result, '$.状态')='已确认'
            """, (self.run_id,)):
                entry = json.loads(row["action"])
                action = entry["action"]
                name = action["name"]
                actions[name] += 1
                if name == "move_to":
                    travel += json.loads(row["result"]).get("耗时") or 0
                    origin = entry.get("before", {}).get("pos")
                    if origin and action.get("evidence"):
                        key = tuple(sorted((cell(origin), tuple(action["evidence"]))))
                        visits[key] += 1
            navigation = {"到站次数": actions["move_to"], "移动耗时秒": round(travel, 2),
                          "挖掘次数": actions["dig"], "放置次数": actions["place"],
                          "重复移动段": sum(n - 1 for n in visits.values())}
            return {"场次": self.run_id, "运行秒数": round(elapsed, 1), "草案原始分": total,
                    "每小时原始分": round(total * 3600 / elapsed, 2) if elapsed > 0 else 0,
                    "进度": scores, "事件统计": events, "移动与施工": navigation}
        return await self._run(work)

    async def export(self):
        def work(db):
            rows = []
            for row in db.execute("SELECT at,kind,data FROM events WHERE run=? ORDER BY id", (self.run_id,)):
                rows.append({"时间": row["at"], "类型": row["kind"], "数据": json.loads(row["data"])})
            for row in db.execute("SELECT at,action,result FROM actions WHERE run=? ORDER BY id", (self.run_id,)):
                rows.append({"时间": row["at"], "类型": "动作", "意图": json.loads(row["action"]),
                             "结果": json.loads(row["result"]) if row["result"] else None})
            return sorted(rows, key=lambda row: row["时间"])
        return await self._run(work)
