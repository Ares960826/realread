"""MCP server (stdio only: RealRead is a personal, local tool, not a shared service)."""

from __future__ import annotations

from typing import Annotated

from mcp.server import MCPServer
from pydantic import Field

from . import config, library
from .jobs import JobManager
from .policy import Guard, effective_limits

mcp = MCPServer(
    "realread",
    instructions=(
        "RealRead is an aid for literature work, not a reading pipeline. Searching usually gives only a paper's "
        "title and abstract; when that is not enough to judge or use a paper, RealRead lets you look further into "
        "it online with the user's own access (subscription papers through the user's logged-in Chrome window, "
        "papers open to anyone by plain HTTP), so the user does not have to download it. Keep working as you "
        "normally do and call RealRead only for the papers whose content you actually need; a paper you can "
        "already read with another tool does not need it. All requests are under built-in politeness limits "
        "(one request at a time per publisher, hourly and daily caps, or a site's own published rules where it "
        "has them, such as arXiv). "
        "Workflow: fetch_fulltext(ids) starts a background job; "
        "poll job_status with the job_id you got until it is finished. Then read what you need, not every word, "
        "and prefer RealRead's own reading tools over grepping the stored files: read_fulltext(id, max_chars=1000) "
        "gives the outline (headings with offsets), then read_fulltext(id, section=<a heading>) returns that whole "
        "section in one call; search_fulltext(pattern) finds a term, number or passage in one paper or across "
        "papers. "
        "Several agents can do this at the same time: they share one queue, each gets its own job and sees only its "
        "own papers, a paper two agents want is opened once, and stored papers return at once. Being in the queue "
        "is normal and never an error, so submit what you need and keep polling instead of giving up or switching "
        "away; a job's queued section says when its publishers open next. "
        "If a job reports state 'waiting_for_user' or 'action_required', RealRead has already notified "
        "the user with a desktop notification and the tab waits in its Chrome window; the user completes the bot check or "
        "sign-in there, and other publishers go on meanwhile. Keep polling job_status with a long wait_s rather "
        "than stopping to ask; the job "
        "resumes by itself; if nobody responds within the wait limit, that publisher's papers are deferred and "
        "the job goes on with the others. "
        "Never try to bypass checks or limits, and do not split work to get around them. "
        "If the daily limit is reached, continue the review with what is already stored."
    ),
)
jobs = JobManager()


def _cfg() -> config.Config:
    return config.load()


@mcp.tool()
async def fetch_fulltext(
    ids: Annotated[list[str], Field(description="DOIs or article URLs.", min_length=1, max_length=300)],
    refresh: Annotated[bool, Field(description="Refetch items already stored.")] = False,
    wait_s: Annotated[int, Field(ge=0, le=600, description="Seconds to wait for progress before returning.")] = 60,
) -> dict:
    """Start a background job that fetches and stores the full texts of papers you need to look into, then report its status.

    Pass the papers whose abstract is not enough, not every search hit. Already stored items return
    immediately. Fetching is rate-limited per publisher (one paper about every 20 s or more), so poll
    job_status with the returned job_id. Agents working in parallel share one queue, so this can be
    called while other jobs run.
    """
    job = jobs.start(_cfg(), ids, refresh)
    await jobs.wait(job, wait_s)
    return jobs.summary(job)


@mcp.tool()
async def job_status(
    job_id: Annotated[str | None, Field(description="Your job's id; default: the only running or the last job.")] = None,
    wait_s: Annotated[int, Field(ge=0, le=600, description="Wait up to this long for the job to progress.")] = 0,
    max_results: Annotated[int, Field(ge=1, le=300)] = 50,
) -> dict:
    """Progress of a fetch job, including whether it is waiting for the user."""
    if not job_id and len(running := jobs.running()) > 1:
        return {"error": "several jobs are running; pass the job_id you got from fetch_fulltext",
                "running": [{"job_id": j.id, "state": jobs.state(j), "progress": f"{len(j.results)}/{len(j.ids)}"}
                            for j in running]}
    job = jobs.get(job_id)
    if not job:
        return {"error": "no such job"}
    if wait_s:
        await jobs.wait(job, wait_s)
    return jobs.summary(job, max_results)


