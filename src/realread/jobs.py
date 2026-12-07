"""Background fetch jobs for the MCP server. Agents working in parallel share one queue: each gets
its own job and sees its own papers, while one batch reads them all under the publishers' limits."""

from __future__ import annotations

import asyncio
import time
import urllib.parse
import uuid
from dataclasses import dataclass, field
from datetime import datetime

from . import library
from .browser import close_if_done, lazy_context, started_by_realread
from .config import Config
from .fetcher import Control, run_batch
from .library import Meta, normalize_id
from .policy import host_key

RUNNING = "running"
# After the queue empties, the dedicated Chrome RealRead started stays this long for more papers, then closes.
IDLE_CLOSE_S = 120.0
NOT_REACHED = "Not fetched: the queue ended before this paper was reached. Retry later."


@dataclass
class Job:
    id: str
    ids: list[str]  # normalized, without repeats
    refresh: bool = False
    # running | finished | stopped | cancelled | error (JobManager.state adds waiting_for_user)
    state: str = RUNNING
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    results: list[Meta] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    changed: asyncio.Event = field(default_factory=asyncio.Event)

    def outstanding(self) -> list[str]:
        done = {m.id for m in self.results}
        return [i for i in self.ids if i not in done]


class JobManager:
    def __init__(self) -> None:
        self.jobs: dict[str, Job] = {}
        self.last: Job | None = None
        self.control = Control(open_ended=True)
        self.blocked: dict[str, dict] = {}  # by host: what waits for the user
        self.worker: asyncio.Task | None = None
        self.arrived = asyncio.Event()  # new papers for the queue; wakes a worker idling before it closes Chrome

    def running(self) -> list[Job]:
        return [j for j in self.jobs.values() if j.state == RUNNING]

    def start(self, cfg: Config, ids: list[str], refresh: bool = False) -> Job:
        wanted = list(dict.fromkeys(normalize_id(x) for x in ids if x.strip()))
        under_way = {i for j in self.running() for i in j.outstanding()}
        job = Job(id=uuid.uuid4().hex[:8], ids=wanted, refresh=refresh)
        self.jobs[job.id] = job
        self.last = job
        fresh = []
        for item_id in wanted:
            stored = None if refresh else library.load_meta(cfg, item_id)
            if stored and stored.status == "ok":
                job.results.append(stored)
            elif item_id not in under_way:
                fresh.append(item_id)
        self.control.dropped.difference_update(wanted)
        if fresh:
            self.control.incoming.append((fresh, refresh))
            self.arrived.set()
            if self.worker is None or self.worker.done():
                self.worker = asyncio.create_task(self._work(cfg))
        self._end_if_done(job)
        return job

    async def _work(self, cfg: Config) -> None:
        """Read until the queue is empty, then close the Chrome RealRead started once no papers came for a while.

        No await between the last check of the queue and the end, so nothing added is missed.
        """
        try:
            while True:
                self.arrived.clear()
                while self.control.incoming:
                    async with lazy_context(cfg) as ctx:
                        await run_batch(cfg, ctx, [], emit=self.on_event, control=self.control)
                    # What a batch learned about publishers (down, renewed) does not outlive it.
                    self.control = Control(open_ended=True, incoming=self.control.incoming,
                                           dropped=self.control.dropped)
                if not cfg.close_browser_when_done or not await asyncio.to_thread(started_by_realread, cfg):
                    break
                try:
                    await asyncio.wait_for(self.arrived.wait(), IDLE_CLOSE_S)
                    continue
                except TimeoutError:
                    pass
                if not self.control.incoming:
                    await close_if_done(cfg)
                if not self.control.incoming:
                    break
        except Exception as e:
            self.control = Control(open_ended=True)
            self.blocked.clear()
            for job in self.running():
                job.state = "error"
                job.notes.append(f"{type(e).__name__}: {e}")
                job.finished_at = time.time()
                job.changed.set()
            return
        for job in self.running():  # should not happen; a job must not wait for ever if it does
            for item_id in job.outstanding():
                job.results.append(Meta(id=item_id, status="deferred", message=NOT_REACHED))
            self._end_if_done(job)

    def on_event(self, event: str, **data) -> None:
        if event == "result":
            meta = data["meta"]
            self.blocked = {h: b for h, b in self.blocked.items() if b["item"] != meta.id}
            for job in self.running():
                if meta.id in job.outstanding():
                    job.results.append(meta)
                    self._end_if_done(job)
        elif event == "blocked":
            self.blocked[data["host"]] = {
                "kind": data["kind"], "host": data["host"], "url": data["url"], "since": time.time(),
                "item": data["item"], "keys": {host_key(data["host"]), self.control.where.get(data["item"])},
            }
        elif event == "still_blocked":
            if b := self.blocked.get(data["host"]):
                b.update(url=data["url"], title=data["title"])
        elif event == "unblocked":
            self.blocked.pop(data["host"], None)
        elif note := _note(event, data):
            # A note about one publisher goes to the jobs with papers there (or wanting the paper open now);
            # one about all publishers goes to every job.
            key = host_key(data["host"]) if data.get("host") else None
            for job in self.running():
                if key is None or key in self._publishers(job) or self.control.reading in job.outstanding():
                    job.notes.append(note)
        for job in self.running():
            job.changed.set()

    def _end_if_done(self, job: Job) -> None:
        if job.state != RUNNING or job.outstanding():
            return
        unanswered = [m for m in job.results if m.status in ("needs_user", "needs_login")
                      or "not completed in time" in m.message]
        if unanswered:
            job.notes.append("stopped: a bot check or sign-in was not completed in time")
        job.state = "stopped" if unanswered else "finished"
        job.finished_at = time.time()
        job.changed.set()

    def cancel(self, job: Job) -> None:
        """End this job. Its papers stop unless another job wants them; an open one stops within a short grace."""
        if job.state != RUNNING:
            return
        job.state = "cancelled"
        job.finished_at = time.time()
        job.changed.set()
        wanted = {i for j in self.running() for i in j.outstanding()}
        self.control.dropped.update(i for i in job.outstanding() if i not in wanted)

    def get(self, job_id: str | None) -> Job | None:
        return self.jobs.get(job_id) if job_id else self.last

    def _publishers(self, job: Job) -> set[str]:
        where = self.control.where
        return {where[i] for i in job.outstanding() if i in where}

    def _blocked_for(self, job: Job) -> list[dict]:
        outstanding, publishers = set(job.outstanding()), self._publishers(job)
        return [b for b in self.blocked.values() if b["item"] in outstanding or b["keys"] & publishers]

    def state(self, job: Job) -> str:
        if job.state == RUNNING and self._blocked_for(job):
            return "waiting_for_user"
        return job.state

    async def wait(self, job: Job, seconds: float) -> None:
        """Return when the job ends, starts or stops waiting for the user, or `seconds` pass."""
        end = time.monotonic() + seconds
        initial = self.state(job)
        while self.state(job) == initial and job.state == RUNNING and (left := end - time.monotonic()) > 0:
            job.changed.clear()
            try:
                await asyncio.wait_for(job.changed.wait(), timeout=left)
            except TimeoutError:
                break

    def summary(self, job: Job, max_results: int = 50) -> dict:
        counts: dict[str, int] = {}
        for m in job.results:
            counts[m.status] = counts.get(m.status, 0) + 1
        out = {
            "job_id": job.id,
            "state": self.state(job),
            "progress": f"{len(job.results)}/{len(job.ids)}",
            "counts": counts,
            "notes": job.notes[-5:],
            "results": [{"id": m.id, "status": m.status, "title": m.title, "chars": m.chars, "message": m.message}
                        for m in job.results[-max_results:]],
        }
        if job.state != RUNNING:
            return out
        queued = job.outstanding()
        out["queued"] = {"count": len(queued), "next": queued[:20], "publishers": self._publisher_counts(queued)}
        if others := len(self.running()) - 1:
            out["shared_with_jobs"] = others
        now = time.time()
        plans = [self.control.plans[k] for k in self._publishers(job) if k in self.control.plans]
        if not self._blocked_for(job) and plans:
            ready_at, reason = min(plans)
            out["next_request_in_s"] = max(0, int(ready_at - now))
            out["waiting_reason"] = reason or self._in_line(job)
        if blocked := self._blocked_for(job):
            out["action_required"] = _action_required(blocked)
        return out

    def _in_line(self, job: Job) -> str:
        reading = self.control.reading
        return IN_LINE if reading and reading not in job.outstanding() else ""

    def _publisher_counts(self, ids: list[str]) -> dict[str, dict]:
        counts: dict[str, dict] = {}
        for item_id in ids:
            key = self.control.where.get(item_id)
            if key:
                entry = counts.setdefault(key, {"papers": 0})
                entry["papers"] += 1
                if plan := self.control.plans.get(key):
                    entry["opens_next_in_s"] = max(0, int(plan[0] - time.time()))
                    reading = self.control.reading
                    if why := plan[1] or (IN_LINE if reading and reading not in ids else ""):
                        entry["why"] = why
        return counts


