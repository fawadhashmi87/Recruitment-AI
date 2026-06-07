"""
HCMSGenie AI Engine - Recruitment Tools

Recruitment-first toolset with stable external chat contracts.
Implements Strategy + Adapter + Policy Guard:
- Strategy: datasource resolution remains in DatabaseManager resolver (logical "pharma" source).
- Adapter: NL-extracted args are adapted to SP param order via contract registry.
- Policy Guard: rights checks per tool/form in HCMSRecruitment namespace.
"""

from __future__ import annotations

import asyncio
import csv
import json
import os
import re
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field

from app.agent import progress
from app.agent.result_payload import set_result_payload
from app.agent.user_context import ResolvedUserContext
from app.config import get_settings
from app.database.manager import DatabaseManager
from app.database.resilience import (
    BulkheadRejectedError,
    CircuitOpenError,
    DatabaseTimeoutError,
)
from app.logging_config import get_logger
from app.security.context import SecurityContext

logger = get_logger(__name__)

CONTRACT_PATH = Path(__file__).resolve().parents[1] / "context" / "recruitment_sp_contracts.json"

_last_report_state: dict[str, Any] = {}


class SearchApplicantsInput(BaseModel):
    query: str = Field(description="Applicant name/email/phone or keyword")
    status: Optional[str] = Field(default=None, description="Optional applicant status filter")
    from_date: Optional[str] = Field(default=None, description="Optional start date in YYYY-MM-DD")
    to_date: Optional[str] = Field(default=None, description="Optional end date in YYYY-MM-DD")
    team_name: Optional[str] = Field(default=None, description="Optional hiring team name")
    top_n: int = Field(default=100, description="Max rows to fetch")


class RequisitionSummaryInput(BaseModel):
    requisition_code: Optional[str] = Field(default=None, description="Requisition code/id")
    department: Optional[str] = Field(default=None, description="Department filter")
    status: Optional[str] = Field(default=None, description="Requisition status filter")
    from_date: Optional[str] = Field(default=None, description="Optional start date YYYY-MM-DD")
    to_date: Optional[str] = Field(default=None, description="Optional end date YYYY-MM-DD")
    team_name: Optional[str] = Field(default=None, description="Optional hiring team")


class InterviewPipelineInput(BaseModel):
    requisition_code: Optional[str] = Field(default=None, description="Requisition code/id")
    stage: Optional[str] = Field(default=None, description="Interview stage filter")
    from_date: Optional[str] = Field(default=None, description="Optional start date YYYY-MM-DD")
    to_date: Optional[str] = Field(default=None, description="Optional end date YYYY-MM-DD")
    team_name: Optional[str] = Field(default=None, description="Optional hiring team")


class ShortlistRejectInput(BaseModel):
    requisition_code: Optional[str] = Field(default=None, description="Requisition code/id")
    from_date: Optional[str] = Field(default=None, description="Optional start date YYYY-MM-DD")
    to_date: Optional[str] = Field(default=None, description="Optional end date YYYY-MM-DD")
    team_name: Optional[str] = Field(default=None, description="Optional hiring team")


class ExportReportInput(BaseModel):
    report_name: str = Field(description="Name of the latest report to export")


def _load_contracts() -> dict[str, Any]:
    if not CONTRACT_PATH.exists():
        return {"application_code": "HCMSRecruitment", "tools": {}}
    with CONTRACT_PATH.open("r", encoding="utf-8-sig") as f:
        data = json.load(f)
    return data if isinstance(data, dict) else {"application_code": "HCMSRecruitment", "tools": {}}


def _safe_str(value: Any, default: str = "") -> str:
    if value is None:
        return default
    return str(value).strip()


def _user_safe_db_error(exc: Exception) -> str:
    if isinstance(exc, BulkheadRejectedError):
        return "The recruitment data service is busy. Please retry in a moment."
    if isinstance(exc, CircuitOpenError):
        return "Recruitment DB access is temporarily paused after repeated failures. Please retry shortly."
    if isinstance(exc, DatabaseTimeoutError):
        return "Recruitment query timed out. Please narrow the date range or filters."
    return str(exc)


def _matches_form(tool_form_id: str, user_form_id: str) -> bool:
    if not tool_form_id or not user_form_id:
        return False
    tool_fid = tool_form_id.lower()
    user_fid = user_form_id.lower()
    return user_fid == tool_fid or tool_fid in user_fid or user_fid in tool_fid