@mcp.tool()
def cancel_job(job_id: Annotated[str, Field(description="The id returned when you started the job.")]) -> dict:
    """Stop your own fetch job. Papers other agents' jobs also want go on; other jobs are not yours to cancel."""
    job = jobs.get(job_id)
    if not job:
        return {"error": "no such job"}
    jobs.cancel(job)
    return {"job_id": job.id, "state": jobs.state(job)}


@mcp.tool()
def read_fulltext(
    id: Annotated[str, Field(description="DOI or URL used when fetching.")],
    offset: Annotated[int, Field(ge=0)] = 0,
    max_chars: Annotated[int, Field(ge=1000, le=200_000)] = 12_000,
    section: Annotated[str | None, Field(description="Read only the section whose heading contains this text "
                                                      "(case-insensitive), e.g. 'method'; see `outline`.")] = None,
) -> dict:
    """Read the part of a stored full text you need. `next_offset` is null at the end.

    The first call (offset 0, no section) also returns `outline`: the headings with their offsets; pass
    max_chars=1000 when you only want the outline. Then read the sections that answer your question with
    `section` (one call returns the whole section), or find passages with search_fulltext; a whole paper is
    rarely needed. With `section`, reading stops at the next heading of the same level; for a PDF text that end
    is guessed, and `section_note` says where the text goes on.
    `text_path` / `text_sha256` name the stored file this text comes from (offsets match it), so a
    quote can be checked against it; `pdf_path` is the original PDF when one was stored.
    """
    cfg = _cfg()
    item_id = library.normalize_id(id)
    text = library.load_text(cfg, item_id)
    meta = library.load_meta(cfg, item_id)
    if text is None:
        return {"id": item_id, "status": meta.status if meta else "not_fetched",
                "message": meta.message if meta else "call fetch_fulltext first"}
    heads = library.outline(text)
    out: dict = {
        "id": item_id,
        "status": meta.status if meta else "",
        "message": meta.message if meta else "",
        "title": meta.title if meta else "",
        "total_chars": len(text),
        **library.stored_files(cfg, item_id),
        "full_text_evidence": meta.extra.get("full_text_evidence", "") if meta else "",
    }
    end_of_part = len(text)
    if section is not None:
        span = library.section_span(text, heads, section)
        if span is None:
            return {**out, "error": f"no heading contains {section!r}; pick one from `outline` or use search_fulltext",
                    "outline": heads}
        offset = max(offset, span[0])
        end_of_part = span[1]
        out["section_end"] = end_of_part
        if meta and meta.method == "pdf" and end_of_part < len(text):
            out["section_note"] = ("section end guessed from the PDF's text lines; if the text stops mid-thought, "
                                   f"go on with offset={end_of_part} and no section")
    elif offset == 0:
        out["outline"] = heads
        if meta and meta.method == "pdf":
            out["outline_note"] = "guessed from the PDF's text lines; a heading may be missing or extra"
    end = min(offset + max_chars, end_of_part)
    return {**out, "text": text[offset:end], "next_offset": end if end < end_of_part else None}


@mcp.tool()
def search_fulltext(
    pattern: Annotated[str, Field(description="Case-insensitive regular expression.")],
    ids: Annotated[list[str] | None, Field(description="Limit to these DOIs/URLs.")] = None,
    context_chars: Annotated[int, Field(ge=50, le=2000)] = 300,
    max_hits: Annotated[int, Field(ge=1, le=200)] = 50,
) -> list[dict]:
    """Search all stored full texts and return matching snippets with their offsets."""
    return library.search(_cfg(), pattern, ids, context_chars, max_hits)


@mcp.tool()
def library_status() -> dict:
    """Stored items by status, problems and why, and today's remaining quota."""
    cfg = _cfg()
    metas = library.all_meta(cfg)
    counts: dict[str, int] = {}
    for m in metas:
        counts[m.status] = counts.get(m.status, 0) + 1
    return {
        "counts": counts,
        "ok": [{"id": m.id, "title": m.title, "chars": m.chars} for m in metas if m.status == "ok"],
        "problems": [{"id": m.id, "status": m.status, "recorded_at": m.fetched_at, "message": m.message}
                     for m in metas if m.status != "ok"],
        "problems_note": "Results of earlier fetches, not live state. job_status shows what is running now.",
        "quota": Guard(cfg, effective_limits(cfg)[0]).usage(),
    }
