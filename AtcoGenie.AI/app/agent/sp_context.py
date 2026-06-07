"""
HCMS Recruitment stored-procedure context loader.

Provides lightweight context snippets for tool descriptions and router guidance,
backed by app/context/recruitment_sp_contracts.json.
"""

from __future__ import annotations

import json
import os
from functools import lru_cache
from pathlib import Path
from typing import Any

DEFAULT_CONTEXT_PATH = (
    Path(__file__).resolve().parents[1]
    / "context"
    / "recruitment_sp_contracts.json"
)


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


@lru_cache(maxsize=1)
def load_context_pack() -> dict[str, Any]:
    configured = os.getenv("HCMS_RECRUITMENT_SP_CONTEXT_PATH", "").strip()
    path = Path(configured) if configured else DEFAULT_CONTEXT_PATH
    if not path.exists():
        return {}

    with path.open("r", encoding="utf-8-sig") as f:
        data = json.load(f)

    if not isinstance(data, dict):
        return {}
    return data


def get_profile(sp_name: str) -> dict[str, Any]:
    pack = load_context_pack()
    tools = pack.get("tools", {}) if isinstance(pack.get("tools"), dict) else {}
    wanted = (sp_name or "").strip().lower()

    for tool_name, profile in tools.items():
        if not isinstance(profile, dict):
            continue
        current = str(profile.get("sp_name", "")).strip().lower()
        if current == wanted:
            return {"tool_name": tool_name, **profile}
    return {}


def build_tool_context(sp_name: str) -> str:
    profile = get_profile(sp_name)
    if not profile:
        return ""

    form_id = profile.get("form_id", "")
    params = _as_list(profile.get("param_order"))
    defaults = profile.get("defaults") if isinstance(profile.get("defaults"), dict) else {}

    lines = [
        f"Tool: {profile.get('tool_name', '')}",
        f"Report label: {profile.get('report_label', '')}",
        f"Rights form_id: {form_id}",
    ]

    if params:
        lines.append("Param order: " + ", ".join(str(p) for p in params))
    if defaults:
        lines.append("Defaults: " + ", ".join(f"{k}={v}" for k, v in defaults.items()))

    return "\n".join(line for line in lines if line and not line.endswith(": "))


def build_router_context() -> str:
    pack = load_context_pack()
    tools = pack.get("tools", {}) if isinstance(pack.get("tools"), dict) else {}
    if not tools:
        return ""

    lines = [
        "## HCMS Recruitment Router Context",
        "Map user intent to recruitment tools only.",
        "- applicants/search/name/phone/email -> search_applicants",
        "- requisition/openings/positions -> requisition_summary",
        "- interview/stage/pipeline -> interview_pipeline_report",
        "- shortlist/reject/selection outcome -> shortlist_reject_summary",
        "- export/csv/download -> export_report_to_csv",
        "",
        "Configured SP contracts:",
    ]

    for tool_name, profile in tools.items():
        if not isinstance(profile, dict):
            continue
        lines.append(
            f"- {tool_name}: sp={profile.get('sp_name', '')}, form_id={profile.get('form_id', '')}"
        )

    return "\n".join(lines)
