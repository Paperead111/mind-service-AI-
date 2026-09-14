"""后台心跳调度：asyncio 循环（无需外部依赖；可替换为 APScheduler）。

- 启动后延迟 first_delay 秒跑第一次（休眠唤醒/崩溃重启后追平）
- 每 interval 秒一次；带互斥锁（防并发）
"""
import asyncio

from app.logging_setup import get_logger
from app.proactive.engine import HeartbeatEngine
from app.proactive.settings import get_int

log = get_logger("proactive.scheduler")


class HeartbeatScheduler:
    def __init__(self, engine: HeartbeatEngine,
                 interval_seconds: int | None = None, first_delay: float = 5.0):
        self.engine = engine
        self.interval = interval_seconds or get_int("heartbeat_interval_seconds", 1800)
        self.first_delay = first_delay
        self._task: asyncio.Task | None = None
        self._lock = asyncio.Lock()

    async def run_once(self) -> dict:
        """手动触发（互斥，与定时循环共用一把锁）。"""
        async with self._lock:
            return await self.engine.run()

    async def _loop(self) -> None:
        await asyncio.sleep(self.first_delay)
        log.info("心跳调度启动：每 %d 秒一次", self.interval)
        while True:
            try:
                async with self._lock:
                    result = await self.engine.run()
                from app.db import db
                from app.logging_setup import log_event
                from app.degradation.engine import DegradationEngine
                budget = db.conn().execute(
                    "SELECT budget FROM homeostatic_state WHERE id=1").fetchone()
                log_event("heartbeat", **result,
                          level=DegradationEngine(db).get_level(),
                          budget=round(float(budget["budget"]), 4) if budget else None,
                          msg=f"心跳完成：{result}")
            except Exception as exc:
                log.exception("心跳异常：%s", exc)
            await asyncio.sleep(self.interval)

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.get_running_loop().create_task(self._loop())

    def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            self._task = None
