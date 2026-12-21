"""Thread-safe background job runner with live progress reporting and cancellation."""

from __future__ import annotations

import inspect
import threading
import time
import uuid
from typing import Any, Callable


class JobCancelledError(Exception):
    """Raised cooperatively when a running background job is cancelled."""


class JobManager:
    """Runs one active Vault-writing background task at a time and tracks progress."""

    def __init__(self, max_recent: int = 10) -> None:
        self._lock = threading.Lock()
        self._active: dict[str, Any] | None = None
        self._cancel_event: threading.Event | None = None
        self._recent: list[dict[str, Any]] = []
        self._max_recent = max_recent

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "active": dict(self._active) if self._active else None,
                "recent": [dict(j) for j in self._recent],
            }

    def cancel(self, job_id: str | None = None) -> dict[str, Any] | None:
        """Signal cooperative cancellation for the active job (matching ``job_id`` if given)."""
        with self._lock:
            if self._active is None or self._active["status"] != "running":
                return None
            if job_id is not None and self._active["id"] != job_id:
                return None
            if self._cancel_event is not None:
                self._cancel_event.set()
            self._active["stage"] = "正在取消…"
            return dict(self._active)

    def start(
        self,
        *,
        kind: str,
        title: str,
        runner: Callable[..., Any],
    ) -> dict[str, Any]:
        cancel_event = threading.Event()
        with self._lock:
            if self._active is not None and self._active["status"] == "running":
                raise RuntimeError(
                    f"当前正在执行「{self._active['title']}」，请等待完成后再开始新任务。"
                )
            job: dict[str, Any] = {
                "id": uuid.uuid4().hex[:12],
                "kind": kind,
                "title": title,
                "status": "running",
                "stage": "准备中…",
                "current": 0,
                "total": 0,
                "percent": 0,
                "detail": "",
                "result": None,
                "error": None,
                "started_at": int(time.time()),
                "finished_at": None,
            }
            self._active = job
            self._cancel_event = cancel_event
            initial_copy = dict(job)

        def update_progress(
            *,
            stage: str | None = None,
            current: int | None = None,
            total: int | None = None,
            detail: str | None = None,
        ) -> None:
            with self._lock:
                if self._active is None or self._active["id"] != job["id"]:
                    return
                if stage is not None and not cancel_event.is_set():
                    self._active["stage"] = stage
                if current is not None:
                    self._active["current"] = int(current)
                if total is not None:
                    self._active["total"] = int(total)
                if detail is not None:
                    self._active["detail"] = detail
                cur = self._active["current"]
                tot = self._active["total"]
                self._active["percent"] = int(min(100, round(cur * 100 / tot))) if tot > 0 else 0

        def _invoke_runner() -> Any:
            params = inspect.signature(runner).parameters
            if len(params) >= 2:
                return runner(update_progress, cancel_event)
            return runner(update_progress)

        def _finalize(status: str, stage: str, result: Any = None, error: str | None = None) -> None:
            with self._lock:
                if self._active is not None and self._active["id"] == job["id"]:
                    self._active["status"] = status
                    self._active["stage"] = stage
                    if status == "ok":
                        self._active["percent"] = 100
                    self._active["result"] = result
                    self._active["error"] = error
                    self._active["finished_at"] = int(time.time())
                    finished = dict(self._active)
                    self._recent.insert(0, finished)
                    self._recent = self._recent[: self._max_recent]
                    self._active = None
                    self._cancel_event = None

        def _worker() -> None:
            try:
                res = _invoke_runner()
                if isinstance(res, dict) and res.get("cancelled"):
                    _finalize("cancelled", "已取消", result=res, error=None)
                else:
                    _finalize("ok", "已完成", result=res, error=None)
            except JobCancelledError:
                _finalize("cancelled", "已取消", result=None, error=None)
            except Exception as exc:
                _finalize("error", "失败", result=None, error=str(exc))

        t = threading.Thread(target=_worker, name=f"liwechat-job-{kind}", daemon=True)
        t.start()
        return initial_copy
