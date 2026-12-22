"""Find posters on TMDB and have a vision model (OpenRouter) check the text printed on them."""

from __future__ import annotations

import base64
import json
import os
import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
from mcp.server.mcpserver.exceptions import ToolError

TMDB_API = "https://api.themoviedb.org/3"
TMDB_IMAGES = "https://image.tmdb.org/t/p"
OPENROUTER = "https://openrouter.ai/api/v1/chat/completions"

transport: httpx.AsyncBaseTransport | None = None  # replaced by the tests

PROMPT = """You check movie posters. Transcribe EVERY piece of text printed on this poster, including small print:
title, tagline, actor or director names, credits block, dates, awards, studio or streaming logos, ratings, watermarks.
Then classify. The titles of this movie are: {titles}.
- title_text: the movie title exactly as printed, with its subtitle or part number ("" if there is none)
- other_texts: every other text or readable logo added on the poster, one entry each ([] if there is none).
  Leave out what belongs to the pictured scene itself: street signs, buildings, uniforms, name patches, objects.
- confidence: from 0 to 1, how sure you are that nothing was missed or misread; lower it for blurry or tiny text."""

SCHEMA = {"name": "poster", "strict": True, "schema": {
    "type": "object", "additionalProperties": False, "required": ["title_text", "other_texts", "confidence"],
    "properties": {"title_text": {"type": "string"}, "other_texts": {"type": "array", "items": {"type": "string"}},
                   "confidence": {"type": "number"}}}}


def model() -> str:
    return os.environ.get("POSTER_MODEL") or "mistralai/mistral-5-nano"


def min_confidence() -> float:
    return float(os.environ.get("POSTER_MIN_CONFIDENCE") or 0.9)


def languages() -> list[str]:
    """Accepted title languages, besides the original one."""
    return [x.strip().lower() for x in (os.environ.get("POSTER_LANGUAGES") or "en").split(",") if x.strip()]


def movie_folders(files: list[str]) -> list[Path]:
    """Folders of these video files where poster.jpg may be written: strictly inside one of POSTER_FOLDERS."""
    roots = [Path(x.strip()).resolve() for x in (os.environ.get("POSTER_FOLDERS") or "").split(",") if x.strip()]
    folders = dict.fromkeys(Path(f).parent.resolve() for f in files)
    return [d for d in folders if d.is_dir() and any(r in d.parents for r in roots)]


def save_poster(folder: Path, image: bytes) -> None:
    """Write poster.jpg, readable by everyone, never leaving a partial file."""
    if not image.startswith(b"\xff\xd8\xff"):
        raise ToolError("not a JPEG image")
    tmp = folder / f".poster-{os.getpid()}.tmp"
    try:
        tmp.write_bytes(image)
        tmp.chmod(0o644)
        tmp.replace(folder / "poster.jpg")
    finally:
        tmp.unlink(missing_ok=True)


@dataclass
class Movie:
    kind: str                    # movie or tv
    tmdb_id: str
    titles: list[str] = field(default_factory=list)
    candidates: list[dict] = field(default_factory=list)
    warning: str = ""


@dataclass
class Verdict:
    ok: bool          # only the title, in an accepted language
    sure: bool        # ok, and confident enough to be applied without asking
    confidence: float
    title: str
    other: list[str]

    def summary(self) -> dict:
        return {"title_only": self.ok, "confidence": self.confidence, "title_read": self.title, "other_text": self.other}


async def _request(method: str, url: str, **kw: Any) -> httpx.Response:
    host = httpx.URL(url).host
    try:
        async with httpx.AsyncClient(timeout=60, transport=transport) as http:
            r = await http.request(method, url, **kw)
    except httpx.HTTPError as e:
        raise ToolError(f"Cannot reach {host}: {type(e).__name__}") from None
    if r.status_code >= 400:
        raise ToolError(f"{host}: HTTP {r.status_code}")  # no URL: it may contain the key
    return r