IN_LINE = "in_line: its publisher's spacing allows it, but RealRead reads one paper at a time and another is open"


def _note(event: str, data: dict) -> str:
    if event == "quota":
        return f"daily limit reached for {data['scope']}"
    if event == "cooldown":
        until = datetime.fromtimestamp(data["until"]).strftime("%Y-%m-%d %H:%M")
        return f"{data['host']} is cooling down until {until}; its items were deferred"
    if event == "auto_sign_in_skipped":
        when = datetime.fromtimestamp(data["resets_at"]).strftime("%H:%M")
        return (f"{data['host']}: an automatic re-sign-in was tried too recently (next one after {when}); "
                "the user is asked if the page requires sign-in, otherwise the article is deferred")
    if event == "auto_sign_in_done":
        return f"{data['host']}: automatic re-sign-in {'succeeded' if data['ok'] else 'needs the user'}"
    if event == "proxy_skipped":
        return f"{data['host']}: the library proxy is not set up for it; opened directly"
    return ""


def _action_required(blocked: list[dict]) -> str:
    shown = []
    for b in blocked:
        what = "a bot check (not a sign-in)" if b["kind"] == "bot" else "a sign-in page"
        at = urllib.parse.urlparse(b["url"]).hostname or b["host"]
        state = f"{int(time.time() - b['since'])} s ago"
        if b.get("title"):
            state += f", tab now titled {b['title'][:80]!r}"
        shown.append(f"{b['host'] if at == b['host'] else b['host'] + ' (now at ' + at + ')'} "
                     f"shows {what} (since {state})")
    return ("; ".join(shown) + ". RealRead has already notified the user, and the tab waits in its Chrome "
            "window (selected as soon as they switch to Chrome); the user completes it there and RealRead "
            "reminds them every few minutes. Other publishers go on "
            "meanwhile. Keep polling job_status (it resumes on its own) and tell the user plainly what is "
            "waiting for them. Never try to bypass it.")
