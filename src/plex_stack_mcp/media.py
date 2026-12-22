"""Read-only look at media files: listing, and comparison of the real content with what the name promises."""

from __future__ import annotations

import asyncio
import os
import re
import stat
from pathlib import Path
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError

VIDEO = {".mkv", ".mp4", ".avi", ".m4v", ".mov", ".ts", ".m2ts", ".wmv", ".mpg", ".mpeg", ".webm", ".vob", ".iso"}
DANGEROUS = {".exe", ".lnk", ".scr", ".bat", ".cmd", ".com", ".msi", ".ps1", ".vbs", ".js", ".jar", ".hta", ".pif"}
ARCHIVES = {".rar", ".zip", ".7z", ".r00"}


def roots() -> list[Path]:
    return [Path(x.strip()).resolve() for x in (os.environ.get("MEDIA_FOLDERS") or "").split(",") if x.strip()]


def allowed(path: str) -> Path:
    if not roots():
        raise ToolError("Set MEDIA_FOLDERS to the folders this server may read (same paths as in Sonarr/Radarr).")
    p = Path(path)
    real = p.resolve()
    if not p.is_absolute() or not any(real == r or r in real.parents for r in roots()):
        raise ToolError(f"Outside MEDIA_FOLDERS ({', '.join(map(str, roots()))}): {path}")
    if not real.exists():
        raise ToolError(f"Not found (or not mounted at the same path): {path}")
    return real


def _row(entry: Path, base: Path) -> dict | None:
    try:
        st = entry.lstat()
    except OSError:
        return None
    row: dict[str, Any] = {"path": str(entry.relative_to(base))}
    if stat.S_ISDIR(st.st_mode):
        return row | {"folder": True}
    if not stat.S_ISREG(st.st_mode):
        return row | {"link": True}
    row |= {"size": st.st_size, "links": st.st_nlink}
    ext = entry.suffix.lower()
    if ext in DANGEROUS:
        row["warning"] = "executable file, never expected in a media release"
    elif ext in ARCHIVES:
        row["warning"] = "archive, must be extracted before the import"
    return row


def list_files(path: str, recursive: bool, videos_only: bool, only_unlinked: bool, limit: int) -> dict:
    base = allowed(path)
    if base.is_file():
        return {"path": str(base), "files": [_row(base, base.parent)]}
    rows: list[dict] = []
    truncated = False

    def failed(e: OSError) -> None:
        raise ToolError(f"Cannot read {e.filename}: {e.strerror}")

    for folder, dirs, files in os.walk(base, onerror=failed if not recursive else None):
        dirs.sort()
        names = sorted(files) if recursive else [*dirs, *sorted(files)]
        for name in names:
            row = _row(Path(folder) / name, base)
            if row is None or (videos_only and Path(name).suffix.lower() not in VIDEO):
                continue
            if only_unlinked and row.get("links") != 1:
                continue
            if len(rows) >= limit:
                truncated = True
                break
            rows.append(row)
        if truncated or not recursive:
            break
    return {"path": str(base), "files": rows} | ({"truncated": True} if truncated else {})


def _int(value: Any) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return 0


def describe(tracks: list[dict]) -> dict:
    """Useful facts out of MediaInfo tracks."""
    of = lambda kind: [t for t in tracks if t.get("track_type") == kind]  # noqa: E731
    general, video = (of("General") or [{}])[0], (of("Video") or [{}])[0]
    out: dict[str, Any] = {"container": general.get("format"),
                           "minutes": round(_int(general.get("duration") or video.get("duration")) / 60000, 1)}
    if str(general.get("istruncated") or "").lower() == "yes":
        out["truncated"] = True
    if video:
        hdr = " / ".join(x for x in (video.get("hdr_format"), video.get("hdr_format_compatibility")) if x)
        if not hdr and video.get("transfer_characteristics") in ("PQ", "HLG"):
            hdr = video["transfer_characteristics"]
        out["video"] = {"codec": video.get("format"), "width": _int(video.get("width")), "height": _int(video.get("height")),
                        "bit_depth": _int(video.get("bit_depth")) or None, "hdr": hdr or None}
    out["audio"] = [{"language": t.get("language"), "codec": t.get("format"), "channels": _int(t.get("channel_s")) or None,
                     "title": t.get("title")} for t in of("Audio")]
    out["subtitles"] = [{"language": t.get("language"), "title": t.get("title"), "forced": t.get("forced") == "Yes"}
                        for t in of("Text")]
    return out