async def tmdb(path: str, **params: Any) -> dict:
    key = os.environ.get("TMDB_API_KEY")
    if not key:
        raise ToolError("Set TMDB_API_KEY (free: themoviedb.org > Settings > API).")
    headers = {"Authorization": f"Bearer {key}"} if key.startswith("eyJ") else {}
    if not headers:
        params["api_key"] = key
    return (await _request("GET", f"{TMDB_API}{path}", params=params, headers=headers)).json()


async def find(kind: str, tmdb_id: str) -> Movie:
    """Posters in the accepted languages, then in the original one, best rated first. Textless ones are left out."""
    accepted = languages()
    details = await tmdb(f"/{kind}/{tmdb_id}", append_to_response="translations")
    original = details.get("original_language") or ""
    name = "title" if kind == "movie" else "name"
    titles = [details.get(f"original_{name}")]
    for t in (details.get("translations") or {}).get("translations") or []:
        if t.get("iso_639_1") in accepted:
            titles.append((t.get("data") or {}).get(name))
    if "en" in (*accepted, original):
        titles.append(details.get(name))  # TMDB answers in English by default
    order = list(dict.fromkeys([*accepted, original]))
    images = await tmdb(f"/{kind}/{tmdb_id}/images", include_image_language=",".join(order))
    posters = [p for p in images.get("posters") or [] if p.get("iso_639_1") in order]
    posters.sort(key=lambda p: (order.index(p["iso_639_1"]), -(p.get("vote_average") or 0), -(p.get("vote_count") or 0)))
    return Movie(kind, tmdb_id, list(dict.fromkeys(t for t in titles if t)),
                 [{"url": f"{TMDB_IMAGES}/original{p['file_path']}", "preview": f"{TMDB_IMAGES}/w780{p['file_path']}",
                   "language": p["iso_639_1"]} for p in posters])


async def download(url: str) -> tuple[bytes, str]:
    r = await _request("GET", url)
    ctype = r.headers.get("content-type", "").split(";")[0]
    if not ctype.startswith("image/"):
        raise ToolError(f"Not an image: {ctype}")
    return r.content, ctype


def _words(text: str) -> list[str]:
    text = unicodedata.normalize("NFKD", text.casefold())
    return re.findall(r"\w+", "".join(ch for ch in text if not unicodedata.combining(ch)))


def matches_title(text: str, titles: list[str]) -> bool:
    """The printed title is one of the titles, or a part of it without its subtitle ("Dune" for "Dune: Part Two")."""
    printed = _words(text)
    joined = "".join(printed)
    for title in titles:
        parts = [title, *re.split(r"\s*[:–—]\s*|\s+-\s+", title)]
        if joined and joined in {"".join(_words(p)) for p in parts}:
            return True
    return False


async def judge(image: bytes, ctype: str, titles: list[str]) -> Verdict:
    """The model only reads; whether the text is acceptable is decided here."""
    key = os.environ.get("OPENROUTER_API_KEY")
    if not key:
        raise ToolError("Set OPENROUTER_API_KEY to check posters automatically.")
    body = {"model": model(), "temperature": 0, "max_tokens": 8000,
            "response_format": {"type": "json_schema", "json_schema": SCHEMA},
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": PROMPT.format(titles=json.dumps(titles, ensure_ascii=False))},
                {"type": "image_url", "image_url": {"url": f"data:{ctype};base64,{base64.b64encode(image).decode()}"}}]}]}
    for attempt in (1, 2):  # small models sometimes return an empty answer
        r = await _request("POST", OPENROUTER, json=body, headers={"Authorization": f"Bearer {key}"})
        try:
            out = json.loads(r.json()["choices"][0]["message"]["content"])
            title, confidence = str(out["title_text"]), float(out["confidence"])
            other = [str(t) for t in out["other_texts"] if str(t).strip()]
            break
        except (KeyError, IndexError, TypeError, ValueError):
            if attempt == 2:
                raise ToolError(f"{model()}: unreadable answer") from None
    ok = not other and matches_title(title, titles)
    return Verdict(ok, ok and confidence >= min_confidence(), confidence, title, other)
