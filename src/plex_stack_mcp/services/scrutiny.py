"""Scrutiny: health of the disks (SMART)."""

from __future__ import annotations

from mcp.server.mcpserver import MCPServer

from ..client import pick, tool
from ..state import state


def _verdict(status: int | None) -> str:
    """Bit flags: 1 = failed according to SMART, 2 = according to Scrutiny, 8 = accepted by the user."""
    if status is None:
        return "unknown"
    reasons = [text for bit, text in ((1, "SMART"), (2, "Scrutiny thresholds")) if status & bit]
    return f"FAILED ({', '.join(reasons)})" if reasons else "passed"


def register(mcp: MCPServer) -> None:
    @tool(mcp)
    async def scrutiny_disks(instance: str | None = None, only_failed: bool = False) -> list:
        """Health of the server's disks: verdict, temperature (°C), age (hours), date of the last check.
        An old last check means that the disk no longer reports."""
        c = state.s().get("scrutiny", instance)
        out = []
        for id_, row in ((await c.get("/summary")).get("data") or {}).get("summary", {}).items():
            d, smart = row.get("device") or {}, row.get("smart") or {}
            verdict = _verdict(d.get("device_status"))
            if d.get("archived") or (only_failed and verdict == "passed"):
                continue
            out.append({"disk_id": id_, "name": d.get("friendly_name") or d.get("label") or d.get("device_name"),
                        "device": d.get("device_name"), **pick(d, ["model_name", "serial_number"]),
                        "capacity_tb": round((d.get("capacity") or 0) / 1e12, 2), "health": verdict,
                        **pick(smart, ["temp", "power_on_hours", "collector_date"])})
        return sorted(out, key=lambda r: (r["health"] == "passed", r["device"] or ""))

    @tool(mcp)
    async def scrutiny_disk_details(disk_id: str, instance: str | None = None) -> dict:
        """SMART attributes of a disk that are not normal (disk_id from scrutiny_disks), from its latest check."""
        c = state.s().get("scrutiny", instance)
        res = await c.get(f"/device/{disk_id}/details")
        data, meta = res.get("data") or {}, res.get("metadata") or {}
        d = data.get("device") or {}
        latest = max(data.get("smart_results") or [{}], key=lambda r: r.get("date") or "")
        attrs = latest.get("attrs") or {}
        bad = [{"attribute": (meta.get(k) or {}).get("display_name") or k,
                **pick(a, ["value", "raw_value", "thresh", "status_reason"])}
               for k, a in attrs.items() if (a.get("status") or 0) & 7]  # 8 = accepted by the user
        return {**pick(d, ["device_name", "model_name", "serial_number"]), "health": _verdict(d.get("device_status")),
                **pick(latest, ["date", "temp", "power_on_hours", "power_cycle_count"]),
                "attributes_checked": len(attrs), "abnormal_attributes": bad}