def findings(name: str, info: dict, expected_minutes: float | None = None) -> list[str]:
    """Contradictions between a release name (and the expected runtime) and the real content."""
    out: list[str] = []
    words = set(re.split(r"[^a-z0-9+]+", name.lower()))
    if info.get("truncated"):
        out.append("file is truncated: incomplete or corrupt")
    video = info.get("video")
    if not video:
        return [*out, "no video track: fake or corrupt file"]
    w, h = video["width"], video["height"]
    for tag, min_w, min_h in (("2160p", 3000, 1700), ("1080p", 1700, 900), ("720p", 1100, 650)):
        if tag in words and w < min_w and h < min_h:
            out.append(f"name says {tag}, real size is {w}x{h}")
    codec = str(video["codec"] or "")
    for tags, real in (({"x265", "h265", "hevc"}, "HEVC"), ({"x264", "h264", "avc"}, "AVC"), ({"av1"}, "AV1")):
        if words & tags and codec != real:
            out.append(f"name says {real}, real codec is {codec}")
    if words & {"hdr", "hdr10", "hdr10+", "dv", "dovi", "hlg"} and not video["hdr"]:
        out.append("name says HDR or Dolby Vision, but the video is SDR")

    def french(track: dict) -> bool:
        return str(track["language"] or "").lower().startswith("fr") or bool(
            re.search(r"\b(vf[a-z0-9]?|french|fran[cç]ais)\b", str(track["title"] or ""), re.I))

    audio, subs = info["audio"], info["subtitles"]
    unknown = any(not t["language"] for t in audio)
    if not audio:
        out.append("no audio track")
    elif words & {"french", "truefrench", "vf", "vff", "vfq", "vfi", "vf2"} and not any(map(french, audio)):
        out.append("name says French audio, " + ("but the audio language is not labelled: to check by ear" if unknown
                                                 else "but there is no French audio track"))
    if "multi" in words and len(audio) == 1:
        out.append("name says MULTi, but there is a single audio track")
    if words & {"vostfr", "subfrench"} and not any(map(french, subs)):
        out.append("name says French subtitles, but no French subtitle track was found (they may be burnt in or in another file)")
    if expected_minutes and info["minutes"]:
        if info["minutes"] < expected_minutes * 0.7:
            out.append(f"lasts {info['minutes']} min instead of about {expected_minutes:g}: sample, incomplete or wrong title")
        elif info["minutes"] > expected_minutes * 1.5 and info["minutes"] > expected_minutes + 20:
            out.append(f"lasts {info['minutes']} min instead of about {expected_minutes:g}: several episodes, long cut or wrong title")
    return out


def _parse(path: Path) -> list[dict]:
    from pymediainfo import MediaInfo
    return [t.to_data() for t in MediaInfo.parse(str(path)).tracks]


async def analyze(path: str, expected_minutes: float | None = None, name: str | None = None) -> dict:
    """`name` = release name, used in addition to the file name."""
    p = allowed(path)
    if not p.is_file():
        raise ToolError(f"Not a file: {path}")
    if p.suffix.lower() not in VIDEO:
        raise ToolError(f"Not a video file: {p.name}")
    try:
        with p.open("rb"):
            pass
        info = describe(await asyncio.wait_for(asyncio.to_thread(_parse, p), 60))
    except TimeoutError:
        raise ToolError(f"Reading {p.name} takes too long") from None
    except (OSError, RuntimeError) as e:
        raise ToolError(f"Cannot read {p.name}: {getattr(e, 'strerror', None) or type(e).__name__}") from None
    return info | {"problems": findings(f"{name or ''} {p.name}", info, expected_minutes)}


# HDR frames look grey and washed out unless they are converted
TONEMAP = ("zscale=t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,tonemap=hable:desat=0,"
           "zscale=t=bt709:m=bt709:r=tv,format=yuv420p")


async def _frame(path: Path, seconds: float, hdr: bool) -> bytes:
    """One JPEG frame; empty if there is nothing readable at this position."""
    filters = (TONEMAP + "," if hdr else "") + "scale='min(1280,iw*sar)':-2,setsar=1"
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-nostdin", "-v", "error", "-threads", "2", "-protocol_whitelist", "file", "-ss", f"{seconds:.2f}",
        "-i", f"file:{path}", "-map", "0:v:0", "-frames:v", "1", "-vf", filters, "-c:v", "mjpeg", "-q:v", "4",
        "-pix_fmt", "yuvj420p", "-f", "image2pipe", "pipe:1",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), 60)
    except TimeoutError:
        return b""
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    return out


async def screenshots(path: str, count: int, at_minutes: list[float] | None) -> list[tuple[float, bytes]]:
    """(minute, JPEG) pairs, spread over the video unless given; an empty JPEG means an unreadable position."""
    p = allowed(path)
    info = await analyze(path)
    if not info.get("video"):
        raise ToolError(f"No video track in {p.name}")
    if at_minutes:
        moments = [max(0.0, float(m)) for m in at_minutes[:8]]
    else:
        count = max(1, min(count, 8))
        # between 10% and 85%: neither the opening logos nor the end credits
        moments = [info["minutes"] * (0.1 + 0.75 * (i + 0.5) / count) for i in range(count)]
    try:
        # one at a time: spare the disks
        return [(round(m, 1), await _frame(p, m * 60, bool(info["video"]["hdr"]))) for m in moments]
    except FileNotFoundError:
        raise ToolError("ffmpeg is not installed on the MCP server") from None
