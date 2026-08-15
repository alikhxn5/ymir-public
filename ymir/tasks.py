"""Concurrent, cancellable task manager.

Jarvis's single loop meant one hung ffmpeg wedged everything. In Ymir every
handler invocation runs as its own asyncio task with a timeout; the poll
loop never blocks, tasks are inspectable and cancellable from the web UI.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import time
import uuid
from dataclasses import dataclass, field

from . import log

_log = log.get("tasks")


@dataclass
class TaskRecord:
    id: str
    name: str
    chat_id: str
    state: str = "running"  # running | done | failed | timeout | cancelled
    detail: str = ""
    started: float = field(default_factory=time.time)
    finished: float | None = None

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "name": self.name,
            "chat_id": self.chat_id,
            "state": self.state,
            "detail": self.detail,
            "started": self.started,
            "finished": self.finished,
            "elapsed": round((self.finished or time.time()) - self.started, 1),
        }


class TaskManager:
    def __init__(self, default_timeout: float = 300.0, max_history: int = 100):
        self.default_timeout = default_timeout
        self._records: dict[str, TaskRecord] = {}
        self._tasks: dict[str, asyncio.Task] = {}
        self._max_history = max_history
        self._pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=6, thread_name_prefix="ymir-sync"
        )

    def spawn(self, name: str, chat_id: str, coro, timeout: float | None = None) -> str:
        """Run coro as a supervised task; returns task id immediately."""
        tid = uuid.uuid4().hex[:8]
        rec = TaskRecord(id=tid, name=name, chat_id=chat_id)
        self._records[tid] = rec
        self._tasks[tid] = asyncio.get_running_loop().create_task(
            self._run(rec, coro, timeout or self.default_timeout)
        )
        self._trim()
        return tid

    async def _run(self, rec: TaskRecord, coro, timeout: float):
        try:
            await asyncio.wait_for(coro, timeout=timeout)
            rec.state = "done"
        except asyncio.TimeoutError:
            rec.state = "timeout"
            rec.detail = f"exceeded {timeout:.0f}s"
            _log.warning("task timeout %s", log.kv(id=rec.id, name=rec.name))
        except asyncio.CancelledError:
            rec.state = "cancelled"
        except Exception as e:  # noqa: BLE001 — supervisor boundary
            rec.state = "failed"
            rec.detail = f"{type(e).__name__}: {e}"
            _log.exception("task failed %s", log.kv(id=rec.id, name=rec.name))
        finally:
            rec.finished = time.time()
            self._tasks.pop(rec.id, None)

    async def run_sync(self, fn, *args, **kwargs):
        """Run blocking (legacy Jarvis) code off the loop."""
        loop = asyncio.get_running_loop()
        if kwargs:
            import functools

            fn = functools.partial(fn, **kwargs)
        return await loop.run_in_executor(self._pool, fn, *args)

    def cancel(self, task_id: str) -> bool:
        t = self._tasks.get(task_id)
        if t and not t.done():
            t.cancel()
            return True
        return False

    def list(self, limit: int = 30) -> list[dict]:
        recs = sorted(self._records.values(), key=lambda r: r.started, reverse=True)
        return [r.as_dict() for r in recs[:limit]]

    def running(self) -> int:
        return sum(1 for r in self._records.values() if r.state == "running")

    def _trim(self):
        done = [r for r in self._records.values() if r.state != "running"]
        excess = len(done) - self._max_history
        if excess > 0:
            for r in sorted(done, key=lambda r: r.started)[:excess]:
                self._records.pop(r.id, None)

    async def shutdown(self):
        for t in list(self._tasks.values()):
            t.cancel()
        self._pool.shutdown(wait=False, cancel_futures=True)
