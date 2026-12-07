"""On-disk library of extracted full texts: <library>/<key>/{fulltext.md, meta.json, source.pdf}."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .config import Config

_DOI_RE = re.compile(r"10\.\d{4,9}/\S+", re.I)

# Statuses with stored text.
TEXT_STATUSES = ("ok", "partial")


def normalize_id(raw: str) -> str:
    """Return a bare lowercase DOI when one is present, else the URL unchanged."""
    raw = raw.strip()
    low = raw.lower()
    if low.startswith("http") and "doi.org/" not in low:
        return raw
    m = _DOI_RE.search(raw)
    return m.group(0).rstrip(".,;").lower() if m else raw


def is_doi(item_id: str) -> bool:
    return bool(_DOI_RE.fullmatch(item_id))


def key_for(item_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", item_id)[:180]


@dataclass
class Meta:
    id: str
    # ok | partial | no_access | not_extracted | not_found | needs_user | needs_login | rate_limited | deferred
    # | refused | error
    status: str
    method: str = ""  # html | pdf
    source_url: str = ""
    final_url: str = ""
    title: str = ""
    chars: int = 0
    fetched_at: str = ""
    message: str = ""
    extra: dict = field(default_factory=dict)


def entry_dir(cfg: Config, item_id: str) -> Path:
    return cfg.library / key_for(item_id)


def _header(meta: Meta) -> str:
    lines = [f"title: {meta.title}", f"id: {meta.id}", f"source: {meta.final_url or meta.source_url}",
             f"method: {meta.method}", f"fetched_at: {meta.fetched_at}"]
    return "---\n" + "\n".join(lines) + "\n---\n\n"


def save(cfg: Config, meta: Meta, text: str | None = None, pdf: bytes | None = None) -> None:
    d = entry_dir(cfg, meta.id)
    d.mkdir(parents=True, exist_ok=True)
    if text is not None:
        stored = _header(meta) + text
        meta.chars = len(stored)  # same count as read_fulltext's total_chars, so offsets line up
        (d / "fulltext.md").write_text(stored)
    if pdf is not None:
        (d / "source.pdf").write_bytes(pdf)
    (d / "meta.json").write_text(json.dumps(asdict(meta), ensure_ascii=False, indent=1))


def load_meta(cfg: Config, item_id: str) -> Meta | None:
    f = entry_dir(cfg, item_id) / "meta.json"
    return Meta(**json.loads(f.read_text())) if f.exists() else None


def stored_files(cfg: Config, item_id: str) -> dict:
    """Local paths of a stored paper, and the SHA-256 of its text file, for checking quotes against it."""
    d = entry_dir(cfg, item_id)
    text, pdf = d / "fulltext.md", d / "source.pdf"
    out: dict = {"text_path": str(text) if text.exists() else None, "pdf_path": str(pdf) if pdf.exists() else None}
    if text.exists():
        out["text_sha256"] = hashlib.sha256(text.read_bytes()).hexdigest()
    return out


def load_text(cfg: Config, item_id: str) -> str | None:
    f = entry_dir(cfg, item_id) / "fulltext.md"
    return f.read_text() if f.exists() else None


def all_meta(cfg: Config) -> list[Meta]:
    if not cfg.library.exists():
        return []
    return [Meta(**json.loads(f.read_text())) for f in sorted(cfg.library.glob("*/meta.json"))]


def search(cfg: Config, pattern: str, ids: list[str] | None = None, context: int = 300, max_hits: int = 50) -> list[dict]:
    """Regex (case-insensitive) search across stored full texts, returning snippets."""
    rx = re.compile(pattern, re.I)
    wanted = {normalize_id(i) for i in ids} if ids else None
    hits: list[dict] = []
    for meta in all_meta(cfg):
        if meta.status not in TEXT_STATUSES or (wanted and meta.id not in wanted):
            continue
        text = load_text(cfg, meta.id) or ""
        # Skip the front matter (title, id, source): hits there are not in the paper's text.
        start = text.find("\n---\n", 4) + 5 if text.startswith("---\n") else 0
        for m in rx.finditer(text, start):
            a, b = max(0, m.start() - context), min(len(text), m.end() + context)
            hits.append({"id": meta.id, "title": meta.title, "offset": m.start(), "snippet": text[a:b]})
            if len(hits) >= max_hits:
                return hits
    return hits


# Headings of a stored text, so an agent can read the section it needs instead of the whole paper.
MAX_OUTLINE = 80
_MD_HEADING = re.compile(r"^(#{1,6})[ \t]+(.+?)[ \t#]*$", re.M)
# PDF text has no markup: a heading is a short line that is numbered ("2.1 Methods", "III. RESULTS",
# "B. Setup"), a number alone on a line with an upper-case title on the next ("2\nTHE PROPOSED MODEL", common in
# IEEE layouts; "4.1\nExperiment Setup" for its subsections), or a usual section name on its own. Roman and letter
# numbers may lack the space ("I.INTRODUCTION"). The numbered forms are case-sensitive: a title starts with a
# capital, so wrapped sentence lines ("2 is a data fidelity term", "16 low-rank ...") are not headings.
_PDF_HEADING = re.compile(
    r"^[ \t]*(?:(?P<num>\d{1,2}(?:\.\d{1,2}){0,2})\.?[ \t]+|(?P<roman>[IVX]{1,5})\.[ \t]*|(?P<letter>[A-H])\.[ \t]*)"
    r"(?P<title>[A-Z][^\n]{1,78}?)[ \t]*$"
    r"|^[ \t]*(?P<snum>\d{1,2}|[IVX]{1,5}\.?)[ \t]*\n[ \t]*(?P<stitle>[A-Z][A-Z0-9 &:/,\-]{2,70}?)[ \t]*$"
    r"|^[ \t]*(?P<dnum>\d{1,2}(?:\.\d{1,2}){1,2})[ \t]*\n[ \t]*(?P<dtitle>[A-Z][\w&:/,\- ]{2,70}? [\w&:/,\- ]+?)[ \t]*$"
    r"|^[ \t]*(?P<named>(?i:Abstract|Introduction|Background|Related Works?|Methods?|Materials and Methods"
    r"|Methodology|Experiments?|Results(?: and Discussion)?|Discussion|Conclusions?|Acknowledge?ments?|References"
    r"|Bibliography))[ \t]*$", re.M)
_END_MATTER = re.compile(r"^(?:references|bibliography)$", re.I)
# A numbered "heading" that reads like a sentence, an author's affiliation, a URL or an equation is body text.
_NOT_A_TITLE = re.compile(r",\s+(?!and\b|or\b)[a-z]|[=@]|https?:|\b(?:is|are) with\b|[-,.;:]$|\.\s+[A-Z]"
                          r"|^(?:We|Our|Table|Fig|Figure)\b|\b(?:University|Institute|Department|contributed)\b")
# End matter keeps its plain name even in a paper whose sections are numbered.
_UNNUMBERED_OK = re.compile(r"(?i)abstract|acknowledge?ments?|references|bibliography")


# A run-in heading ("2.2. Independent HOSVD. We introduce ...") ends at its first full stop.
_RUN_IN = re.compile(r"([A-Z][^.]{1,60}?)\.\s+[A-Z]")


def _title_ok(title: str) -> bool:
    return not _NOT_A_TITLE.search(title) and len(title.split()) <= 12


def _is_table_cell(text: str, end: int) -> bool:
    """A table's column header ("Method", "Background") is followed by more short cells, not by prose
    (a PDF text with one word per line has lower-case words among them)."""
    lines = [s.strip() for s in text[end:end + 400].split("\n") if s.strip()][:4]
    return len(lines) == 4 and all(len(s) <= 24 and not s.endswith(".") and not s[0].islower() for s in lines)


def outline(text: str) -> list[dict]:
    """Headings with their level and offset; from Markdown headings, else guessed from PDF text lines."""
    found = [{"heading": m.group(2).strip(), "level": len(m.group(1)), "offset": m.start()}
             for m in _MD_HEADING.finditer(text)]
    if len(found) < 3:
        found = []
        for m in _PDF_HEADING.finditer(text):
            prose_follows = named = False
            if title := m.group("stitle"):
                # Captions and running page headers (repeated on every page) are not section titles.
                lines = re.findall(rf"(?m)^[ \t]*{re.escape(title)}[ \t]*$", text)
                if re.match(r"(?:TABLE|FIG)", title) or len(lines) > 1 or len(re.findall(r"[A-Z]", title)) < 3:
                    continue
                heading, level = f"{m.group('snum').rstrip('.')} {title}", 1
            elif title := m.group("dtitle"):
                if not _title_ok(title) or int(m.group("dnum").split(".")[0]) > 20:
                    continue
                heading, level = f"{m.group('dnum')} {title}", m.group("dnum").count(".") + 1
            elif m.group("named"):
                if not m.group("named")[0].isupper():  # a lone lower-case word is a wrapped line
                    continue
                heading, level = m.group(0).strip(), 1
                named = True
            else:
                title, head = m.group("title"), m.group(0).strip()
                if m.group("num") and int(m.group("num").split(".")[0]) > 20:  # "85.38 The ..." is a table value
                    continue
                run_in = _RUN_IN.match(title) if m.group("num") and head[len(m.group("num"))] == "." else None
                if run_in and _title_ok(run_in.group(1)) and len(run_in.group(1).split()) <= 8:
                    head = head[:len(head) - len(title)] + run_in.group(1)
                    prose_follows = True  # the rest of its line is body text, so it is no table cell
                elif not _title_ok(title):
                    continue
                heading = head
                level = m.group("num").count(".") + 1 if m.group("num") else (1 if m.group("roman") else 2)
            if not prose_follows and _is_table_cell(text, m.end()):
                continue
            found.append({"heading": heading, "level": level, "offset": m.start(), "named": named})
            if m.group("named") and _END_MATTER.match(m.group("named")):
                break  # numbered lines in the reference list are not headings
        # Where sections are numbered, a bare "Method" or "Results" line is a table's column header.
        if sum(not h["named"] and h["level"] == 1 for h in found) >= 3:
            found = [h for h in found if not h["named"] or _UNNUMBERED_OK.fullmatch(h["heading"])]
        for h in found:
            del h["named"]
    return found[:MAX_OUTLINE]


def section_span(text: str, heads: list[dict], name: str) -> tuple[int, int] | None:
    """Offsets of the first section whose heading contains `name`, up to the next heading at its level or above."""
    want = name.strip().lower()
    for i, h in enumerate(heads):
        if want and want in h["heading"].lower():
            end = next((n["offset"] for n in heads[i + 1:] if n["level"] <= h["level"]), len(text))
            return h["offset"], end
    return None