def _check_access(
    *,
    user_context: ResolvedUserContext,
    security_context: SecurityContext,
    app_code: str,
    form_id: str,
    report_label: str,
) -> Optional[str]:
    if user_context.is_admin:
        return None

    for right in security_context.role_profile.form_rights:
        current_app = _safe_str(right.application_code).lower()
        current_form = _safe_str(right.form_id)
        if current_app != app_code.lower():
            continue
        if _matches_form(form_id, current_form) and right.view_mode is True:
            return None

    logger.warning(
        "recruitment_access_denied",
        user=security_context.user_id,
        application_code=app_code,
        form_id=form_id,
        report=report_label,
        rights_count=len(security_context.role_profile.form_rights),
    )
    return f"ACCESS DENIED: You do not have permission to view {report_label}."


def _normalize_args(contract: dict[str, Any], provided: dict[str, Any]) -> list[Any]:
    defaults = contract.get("defaults") if isinstance(contract.get("defaults"), dict) else {}
    param_order = contract.get("param_order") if isinstance(contract.get("param_order"), list) else []
    merged = dict(defaults)
    for k, v in provided.items():
        if v is None:
            continue
        merged[k] = v
    return [merged.get(p) for p in param_order]


def _rows_to_markdown(columns: list[str], rows: list[tuple], max_rows: int = 15) -> str:
    if not columns:
        return "No tabular output returned."
    if not rows:
        return "No rows returned for the provided filters."

    top = rows[:max_rows]
    header = "| " + " | ".join(columns) + " |"
    sep = "| " + " | ".join(["---"] * len(columns)) + " |"
    body = []
    for row in top:
        body.append("| " + " | ".join(_safe_str(v, "") for v in row) + " |")

    more = ""
    if len(rows) > max_rows:
        more = f"\n\nShowing first {max_rows} of {len(rows)} rows."

    return "\n".join([header, sep, *body]) + more


def _dict_rows_to_markdown(rows: list[dict[str, Any]], max_rows: int = 25) -> str:
    if not rows:
        return "No rows returned for the provided filters."
    columns = list(rows[0].keys())
    top = rows[:max_rows]
    header = "| " + " | ".join(columns) + " |"
    sep = "| " + " | ".join(["---"] * len(columns)) + " |"
    body = []
    for row in top:
        body.append("| " + " | ".join(_safe_str(row.get(col), "") for col in columns) + " |")
    more = ""
    if len(rows) > max_rows:
        more = f"\n\nShowing first {max_rows} of {len(rows)} rows."
    return "\n".join([header, sep, *body]) + more


def _dict_rows_to_markdown_with_headers(
    columns: list[str],
    headers: list[str],
    rows: list[dict[str, Any]],
    max_rows: int = 25,
) -> str:
    if not rows:
        return "No rows returned for the provided filters."
    top = rows[:max_rows]
    safe_headers = headers if len(headers) == len(columns) else columns
    header = "| " + " | ".join(safe_headers) + " |"
    sep = "| " + " | ".join(["---"] * len(columns)) + " |"
    body = []
    for row in top:
        body.append("| " + " | ".join(_safe_str(row.get(col), "") for col in columns) + " |")
    more = ""
    if len(rows) > max_rows:
        more = f"\n\nShowing first {max_rows} of {len(rows)} rows."
    return "\n".join([header, sep, *body]) + more


_MPR_COLUMNS = ["Appid", "FirstName", "MiddleName", "LastName", "MPRCode", "AppDate", "StatusId"]
_MPR_DEFAULT_DISPLAY_COLUMNS = [
    "Applicant ID",
    "First Name",
    "Middle Name",
    "Last Name",
    "MPR Code",
    "Applied On",
    "Application Status",
]
_MPR_SOURCE_COLUMN_BY_RESULT_COLUMN = {
    "Appid": "AppId",
    "MPRCode": "JobCode",
    "AppDate": "AppDate",
    "StatusId": "StatusId",
}
_MPR_METADATA_CACHE_TTL_SECONDS = 60 * 60
_mpr_metadata_cache: dict[str, Any] = {"loaded_at": 0.0, "metadata": None}
_mpr_metadata_lock = asyncio.Lock()
_MPR_ROUTING_BASE_TERMS = {
    "mpr",
    "mprs",
    "man power requisition",
    "manpower requisition",
    "job code",
    "application status",
    "applied for job",
    "applied on",
}


def _coerce_datetime(value: Any) -> Optional[datetime]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    text = _safe_str(value)
    if not text:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt)
        except Exception:
            continue
    return None


