"""Persist verified skill variants. The planner binds targets from fresh observations."""
import sqlite3
from contextlib import closing
from pathlib import Path


class SkillMemory:
    def __init__(self, path=None):
        self.path = Path(path) if path is not None else None
        self.verified = {}
        if self.path is not None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(self.path)) as db, db:
                db.execute("""
                    CREATE TABLE IF NOT EXISTS verified_skills (
                        skill TEXT NOT NULL, target TEXT NOT NULL, action TEXT NOT NULL,
                        successes INTEGER NOT NULL, PRIMARY KEY (skill, target, action)
                    )
                """)
                self.verified.update({(skill, target, action): count for skill, target, action, count in
                                      db.execute("SELECT skill, target, action, successes FROM verified_skills")})

    def count(self, skill, target, action):
        return self.verified.get((skill, target, action), 0)

    def add(self, skill, target, action):
        key = (skill, target, action)
        if self.path is not None:
            with closing(sqlite3.connect(self.path, timeout=0.25)) as db, db:
                db.execute("""
                    INSERT INTO verified_skills (skill, target, action, successes) VALUES (?, ?, ?, 1)
                    ON CONFLICT (skill, target, action) DO UPDATE SET successes = successes + 1
                """, key)
        self.verified[key] = self.verified.get(key, 0) + 1
