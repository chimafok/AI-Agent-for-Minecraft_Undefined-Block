import asyncio
import json
import os
import sqlite3
import time
from collections import Counter
from contextlib import contextmanager
from pathlib import Path

from .console import print_live_event
from .mine_exit import MINE_FLOOR_REPLACEMENT
from .world import recorded_stand


VEIN_ABANDONED = "矿脉放弃"


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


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
        finish = float("inf") if duration == 0 else start + duration

        def work(db):
            data = encode(profile)
            db.execute("INSERT OR IGNORE INTO runs VALUES (?,?,?,?)",
                       (self.run_id, start, finish, data))
            row = db.execute("SELECT * FROM runs WHERE name=?", (self.run_id,)).fetchone()
            if row["profile"] != data:
                raise ValueError("场次设置与检查点不一致，请使用原设置或新场次编号")
            if duration == 0:
                db.execute("UPDATE runs SET finish=? WHERE name=? AND finish<>?", (finish, self.run_id, finish))
                return row["start"], finish
            return row["start"], row["finish"]
        return await self._run(work)

    async def run_configuration(self):
        def work(db):
            row = db.execute(
                "SELECT start,finish,profile FROM runs WHERE name=?", (self.run_id,)).fetchone()
            if row is None:
                return None
            activity = db.execute("""
                SELECT MAX(at) FROM (
                    SELECT MAX(at) AS at FROM events WHERE run=?
                    UNION ALL SELECT MAX(at) FROM actions WHERE run=?
                )
            """, (self.run_id, self.run_id)).fetchone()[0]
            return row["start"], row["finish"], json.loads(row["profile"]), activity or row["start"]
        return await self._run(work)

    async def empty_start_verified(self):
        return await self._run(lambda db: db.execute(
            "SELECT 1 FROM events WHERE run=? AND kind='空背包开局' LIMIT 1", (self.run_id,),
        ).fetchone() is not None)

    async def achievement_checkpoint(self):
        def work(db):
            row = db.execute(
                "SELECT data FROM events WHERE run=? AND kind=? ORDER BY id DESC LIMIT 1",
                (self.run_id, "成就路线检查点"),
            ).fetchone()
            return json.loads(row["data"])["state"] if row else None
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

    async def latest_mining_supply(self):
        def work(db):
            row = db.execute("SELECT action FROM actions WHERE run=? ORDER BY id DESC LIMIT 1",
                             (self.run_id,)).fetchone()
            entry = json.loads(row["action"]) if row else {}
            return entry if entry.get("mining_supply") else None
        return await self._run(work)

    async def confirmed_station_actions(self, names):
        station_names = json.dumps(sorted(names))

        def work(db):
            rows = db.execute("""
                SELECT action FROM actions WHERE run=? AND json_extract(result, '$.状态')='已确认'
                AND (
                    json_extract(action, '$.action.name') IN ('craft', 'window/act')
                    OR (json_extract(action, '$.action.name')='place'
                        AND json_extract(action, '$.action.item') IN (SELECT value FROM json_each(?)))
                    OR (json_extract(action, '$.action.name')='dig'
                        AND json_extract(action, '$.action.block') IN (SELECT value FROM json_each(?)))
                ) ORDER BY id
            """, (self.run_id, station_names, station_names))
            return [json.loads(row['action']) for row in rows]
        return await self._run(work)

    async def recent_confirmed_walks(self):
        def work(db):
            rows = db.execute("""
                WITH latest_stops AS (
                    SELECT id, action, row_number() OVER (
                        PARTITION BY json_extract(action, '$.before.server'),
                                     json_extract(action, '$.before.dimension'),
                                     json_extract(action, '$.before.death'),
                                     json_extract(action, '$.action.evidence')
                        ORDER BY id DESC
                    ) AS occurrence
                    FROM actions WHERE run=? AND json_extract(result, '$.状态')='已确认'
                    AND json_extract(action, '$.action.name')='move_to'
                    AND json_extract(action, '$.action.emergency')=0
                )
                SELECT action FROM latest_stops WHERE occurrence=1 ORDER BY id DESC LIMIT 24
            """, (self.run_id,))
            return [json.loads(row["action"]) for row in rows][::-1]
        return await self._run(work)

    async def abandon_vein(self, scope, item, points, pending):
        data = {
            "world": scope[1:], "item": item, "points": sorted(points),
            "state": {"item": None, "points": [], "pending": {name: sorted(cells) for name, cells in pending.items()}},
        }
        await self._run(lambda db: db.execute("""
            INSERT INTO events(run,at,kind,data)
            VALUES (?, ?, ?, json_set(?, '$.after_action',
                (SELECT COALESCE(MAX(id), 0) FROM actions WHERE run=?)))
            """, (self.run_id, time.time(), VEIN_ABANDONED, encode(data), self.run_id)))
        self.trace(VEIN_ABANDONED, 矿物=item, 点位数=len(points))

    async def abandoned_veins(self, scope):
        def work(db):
            rows = db.execute("""
                SELECT data FROM events WHERE run=? AND kind=? AND json_extract(data, '$.world')=? ORDER BY id
                """, (self.run_id, VEIN_ABANDONED, encode(scope[1:])))
            return [json.loads(row["data"]) for row in rows]
        return await self._run(work)

    async def confirmed_mining_actions(self, legacy_passage_summary):
        def work(db):
            rows = db.execute("""
                SELECT id,action,result FROM actions WHERE run=? AND json_extract(result, '$.状态')='已确认'
                AND (
                    json_extract(action, '$.action.purpose')='passage_entry'
                    OR (json_extract(action, '$.action.name')='move_to'
                        AND COALESCE(json_extract(action, '$.action.purpose'), '')=''
                        AND json_extract(action, '$.action.summary')=?)
                    OR json_extract(action, '$.action.name')='dig'
                    OR (json_extract(action, '$.action.name')='place'
                        AND (json_extract(action, '$.action.purpose')=?
                            OR json_extract(action, '$.action.verify') IN ('mining_passage', 'mining_seal')))
                    OR (json_extract(action, '$.action.name') IN ('move_to', 'control')
                        AND json_extract(action, '$.action.verify')='move')
                    OR (json_extract(action, '$.action.name')='move_to'
                        AND json_extract(action, '$.action.verify')='gain'
                        AND json_type(action, '$.action.route')='object')
                ) ORDER BY id
            """, (self.run_id, legacy_passage_summary, MINE_FLOOR_REPLACEMENT))
            records = []
            for row in rows:
                entry = json.loads(row["action"])
                outcome = json.loads(row["result"])
                entry["id"] = row["id"]
                if vein := outcome.get("矿脉"):
                    entry["vein"] = vein
                if outcome.get("mine_walk"):
                    entry["mine_walk"] = True
                records.append(entry)
            return records
        return await self._run(work)

    async def pending_mine_return(self):
        def work(db):
            row = db.execute("""
                SELECT kind, data FROM events WHERE run=? AND kind IN ('矿洞返程开始', '返回矿洞入口')
                ORDER BY id DESC LIMIT 1
            """, (self.run_id,)).fetchone()
            return json.loads(row["data"]) if row and row["kind"] == "矿洞返程开始" else None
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
                    origin = recorded_stand(entry.get("before", {}))
                    if origin and action.get("evidence"):
                        key = tuple(sorted((origin, tuple(action["evidence"]))))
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
