"""每个买家和购物会话只保留最新清单。报价由读取端重新计算。"""
import sqlite3
from contextlib import closing
from pathlib import Path


class BundleStore:
    def __init__(self, path: Path):
        self.path = path

    def _connect(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.path)
        db.execute("""
            CREATE TABLE IF NOT EXISTS bundle_plans (
                buyer_id TEXT NOT NULL, task_id TEXT NOT NULL,
                revision INTEGER NOT NULL, plan TEXT NOT NULL,
                PRIMARY KEY (buyer_id, task_id)
            )
        """)
        return db

    def load(self, buyer: str, task: str) -> tuple[int, str | None]:
        with closing(self._connect()) as db:
            return db.execute(
                "SELECT revision, plan FROM bundle_plans WHERE buyer_id=? AND task_id=?",
                (buyer, task),
            ).fetchone() or (0, None)

    def save(self, buyer: str, task: str, revision: int, plan: str) -> bool:
        # 初次写入及更新都在单条语句内完成版本检查，跨进程也只有一个写入者成功。
        with closing(self._connect()) as db, db:
            if revision == 0:
                cursor = db.execute(
                    "INSERT INTO bundle_plans VALUES (?,?,1,?) ON CONFLICT DO NOTHING",
                    (buyer, task, plan),
                )
            else:
                cursor = db.execute(
                    "UPDATE bundle_plans SET revision=revision+1, plan=? "
                    "WHERE buyer_id=? AND task_id=? AND revision=?",
                    (plan, buyer, task, revision),
                )
            return cursor.rowcount == 1

