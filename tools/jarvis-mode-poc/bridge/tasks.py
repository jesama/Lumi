"""Queue between the voice front desk and Lumi: requests go out, spoken results come back."""
from __future__ import annotations

import asyncio
import time
from dataclasses import asdict, dataclass
from typing import Callable

ACTIVE = ("queued", "sent", "running")
FINISHED = ("done", "failed")


@dataclass
class Task:
    id: int
    request: str
    topic: str
    created: float
    status: str = "queued"  # queued -> sent -> running -> done | failed, or cancelled
    context: str = ""       # last exchanges of the call, so Lumi gets what the voice heard
    note: str | None = None
    eta_s: int | None = None
    speech: str | None = None   # read word for word to the driver
    details: str | None = None  # markdown, for follow-up questions and later review
    finished: float | None = None
    delivered: bool = False

    def public(self) -> dict:
        d = asdict(self)
        d.pop("context")
        return d


class TaskStore:
    """In memory on purpose: this is a sketch of the flow, not of the storage."""

    def __init__(self) -> None:
        self.tasks: dict[int, Task] = {}
        self.next_id = 1
        self.waiters = 0
        self.last_handout = 0.0
        self.listeners: set[Callable[[Task], None]] = set()
        self._new = asyncio.Event()

    def _changed(self, task: Task) -> None:
        for callback in list(self.listeners):
            callback(task)

    # ---------- voice side ----------
    def create(self, request: str, topic: str, context: str = "") -> Task:
        task = Task(id=self.next_id, request=request.strip(), topic=topic, created=time.time(), context=context)
        self.next_id += 1
        self.tasks[task.id] = task
        self._changed(task)
        self._new.set()
        return task

    def cancel(self, task_id: int) -> Task | None:
        task = self.tasks.get(task_id)
        if task and task.status in ACTIVE:
            task.status = "cancelled"
            self._changed(task)
        return task

    def active(self) -> list[Task]:
        return [t for t in self.tasks.values() if t.status in ACTIVE]

    def undelivered(self) -> list[Task]:
        done = (t for t in self.tasks.values() if t.status in FINISHED and not t.delivered)
        return sorted(done, key=lambda t: t.finished or 0)

    def mark_delivered(self, task: Task) -> None:
        task.delivered = True
        self._changed(task)

    def listener_state(self) -> str:
        """listening = a Lumi wait script is connected; busy = Lumi took requests recently; off = nobody."""
        if self.waiters:
            return "listening"
        return "busy" if time.time() - self.last_handout < 600 else "off"

    # ---------- Lumi side ----------
    async def wait_for_requests(self, timeout: float) -> list[Task]:
        """Long-poll: returns as soon as something is queued, or [] after timeout seconds."""
        self.waiters += 1
        try:
            deadline = time.monotonic() + timeout
            while True:
                queued = [t for t in self.tasks.values() if t.status == "queued"]
                if queued:
                    for task in queued:
                        task.status = "sent"
                        self._changed(task)
                    self.last_handout = time.time()
                    return queued
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return []
                self._new.clear()
                try:
                    await asyncio.wait_for(self._new.wait(), remaining)
                except asyncio.TimeoutError:
                    return []
        finally:
            self.waiters -= 1

    def progress(self, task_id: int, note: str | None, eta_s: int | None) -> Task:
        task = self.tasks[task_id]
        if task.status in ACTIVE:
            task.status = "running"
        task.note = note or task.note
        task.eta_s = eta_s if eta_s is not None else task.eta_s
        self._changed(task)
        return task

    def result(self, task_id: int, speech: str, details: str | None, failed: bool = False) -> Task:
        task = self.tasks[task_id]
        task.speech = speech.strip()
        task.details = (details or "").strip() or None
        task.finished = time.time()
        if task.status == "cancelled":
            task.delivered = True  # keep it for review, but don't announce a cancelled request
        else:
            task.status = "failed" if failed else "done"
            task.delivered = False
        self._changed(task)
        return task
