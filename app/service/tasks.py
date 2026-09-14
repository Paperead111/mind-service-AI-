"""异步任务队列：/v1/chat/async 的支撑。

- 幂等去重：同会话同消息在 pending/running 期间重复提交 → 返回原 task_id
- 失败记录：任务异常 → status=failed + error + 审计
- 有界队列：满了返回 503，不丢不溢出
"""
import asyncio
import hashlib
import json
from datetime import datetime, timezone

from app.cognition.audit import audit
from app.db import Database, db
from app.logging_setup import get_logger

log = get_logger("service.tasks")

SUSPENDED_TTL_HOURS = 24  # 盲区四：suspended 超 24h 淘汰


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


class TaskService:
    def __init__(self, process=None, database: Database | None = None,
                 workers: int = 2, max_queue: int = 100):
        self.db = database or db
        self._process = process
        self.queue: asyncio.Queue = asyncio.Queue(maxsize=max_queue)
        self.workers = workers
        self._worker_tasks: list[asyncio.Task] = []

    async def start(self) -> None:
        self._worker_tasks = [
            asyncio.get_running_loop().create_task(self._worker())
            for _ in range(self.workers)
        ]
        log.info("任务队列启动：%d 个 worker，队列上限 %d", self.workers,
                 self.queue.maxsize)

    async def stop(self) -> None:
        for t in self._worker_tasks:
            t.cancel()
        for t in self._worker_tasks:
            try:
                await t
            except asyncio.CancelledError:
                pass
        self._worker_tasks = []

    def submit(self, session_id: str, message: str, history: list | None = None) -> str:
        dedupe = hashlib.sha256(f"{session_id}|{message}".encode()).hexdigest()[:16]
        conn = self.db.conn()
        existing = conn.execute(
            "SELECT id FROM tasks WHERE dedupe_key=? AND status IN ('pending','running')",
            (dedupe,)).fetchone()
        if existing:
            return existing["id"]  # 去重
        task_id = hashlib.sha256(f"{dedupe}|{_now()}".encode()).hexdigest()[:12]
        conn.execute(
            "INSERT INTO tasks (id, dedupe_key, session_id, status, input, created_at)"
            " VALUES (?,?,?,?,?,?)",
            (task_id, dedupe, session_id, "pending",
             json.dumps({"message": message, "history": history or []},
                        ensure_ascii=False), _now()))
        conn.commit()
        self.queue.put_nowait(task_id)  # 满 → QueueFull 由路由转 503
        return task_id

    async def _worker(self) -> None:
        while True:
            task_id = await self.queue.get()
            try:
                await self._run_one(task_id)
            finally:
                self.queue.task_done()

    async def _run_one(self, task_id: str) -> None:
        conn = self.db.conn()
        row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        if row is None:
            return
        conn.execute("UPDATE tasks SET status='running' WHERE id=?", (task_id,))
        conn.commit()
        payload = json.loads(row["input"])
        try:
            if self._process is None:
                raise RuntimeError("未配置任务处理器")
            output = await self._process(
                payload.get("session_id") or "local",
                payload.get("message", ""), payload.get("history") or [])
            conn.execute(
                "UPDATE tasks SET status='done', output=?, finished_at=? WHERE id=?",
                (output, _now(), task_id))
        except Exception as exc:
            # 盲区四：LLM 失败且降级 ≥L1b → suspended（保存 partial_context），
            # 回主路径后自动续传；超 24h 转 failed + 审计。
            from app.degradation.engine import degradation
            if degradation.is_degraded():
                conn.execute(
                    "UPDATE tasks SET status='suspended', partial_context=?, error=?"
                    " WHERE id=?",
                    (row["input"], str(exc)[:300], task_id))
                audit("task_suspended", task_id, str(exc)[:200], database=self.db)
            else:
                conn.execute(
                    "UPDATE tasks SET status='failed', error=?, finished_at=? WHERE id=?",
                    (str(exc)[:500], _now(), task_id))
                audit("task_failed", task_id, str(exc)[:200], database=self.db)
        conn.commit()

    def resume_suspended(self) -> int:
        """恢复续传（盲区四）：suspended → pending 重入队；>24h → failed + 审计。"""
        from datetime import datetime, timezone as _tz
        conn = self.db.conn()
        rows = conn.execute("SELECT * FROM tasks WHERE status='suspended'").fetchall()
        resumed = 0
        for r in rows:
            try:
                created = datetime.fromisoformat(r["created_at"])
            except ValueError:
                created = None
            expired = (created is not None
                       and (datetime.now(_tz.utc).astimezone() - created).total_seconds()
                       > SUSPENDED_TTL_HOURS * 3600)
            if expired:
                conn.execute(
                    "UPDATE tasks SET status='failed',"
                    " error='suspended 超 24h 淘汰', finished_at=? WHERE id=?",
                    (_now(), r["id"]))
                audit("task_expired_suspended", r["id"], "", database=self.db)
                continue
            conn.execute("UPDATE tasks SET status='pending' WHERE id=?", (r["id"],))
            try:
                self.queue.put_nowait(r["id"])
                resumed += 1
            except asyncio.QueueFull:
                conn.execute("UPDATE tasks SET status='suspended' WHERE id=?", (r["id"],))
        conn.commit()
        if resumed:
            log.info("恢复续传：%d 个 suspended 任务重回队列", resumed)
        return resumed

    def get(self, task_id: str) -> dict | None:
        row = self.db.conn().execute(
            "SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        return dict(row) if row else None