def _normalize_route_text(value: str) -> str:
    text = _safe_str(value).lower()
    text = re.sub(r"[^a-z0-9\s]", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def _normalize_mpr_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    for row in rows:
        n = {col: row.get(col) for col in _MPR_COLUMNS}
        n["Appid"] = int(n["Appid"]) if n.get("Appid") not in (None, "") else None
        n["FirstName"] = _safe_str(n.get("FirstName"))
        n["MiddleName"] = _safe_str(n.get("MiddleName"))
        n["LastName"] = _safe_str(n.get("LastName"))
        n["MPRCode"] = _safe_str(n.get("MPRCode"))
        dt = _coerce_datetime(n.get("AppDate"))
        n["AppDate"] = dt.strftime("%Y-%m-%d %H:%M") if dt else _safe_str(n.get("AppDate"))
        n["StatusId"] = int(n["StatusId"]) if n.get("StatusId") not in (None, "") else None
        normalized.append(n)
    return normalized


def _map_mpr_display_metadata(position_descriptions: dict[str, str]) -> dict[str, Any]:
    display_columns = list(_MPR_DEFAULT_DISPLAY_COLUMNS)
    column_descriptions: dict[str, str] = {}

    for result_col, source_col in _MPR_SOURCE_COLUMN_BY_RESULT_COLUMN.items():
        desc = _safe_str(position_descriptions.get(source_col))
        if desc:
            column_descriptions[result_col] = desc

    return {"display_columns": display_columns, "column_descriptions": column_descriptions}


def _extract_mpr_routing_terms_from_descriptions(column_descriptions: dict[str, str]) -> set[str]:
    terms = set(_MPR_ROUTING_BASE_TERMS)
    for desc in column_descriptions.values():
        norm = _normalize_route_text(desc)
        if not norm:
            continue
        if "man power requis" in norm or "manpower requis" in norm:
            terms.update(
                {
                    "man power requisition",
                    "manpower requisition",
                    "mpr",
                    "mpr code",
                    "job code",
                    "requisition id",
                }
            )
        if "applicant id" in norm:
            terms.update({"applicant id", "app id"})
        if "application process" in norm or "application status" in norm:
            terms.update({"application status", "status of application"})
        if "applied for job" in norm or "app date" in norm:
            terms.update({"applied on", "applied date", "application date"})
    return terms


async def _load_mpr_column_metadata(db_manager: DatabaseManager) -> dict[str, Any]:
    now = time.time()
    cached = _mpr_metadata_cache.get("metadata")
    loaded_at = float(_mpr_metadata_cache.get("loaded_at") or 0.0)
    if cached and (now - loaded_at) < _MPR_METADATA_CACHE_TTL_SECONDS:
        return cached

    async with _mpr_metadata_lock:
        cached = _mpr_metadata_cache.get("metadata")
        loaded_at = float(_mpr_metadata_cache.get("loaded_at") or 0.0)
        if cached and (time.time() - loaded_at) < _MPR_METADATA_CACHE_TTL_SECONDS:
            return cached

        sql = """
SELECT
    c.name AS column_name,
    CAST(ep.value AS nvarchar(4000)) AS [description]
FROM HCMS_JobPortal.sys.tables t
INNER JOIN HCMS_JobPortal.sys.schemas s
    ON s.schema_id = t.schema_id
INNER JOIN HCMS_JobPortal.sys.columns c
    ON c.object_id = t.object_id
LEFT JOIN HCMS_JobPortal.sys.extended_properties ep
    ON ep.major_id = c.object_id
   AND ep.minor_id = c.column_id
   AND ep.name = 'MS_Description'
WHERE s.name = 'dbo'
  AND t.name = 'tblRecPositionApplied'
"""
        try:
            rows = await db_manager.execute_raw("pharma", sql)
            descriptions = {
                _safe_str(row.get("column_name")): _safe_str(row.get("description"))
                for row in rows
                if _safe_str(row.get("column_name"))
            }
            metadata = _map_mpr_display_metadata(descriptions)
        except Exception as exc:
            logger.warning("mpr_column_metadata_load_failed", error=str(exc))
            metadata = {
                "display_columns": list(_MPR_DEFAULT_DISPLAY_COLUMNS),
                "column_descriptions": {},
            }

        _mpr_metadata_cache["loaded_at"] = time.time()
        _mpr_metadata_cache["metadata"] = metadata
        return metadata


async def get_mpr_routing_terms(db_manager: DatabaseManager) -> set[str]:
    metadata = await _load_mpr_column_metadata(db_manager)
    col_desc = metadata.get("column_descriptions", {}) or {}
    return _extract_mpr_routing_terms_from_descriptions(col_desc)


def _build_mpr_payload(
    query_text: str,
    match_term: str,
    rows: list[dict[str, Any]],
    *,
    display_columns: Optional[list[str]] = None,
    column_descriptions: Optional[dict[str, str]] = None,
    match_mode: str = "first_name_contains",
    title: str = "MPR Search Results",
    filter_summary: Optional[list[str]] = None,
) -> dict[str, Any]:
    dates = [_coerce_datetime(r.get("AppDate")) for r in rows]
    clean_dates = [d for d in dates if d is not None]
    min_date = min(clean_dates).strftime("%Y-%m-%d") if clean_dates else None
    max_date = max(clean_dates).strftime("%Y-%m-%d") if clean_dates else None

    applicant_ids = {r.get("Appid") for r in rows if r.get("Appid") is not None}
    mpr_codes = {r.get("MPRCode") for r in rows if _safe_str(r.get("MPRCode"))}

    return {
        "result_type": "mpr_list",
        "result": {
            "title": title,
            "query_text": query_text,
            "match_mode": match_mode,
            "match_term": match_term,
            "filters": list(filter_summary or []),
            "summary": {
                "total_rows": len(rows),
                "unique_applicants": len(applicant_ids),
                "unique_mpr_codes": len(mpr_codes),
                "date_from": min_date,
                "date_to": max_date,
            },
            "columns": list(_MPR_COLUMNS),
            "display_columns": list(display_columns or _MPR_DEFAULT_DISPLAY_COLUMNS),
            "column_descriptions": dict(column_descriptions or {}),
            "rows": rows,
        },
    }


def _present_mpr_markdown(payload: dict[str, Any], preview_rows: int = 15) -> str:
    result = payload.get("result", {})
    title = _safe_str(result.get("title"), "MPR Search Results")
    summary = result.get("summary", {})
    rows = result.get("rows", []) or []
    columns = result.get("columns", _MPR_COLUMNS) or list(_MPR_COLUMNS)
    display_columns = result.get("display_columns", _MPR_DEFAULT_DISPLAY_COLUMNS) or list(_MPR_DEFAULT_DISPLAY_COLUMNS)
    match_mode = _safe_str(result.get("match_mode"), "first_name_contains")
    match_term = _safe_str(result.get("match_term"), "")
    filters = result.get("filters", []) or []
    total_rows = summary.get("total_rows", len(rows))
    unique_applicants = summary.get("unique_applicants", 0)
    unique_mpr_codes = summary.get("unique_mpr_codes", 0)
    date_from = summary.get("date_from") or "n/a"
    date_to = summary.get("date_to") or "n/a"
    col_desc = result.get("column_descriptions", {}) or {}

    preview = rows[:preview_rows]
    table = (
        _dict_rows_to_markdown_with_headers(columns, display_columns, preview, max_rows=preview_rows)
        if preview
        else "No rows."
    )
    more_hint = ""
    if total_rows > preview_rows:
        if title.lower().startswith("applicant"):
            more_hint = f"\n\nShowing first {preview_rows} of {total_rows} rows. Ask: `show more applicant rows`."
        else:
            more_hint = f"\n\nShowing first {preview_rows} of {total_rows} rows. Ask: `show more MPR rows for {match_term}`."
    match_line = f"Match mode: `{match_mode}`"
    if match_mode == "first_name_contains" and match_term:
        match_line = f"Match mode: `first_name_contains` (`FirstName LIKE '%{match_term}%`)"
    elif match_term:
        match_line = f"Match mode: `{match_mode}` (`{match_term}`)"
    filter_block = ""
    if filters:
        filter_lines = "\n".join(f"- {f}" for f in filters[:6])
        filter_block = f"\nApplied filters:\n{filter_lines}\n"
    glossary_rows = []
    for col, label in zip(columns, display_columns):
        desc = _safe_str(col_desc.get(col))
        if desc:
            glossary_rows.append(f"- `{label}`: {desc}")
    glossary = ""
    if glossary_rows:
        glossary = "\n\nField notes:\n" + "\n".join(glossary_rows[:4])

    return (
        f"## {title}\n"
        f"{match_line}\n"
        f"{filter_block}\n"
        f"- Total rows: **{total_rows}**\n"
        f"- Unique applicants: **{unique_applicants}**\n"
        f"- Unique MPR codes: **{unique_mpr_codes}**\n"
        f"- Date range: **{date_from}** to **{date_to}**\n\n"
        f"{table}{more_hint}{glossary}"
    )


def _extract_name_for_mpr_query(text: str) -> Optional[str]:
    """
    Extract applicant name from prompts like:
    - "all mprs of Fawad Test"
    - "show mpr of John A Doe"
    """
    msg = (text or "").strip()
    m = re.search(r"(?i)\b(?:all\s+)?mprs?\s+of\s+(.+)$", msg)
    if m:
        return m.group(1).strip(" .,!?:;")
    m = re.search(r"(?i)\bmprs?\s+for\s+(.+)$", msg)
    if m:
        return m.group(1).strip(" .,!?:;")
    m = re.search(r"(?i)\b(?:all\s+)?(?:man\s*power|manpower)\s+requis(?:i|it)tion(?:\s+id)?\s+of\s+(.+)$", msg)
    if m:
        return m.group(1).strip(" .,!?:;")
    m = re.search(r"(?i)\b(?:all\s+)?job\s+code(?:s)?\s+of\s+(.+)$", msg)
    if m:
        return m.group(1).strip(" .,!?:;")
    m = re.search(r"(?i)\b(?:all\s+)?application\s+status\s+for\s+(.+)$", msg)
    if m:
        return m.group(1).strip(" .,!?:;")
    return None


def _coerce_top_n(value: Any, default: int = 100, max_value: int = 500) -> int:
    try:
        parsed = int(value)
    except Exception:
        return default
    if parsed < 1:
        return 1
    return min(parsed, max_value)


def _coerce_iso_date(value: Optional[str]) -> Optional[str]:
    text = _safe_str(value)
    if not text:
        return None
    try:
        return datetime.strptime(text, "%Y-%m-%d").strftime("%Y-%m-%d")
    except Exception:
        return None


def _export_dir() -> str:
    configured = os.getenv("HCMSGENIE_EXPORT_DIR", "").strip() or os.getenv("ATCOGENIE_EXPORT_DIR", "").strip()
    if configured:
        return configured
    project_root = Path(__file__).resolve().parents[3]
    return str(project_root / "AtcoGenie.Server" / "wwwroot" / "exports")


async def _run_recruitment_report(
    *,
    tool_name: str,
    report_fallback: str,
    security_context: SecurityContext,
    db_manager: DatabaseManager,
    user_context: ResolvedUserContext,
    args: dict[str, Any],
) -> str:
    contracts = _load_contracts()
    app_code = _safe_str(contracts.get("application_code"), "HCMSRecruitment")
    tool_contracts = contracts.get("tools") if isinstance(contracts.get("tools"), dict) else {}
    contract = tool_contracts.get(tool_name) if isinstance(tool_contracts.get(tool_name), dict) else None

    if not contract:
        return f"Tool contract for '{tool_name}' is missing in recruitment_sp_contracts.json."

    sp_name = _safe_str(contract.get("sp_name"))
    report_label = _safe_str(contract.get("report_label"), report_fallback)
    form_id = _safe_str(contract.get("form_id"), tool_name.upper())

    denied = _check_access(
        user_context=user_context,
        security_context=security_context,
        app_code=app_code,
        form_id=form_id,
        report_label=report_label,
    )
    if denied:
        return denied

    if sp_name.upper().startswith("TODO_"):
        return (
            f"{report_label} is not fully wired yet. "
            f"Set the stored procedure name for `{tool_name}` in app/context/recruitment_sp_contracts.json."
        )

    sp_args = _normalize_args(contract, args)

    try:
        await progress.emit(f"Running {report_label}...")
        t0 = time.perf_counter()
        result_sets = await db_manager.execute_sp_sync_multi("pharma", sp_name, *sp_args)
        db_ms = round((time.perf_counter() - t0) * 1000, 2)

        selected_cols: list[str] = []
        selected_rows: list[tuple] = []
        total_rows = 0
        for cols, rows in result_sets:
            total_rows += len(rows)
            if rows and not selected_rows:
                selected_cols = cols
                selected_rows = rows

        _last_report_state.clear()
        _last_report_state.update(
            {
                "tool_name": tool_name,
                "report_name": report_label,
                "sp_name": sp_name,
                "args": sp_args,
            }
        )

        logger.info(
            "recruitment_tool_executed",
            user=security_context.user_id,
            tool=tool_name,
            sp_name=sp_name,
            db_ms=db_ms,
            result_sets=len(result_sets),
            total_rows=total_rows,
        )

        if total_rows == 0:
            return f"{report_label}: no records found for the provided filters."

        md = _rows_to_markdown(selected_cols, selected_rows)
        return f"{report_label} completed. Rows: {total_rows}.\n\n{md}"
    except Exception as exc:
        logger.error(
            "recruitment_tool_failed",
            user=security_context.user_id,
            tool=tool_name,
            sp_name=sp_name,
            error=str(exc),
        )
        return f"Error executing {report_label}: {_user_safe_db_error(exc)}"


async def _run_export_csv(
    *,
    report_name: str,
    db_manager: DatabaseManager,
) -> str:
    if not _last_report_state.get("sp_name"):
        return "No report has been executed in this session yet. Run a recruitment report first, then export."

    sp_name = _last_report_state["sp_name"]
    args = _last_report_state.get("args", [])
    cached_name = _last_report_state.get("report_name") or report_name

    export_dir = _export_dir()
    os.makedirs(export_dir, exist_ok=True)

    safe_name = "".join(ch for ch in cached_name if ch.isalnum() or ch in ("_", "-", " ")).strip().replace(" ", "_")
    filename = f"{safe_name}_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}.csv"
    filepath = os.path.join(export_dir, filename)

    try:
        await progress.emit(f"Exporting {cached_name} to CSV...")
        with open(filepath, "w", newline="", encoding="utf-8") as handle:
            writer = None
            written = 0
            async for chunk_cols, chunk_rows in db_manager.execute_sp_stream("pharma", sp_name, *args):
                if writer is None:
                    writer = csv.writer(handle)
                    writer.writerow(chunk_cols)
                writer.writerows(chunk_rows)
                written += len(chunk_rows)

        export_url = f"/exports/{filename}"
        logger.info("recruitment_export_done", sp_name=sp_name, file=filename, rows=written)
        return f"CSV export ready for {cached_name} ({written:,} rows). Download: {export_url}"
    except Exception as exc:
        logger.error("recruitment_export_failed", sp_name=sp_name, error=str(exc))
        return f"Export failed: {_user_safe_db_error(exc)}"


async def _run_search_applicants_sql_fallback(
    *,
    query: str,
    status: Optional[str],
    from_date: Optional[str],
    to_date: Optional[str],
    team_name: Optional[str],
    top_n: int,
    db_manager: DatabaseManager,
) -> str:
    safe_top_n = _coerce_top_n(top_n)
    sql = """
SELECT TOP (?)
    bi.Appid,
    bi.FirstName,
    bi.MiddleName,
    bi.LastName,
    pa.JobCode AS MPRCode,
    pa.AppDate,
    pa.StatusId
FROM HCMS_JobPortal.dbo.tblRecBasicInfo bi
INNER JOIN HCMS_JobPortal.dbo.tblRecPositionApplied pa
    ON pa.AppId = bi.Appid
LEFT JOIN HCMS_JobPortal.dbo.tblManPowerRequisitionDetail mpr
    ON mpr.JobCode = pa.JobCode
WHERE 1 = 1
"""
    args: list[Any] = [safe_top_n]
    active_filters: list[str] = []

    q = _safe_str(query)
    if q:
        like = f"%{q}%"
        sql += """
  AND (
      UPPER(ISNULL(bi.FirstName, '')) LIKE UPPER(?)
      OR UPPER(ISNULL(bi.MiddleName, '')) LIKE UPPER(?)
      OR UPPER(ISNULL(bi.LastName, '')) LIKE UPPER(?)
      OR UPPER(ISNULL(pa.JobCode, '')) LIKE UPPER(?)
      OR UPPER(ISNULL(bi.Email, '')) LIKE UPPER(?)
      OR CAST(bi.Appid AS VARCHAR(30)) LIKE ?
  )
"""
        args.extend([like, like, like, like, like, like])
        active_filters.append(f"query contains '{q}'")

    s = _safe_str(status)
    if s:
        if s.isdigit():
            sql += "  AND pa.StatusId = ?\n"
            args.append(int(s))
            active_filters.append(f"status_id = {s}")
        else:
            like_s = f"%{s}%"
            sql += "  AND (UPPER(ISNULL(pa.AppStatusCode, '')) LIKE UPPER(?) OR CAST(pa.StatusId AS VARCHAR(30)) LIKE ?)\n"
            args.extend([like_s, like_s])
            active_filters.append(f"status contains '{s}'")

    fd = _coerce_iso_date(from_date)
    if fd:
        sql += "  AND pa.AppDate >= CAST(? AS DATE)\n"
        args.append(fd)
        active_filters.append(f"from_date >= {fd}")

    td = _coerce_iso_date(to_date)
    if td:
        sql += "  AND pa.AppDate < DATEADD(DAY, 1, CAST(? AS DATE))\n"
        args.append(td)
        active_filters.append(f"to_date <= {td}")

    team = _safe_str(team_name)
    if team:
        team_like = f"%{team}%"
        sql += """
  AND (
      UPPER(ISNULL(mpr.DepartmentDescription, '')) LIKE UPPER(?)
      OR UPPER(ISNULL(mpr.JobTitle, '')) LIKE UPPER(?)
      OR UPPER(ISNULL(mpr.JobSummary, '')) LIKE UPPER(?)
      OR CAST(ISNULL(mpr.TmId, 0) AS VARCHAR(30)) = ?
  )
"""
        args.extend([team_like, team_like, team_like, team])
        active_filters.append(f"team contains '{team}'")

    sql += "ORDER BY pa.AppDate DESC, bi.Appid DESC\n"

    raw_rows = await db_manager.execute_raw("pharma", sql, *args)
    if not raw_rows:
        return "Applicant Search: no records found for the provided filters."

    normalized_rows = _normalize_mpr_rows(raw_rows)
    metadata = await _load_mpr_column_metadata(db_manager)
    payload = _build_mpr_payload(
        query,
        q,
        normalized_rows,
        display_columns=metadata.get("display_columns"),
        column_descriptions=metadata.get("column_descriptions"),
        match_mode="multi_field_filters",
        title="Applicant Search Results",
        filter_summary=active_filters,
    )
    set_result_payload(payload)
    return _present_mpr_markdown(payload)


def get_agent_tools(
    security_context: SecurityContext,
    db_manager: DatabaseManager,
    user_context: ResolvedUserContext,
) -> list[StructuredTool]:
    async def run_search_applicants(
        query: str,
        status: Optional[str] = None,
        from_date: Optional[str] = None,
        to_date: Optional[str] = None,
        team_name: Optional[str] = None,
        top_n: int = 100,
    ) -> str:
        # Deterministic direct SQL path for "all MPRs of <name>".
        # Uses verified Atco-test schema:
        # - dbo.tblRecBasicInfo (FirstName, MiddleName, LastName, Appid)
        # - dbo.tblRecPositionApplied (AppId, JobCode)
        mpr_name = _extract_name_for_mpr_query(query)
        if mpr_name:
            contracts = _load_contracts()
            app_code = _safe_str(contracts.get("application_code"), "HCMSRecruitment")
            search_contract = (contracts.get("tools") or {}).get("search_applicants", {})
            form_id = _safe_str(search_contract.get("form_id"), "HCMS_REC_SEARCH_APPLICANTS")
            denied = _check_access(
                user_context=user_context,
                security_context=security_context,
                app_code=app_code,
                form_id=form_id,
                report_label="Applicant Search",
            )
            if denied:
                return denied

            sql = """
SELECT DISTINCT
    bi.Appid,
    bi.FirstName,
    bi.MiddleName,
    bi.LastName,
    pa.JobCode AS MPRCode,
    pa.AppDate,
    pa.StatusId
FROM HCMS_JobPortal.dbo.tblRecBasicInfo bi
INNER JOIN HCMS_JobPortal.dbo.tblRecPositionApplied pa
    ON pa.AppId = bi.Appid
WHERE UPPER(LTRIM(RTRIM(ISNULL(bi.FirstName, '')))) LIKE UPPER(?)
ORDER BY pa.AppDate DESC
"""
            try:
                await progress.emit(f"Fetching MPRs for {mpr_name}...")
                # first_name_contains strategy: use first token as match term when full name is provided
                match_term = (mpr_name.split()[0] if mpr_name.split() else mpr_name).strip()
                like = f"%{match_term}%"
                raw_rows = await db_manager.execute_raw("pharma", sql, like)
                if not raw_rows:
                    return f"No MPR records found for '{mpr_name}'."

                normalized_rows = _normalize_mpr_rows(raw_rows)
                metadata = await _load_mpr_column_metadata(db_manager)
                payload = _build_mpr_payload(
                    query,
                    match_term,
                    normalized_rows,
                    display_columns=metadata.get("display_columns"),
                    column_descriptions=metadata.get("column_descriptions"),
                )
                set_result_payload(payload)
                return _present_mpr_markdown(payload)
            except Exception as exc:
                logger.error("search_applicants_mpr_sql_failed", user=security_context.user_id, error=str(exc))
                return f"Error executing MPR lookup: {_user_safe_db_error(exc)}"

        contracts = _load_contracts()
        app_code = _safe_str(contracts.get("application_code"), "HCMSRecruitment")
        search_contract = (contracts.get("tools") or {}).get("search_applicants", {})
        form_id = _safe_str(search_contract.get("form_id"), "HCMS_REC_SEARCH_APPLICANTS")
        denied = _check_access(
            user_context=user_context,
            security_context=security_context,
            app_code=app_code,
            form_id=form_id,
            report_label="Applicant Search",
        )
        if denied:
            return denied
        sp_name = _safe_str(search_contract.get("sp_name"))
        if sp_name.upper().startswith("TODO_"):
            try:
                await progress.emit("Running Applicant Search...")
                return await _run_search_applicants_sql_fallback(
                    query=query,
                    status=status,
                    from_date=from_date,
                    to_date=to_date,
                    team_name=team_name,
                    top_n=top_n,
                    db_manager=db_manager,
                )
            except Exception as exc:
                logger.error("search_applicants_sql_fallback_failed", user=security_context.user_id, error=str(exc))
                return f"Error executing Applicant Search: {_user_safe_db_error(exc)}"

        return await _run_recruitment_report(
            tool_name="search_applicants",
            report_fallback="Applicant Search",
            security_context=security_context,
            db_manager=db_manager,
            user_context=user_context,
            args={
                "query": query,
                "status": status,
                "from_date": from_date,
                "to_date": to_date,
                "team_name": team_name,
                "top_n": top_n,
            },
        )

    async def run_requisition_summary(
        requisition_code: Optional[str] = None,
        department: Optional[str] = None,
        status: Optional[str] = None,
        from_date: Optional[str] = None,
        to_date: Optional[str] = None,
        team_name: Optional[str] = None,
    ) -> str:
        return await _run_recruitment_report(
            tool_name="requisition_summary",
            report_fallback="Requisition Summary",
            security_context=security_context,
            db_manager=db_manager,
            user_context=user_context,
            args={
                "requisition_code": requisition_code,
                "department": department,
                "status": status,
                "from_date": from_date,
                "to_date": to_date,
                "team_name": team_name,
            },
        )

    async def run_interview_pipeline_report(
        requisition_code: Optional[str] = None,
        stage: Optional[str] = None,
        from_date: Optional[str] = None,
        to_date: Optional[str] = None,
        team_name: Optional[str] = None,
    ) -> str:
        return await _run_recruitment_report(
            tool_name="interview_pipeline_report",
            report_fallback="Interview Pipeline Report",
            security_context=security_context,
            db_manager=db_manager,
            user_context=user_context,
            args={
                "requisition_code": requisition_code,
                "stage": stage,
                "from_date": from_date,
                "to_date": to_date,
                "team_name": team_name,
            },
        )

    async def run_shortlist_reject_summary(
        requisition_code: Optional[str] = None,
        from_date: Optional[str] = None,
        to_date: Optional[str] = None,
        team_name: Optional[str] = None,
    ) -> str:
        return await _run_recruitment_report(
            tool_name="shortlist_reject_summary",
            report_fallback="Shortlist vs Reject Summary",
            security_context=security_context,
            db_manager=db_manager,
            user_context=user_context,
            args={
                "requisition_code": requisition_code,
                "from_date": from_date,
                "to_date": to_date,
                "team_name": team_name,
            },
        )

    async def run_export_report_to_csv(report_name: str) -> str:
        return await _run_export_csv(report_name=report_name, db_manager=db_manager)

    return [
        StructuredTool.from_function(
            func=None,
            coroutine=run_search_applicants,
            name="search_applicants",
            description="Search recruitment applicants by keyword/status/date/team.",
            args_schema=SearchApplicantsInput,
        ),
        StructuredTool.from_function(
            func=None,
            coroutine=run_requisition_summary,
            name="requisition_summary",
            description="Summarize requisitions, openings, and hiring demand.",
            args_schema=RequisitionSummaryInput,
        ),
        StructuredTool.from_function(
            func=None,
            coroutine=run_interview_pipeline_report,
            name="interview_pipeline_report",
            description="Report interview pipeline by stage/time/requisition.",
            args_schema=InterviewPipelineInput,
        ),
        StructuredTool.from_function(
            func=None,
            coroutine=run_shortlist_reject_summary,
            name="shortlist_reject_summary",
            description="Summarize shortlist vs reject outcomes for recruitment flow.",
            args_schema=ShortlistRejectInput,
        ),
        StructuredTool.from_function(
            func=None,
            coroutine=run_export_report_to_csv,
            name="export_report_to_csv",
            description="Export the most recently executed recruitment report to CSV when user asks.",
            args_schema=ExportReportInput,
        ),
    ]
