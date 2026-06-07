"""
HCMSGenie AI Engine - Chat API Endpoint

Keeps public contract stable while routing requests to recruitment tools.
"""

from __future__ import annotations

import asyncio
import calendar
import json
import re
import time
from datetime import datetime
from typing import Any, AsyncGenerator, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from app.agent import progress as progress_bus
from app.agent.engine import create_agent_executor
from app.agent.result_payload import get_result_payload, reset_result_payload
from app.agent.tools import get_agent_tools, get_mpr_routing_terms
from app.agent.tracer import get_tracer
from app.agent.user_context import resolve_user_context
from app.cache.role_cache import RoleCache
from app.config import get_settings
from app.database.manager import DatabaseManager
from app.logging_config import get_logger
from app.middleware.auth import get_security_context
from app.security.context import SecurityContext

logger = get_logger(__name__)
router = APIRouter(prefix="/api/chat", tags=["chat"])


class ChatRequest(BaseModel):
    message: str
    chat_history: List[Dict[str, str]] = []


def _build_chat_response(reply: str, context: SecurityContext, user_context) -> Dict[str, Any]:
    response: Dict[str, Any] = {
        "reply": reply,
        "user": {
            "display_name": context.display_name,
            "role": user_context.user_role,
            "teams": user_context.team_names,
            "is_admin": user_context.is_admin,
        },
    }
    payload = get_result_payload()
    if payload and payload.get("result_type") and payload.get("result"):
        response["result_type"] = payload["result_type"]
        response["result"] = payload["result"]
    return response


_MONTHS = {
    "jan": 1,
    "january": 1,
    "feb": 2,
    "february": 2,
    "mar": 3,
    "march": 3,
    "apr": 4,
    "april": 4,
    "may": 5,
    "jun": 6,
    "june": 6,
    "jul": 7,
    "july": 7,
    "aug": 8,
    "august": 8,
    "sep": 9,
    "sept": 9,
    "september": 9,
    "oct": 10,
    "october": 10,
    "nov": 11,
    "november": 11,
    "dec": 12,
    "december": 12,
}


def _is_recruitment_query(query: str) -> bool:
    text = (query or "").lower()
    keywords = (
        "applicant",
        "candidate",
        "resume",
        "cv",
        "requisition",
        "vacancy",
        "interview",
        "pipeline",
        "shortlist",
        "reject",
        "hiring",
        "recruitment",
        "mpr",
        "export",
        "csv",
        "download",
        "report",
    )
    return any(k in text for k in keywords)


def _forced_tool_name(query: str) -> Optional[str]:
    text = (query or "").lower()
    if any(k in text for k in ("export", "csv", "download")):
        return "export_report_to_csv"
    if any(k in text for k in ("man power requisition", "manpower requisition", "mpr code", "job code")):
        return "search_applicants"
    if "mpr" in text:
        return "search_applicants"
    if any(k in text for k in ("shortlist", "reject", "selected", "selection")):
        return "shortlist_reject_summary"
    if any(k in text for k in ("interview", "pipeline", "stage")):
        return "interview_pipeline_report"
    if any(k in text for k in ("requisition", "vacancy", "position", "opening")):
        return "requisition_summary"
    if any(k in text for k in ("applicant", "candidate", "resume", "cv")):
        return "search_applicants"
    return None


async def _metadata_forced_tool_name(query: str, db_manager: DatabaseManager) -> Optional[str]:
    text = (query or "").lower()
    text = re.sub(r"\s+", " ", text).strip()
    try:
        mpr_terms = await get_mpr_routing_terms(db_manager)
    except Exception as exc:
        logger.warning("metadata_routing_terms_failed", error=str(exc))
        return None
    if any(term and term in text for term in mpr_terms):
        return "search_applicants"
    return None


def _extract_team_name(query: str) -> Optional[str]:
    m = re.search(r"(?i)\bteam\s+([a-z0-9 _-]+)", query or "")
    if not m:
        return None
    return " ".join(m.group(1).strip(" .,:;!?").split()[:3])


def _extract_requisition_code(query: str) -> Optional[str]:
    m = re.search(r"(?i)\b(req(?:uisition)?[-_ ]?\d+[a-z0-9-]*)\b", query or "")
    if m:
        return m.group(1)
    m = re.search(r"(?i)\brequisition\s+([a-z0-9_-]+)", query or "")
    if m:
        return m.group(1)
    return None


def _parse_period(query: str) -> Optional[tuple[str, str]]:
    text = (query or "").lower()
    month_regex = r"(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:t|tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"

    m = re.search(rf"\b{month_regex}\s*(?:-|to)\s*{month_regex}\s*(20\d{{2}})\b", text)
    if m:
        fm = _MONTHS[m.group(1)]
        tm = _MONTHS[m.group(2)]
        year = int(m.group(3))
        start = datetime(year, fm, 1)
        end_day = calendar.monthrange(year, tm)[1]
        end = datetime(year, tm, end_day)
        return start.strftime("%Y-%m-%d"), end.strftime("%Y-%m-%d")

    m = re.search(r"\bq([1-4])\s*(20\d{2})\b", text)
    if m:
        q = int(m.group(1))
        y = int(m.group(2))
        start_m = {1: 1, 2: 4, 3: 7, 4: 10}[q]
        end_m = start_m + 2
        start = datetime(y, start_m, 1)
        end_day = calendar.monthrange(y, end_m)[1]
        end = datetime(y, end_m, end_day)
        return start.strftime("%Y-%m-%d"), end.strftime("%Y-%m-%d")

    m = re.search(rf"\b(?:month\s+of\s+)?{month_regex}[-\s](20\d{{2}})\b", text)
    if m:
        mon = _MONTHS[m.group(1)]
        year = int(m.group(2))
        start = datetime(year, mon, 1)
        end_day = calendar.monthrange(year, mon)[1]
        end = datetime(year, mon, end_day)
        return start.strftime("%Y-%m-%d"), end.strftime("%Y-%m-%d")

    return None


def _extract_status_value(query: str) -> Optional[str]:
    text = (query or "").lower()
    m = re.search(r"\bstatus\s*(?:is|=)?\s*([a-z0-9_-]+)\b", text)
    if m:
        return m.group(1).strip()
    return None


def _looks_like_tool_template_reply(reply: str) -> bool:
    s = (reply or "").lower()
    markers = (
        "json payload",
        "call the",
        "you can use the",
        "replace <",
        "function call",
        "tool with",
    )
    return any(m in s for m in markers)


async def _run_deterministic_tool_fallback(
    *,
    forced_tool: Optional[str],
    message: str,
    context: SecurityContext,
    db_manager: DatabaseManager,
    user_context,
) -> Optional[str]:
    if not forced_tool:
        return None

    team_name = _extract_team_name(message)
    period = _parse_period(message)
    from_date, to_date = (period if period else (None, None))
    requisition_code = _extract_requisition_code(message)
    status_value = _extract_status_value(message)

    args: dict[str, Any] = {}
    if forced_tool == "search_applicants":
        lower_msg = (message or "").lower()
        broad_list_intent = any(
            token in lower_msg
            for token in (
                "which applicants",
                "all applicants",
                "applicants have applied",
                "applicants applied",
                "list applicants",
            )
        )
        query_value = "" if (broad_list_intent or period or status_value) else message
        args = {
            "query": query_value,
            "status": status_value,
            "from_date": from_date,
            "to_date": to_date,
            "team_name": team_name,
            "top_n": 100,
        }
    elif forced_tool == "requisition_summary":
        args = {
            "requisition_code": requisition_code,
            "department": None,
            "status": None,
            "from_date": from_date,
            "to_date": to_date,
            "team_name": team_name,
        }
    elif forced_tool == "interview_pipeline_report":
        args = {
            "requisition_code": requisition_code,
            "stage": None,
            "from_date": from_date,
            "to_date": to_date,
            "team_name": team_name,
        }
    elif forced_tool == "shortlist_reject_summary":
        args = {
            "requisition_code": requisition_code,
            "from_date": from_date,
            "to_date": to_date,
            "team_name": team_name,
        }
    elif forced_tool == "export_report_to_csv":
        args = {"report_name": "Recruitment Report"}

    tools = get_agent_tools(context, db_manager, user_context)
    tool = next((t for t in tools if getattr(t, "name", "") == forced_tool), None)
    if not tool:
        return None

    logger.warning("deterministic_tool_fallback_start", tool=forced_tool, args=args, user=context.user_id)
    t0 = time.monotonic()
    try:
        result = await tool.ainvoke(args)
        logger.warning(
            "deterministic_tool_fallback_done",
            tool=forced_tool,
            user=context.user_id,
            tool_ms=round((time.monotonic() - t0) * 1000, 2),
        )
    except Exception as exc:
        logger.error("deterministic_tool_fallback_error", tool=forced_tool, user=context.user_id, error=str(exc))
        return None

    return str(result) if result is not None else None


def _get_db_manager(request: Request) -> DatabaseManager:
    if not hasattr(request.app.state, "db_manager"):
        raise HTTPException(status_code=500, detail="Database Manager not initialized.")
    return request.app.state.db_manager


def _get_role_cache(request: Request) -> RoleCache:
    if not hasattr(request.app.state, "role_cache"):
        raise HTTPException(status_code=500, detail="Role Cache not initialized.")
    return request.app.state.role_cache


@router.post("/", response_model=Dict[str, Any])
async def chat(
    req: ChatRequest,
    request: Request,
    context: SecurityContext = Depends(get_security_context),
    db_manager: DatabaseManager = Depends(_get_db_manager),
    role_cache: RoleCache = Depends(_get_role_cache),
) -> Dict[str, Any]:
    reset_result_payload()
    if not req.message.strip():
        raise HTTPException(status_code=400, detail="Message cannot be empty.")

    try:
        user_context = await resolve_user_context(context, db_manager, role_cache)
    except Exception as exc:
        logger.error("user_context_resolution_failed", user=context.user_id, error=str(exc))
        raise HTTPException(status_code=500, detail="Failed to resolve user context.")

    lexical_forced_tool = _forced_tool_name(req.message)
    metadata_forced_tool = await _metadata_forced_tool_name(req.message, db_manager)
    forced_tool = metadata_forced_tool or lexical_forced_tool
    force_tool_mode = _is_recruitment_query(req.message) or bool(metadata_forced_tool)
    settings = get_settings()

    if settings.llm_provider == "ollama" and force_tool_mode and forced_tool:
        deterministic = await _run_deterministic_tool_fallback(
            forced_tool=forced_tool,
            message=req.message,
            context=context,
            db_manager=db_manager,
            user_context=user_context,
        )
        if deterministic:
            logger.info(
                "deterministic_route_hit",
                user=context.user_id,
                forced_tool=forced_tool,
                llm_ms=0,
                tool_ms=None,
                db_ms=None,
            )
            return _build_chat_response(deterministic, context, user_context)

    try:
        agent = create_agent_executor(
            context,
            db_manager,
            user_context,
            enable_dataset_tool=False,
            force_tool_call=force_tool_mode,
            force_tool_name=forced_tool,
        )
    except Exception as exc:
        logger.error("agent_init_failed", user=context.user_id, error=str(exc))
        raise HTTPException(status_code=500, detail="Failed to initialize the Insight Engine.")

    try:
        messages = []
        for msg in req.chat_history:
            role = msg.get("role", "user")
            content = msg.get("content", "")
            if role in ("user", "assistant"):
                messages.append({"role": role, "content": content})
        messages.append({"role": "user", "content": req.message})

        tracer = get_tracer()
        run_config = {}
        langfuse_cb = None
        if tracer:
            from app.agent.tracer import CustomLangfuseCallbackHandler

            session_id = request.headers.get("X-Session-Id", "unknown")
            cb = CustomLangfuseCallbackHandler(
                tracer=tracer,
                user_id=context.user_id,
                session_id=session_id,
                user_prompt=req.message,
                metadata={"role": user_context.user_role, "teams": user_context.team_names},
            )
            langfuse_cb = cb
            run_config["callbacks"] = [cb]

        t_start = time.monotonic()
        result = await agent.ainvoke({"messages": messages}, config=run_config)
        llm_ms = round((time.monotonic() - t_start) * 1000, 2)

        response_messages = result.get("messages", [])
        reply = ""
        for msg in reversed(response_messages):
            if hasattr(msg, "content") and hasattr(msg, "type") and msg.type == "ai":
                raw = msg.content
                if isinstance(raw, list):
                    reply = "\n".join(
                        part.get("text", "")
                        for part in raw
                        if isinstance(part, dict) and part.get("type") == "text"
                    )
                else:
                    reply = raw
                break

        if not reply:
            reply = "I'm sorry, I couldn't generate a response."

        if settings.llm_provider == "ollama" and force_tool_mode and _looks_like_tool_template_reply(reply):
            deterministic = await _run_deterministic_tool_fallback(
                forced_tool=forced_tool,
                message=req.message,
                context=context,
                db_manager=db_manager,
                user_context=user_context,
            )
            if deterministic:
                reply = deterministic
                logger.warning("deterministic_tool_fallback_applied", user=context.user_id, tool=forced_tool)

        total_ms = round((time.monotonic() - t_start) * 1000, 2)
        logger.info(
            "chat_response",
            user=context.user_id,
            forced_tool=forced_tool,
            llm_ms=llm_ms,
            tool_ms=max(total_ms - llm_ms, 0),
            db_ms=None,
            latency_ms=total_ms,
            reply_length=len(reply),
        )

        if langfuse_cb:
            asyncio.create_task(langfuse_cb.flush(reply))

        return _build_chat_response(reply, context, user_context)
    except Exception as exc:
        import traceback

        err_str = traceback.format_exc()
        if "RESOURCE_EXHAUSTED" in err_str or "429" in err_str:
            logger.warning("rate_limited", user=context.user_id, error=err_str[:200])
            return _build_chat_response(
                "I'm temporarily rate-limited by the AI provider. Please wait 30-60 seconds and try again.",
                context,
                user_context,
            )
        logger.error("agent_execution_failed", user=context.user_id, error=err_str, exc_info=True)
        raise HTTPException(status_code=500, detail=f"Insight Engine Error: {err_str}")


@router.post("/stream")
async def chat_stream(
    req: ChatRequest,
    request: Request,
    context: SecurityContext = Depends(get_security_context),
    db_manager: DatabaseManager = Depends(_get_db_manager),
    role_cache: RoleCache = Depends(_get_role_cache),
):
    reset_result_payload()
    if not req.message.strip():
        raise HTTPException(status_code=400, detail="Message cannot be empty.")

    try:
        user_context = await resolve_user_context(context, db_manager, role_cache)
        lexical_forced_tool = _forced_tool_name(req.message)
        metadata_forced_tool = await _metadata_forced_tool_name(req.message, db_manager)
        forced_tool = metadata_forced_tool or lexical_forced_tool
        force_tool_mode = _is_recruitment_query(req.message) or bool(metadata_forced_tool)
        settings = get_settings()
        if settings.llm_provider == "ollama" and force_tool_mode and forced_tool:
            deterministic = await _run_deterministic_tool_fallback(
                forced_tool=forced_tool,
                message=req.message,
                context=context,
                db_manager=db_manager,
                user_context=user_context,
            )
            if deterministic:
                async def deterministic_stream() -> AsyncGenerator[str, None]:
                    meta = {
                        "type": "meta",
                        "user": {
                            "display_name": context.display_name,
                            "role": user_context.user_role,
                            "teams": user_context.team_names,
                            "is_admin": user_context.is_admin,
                        },
                    }
                    payload = get_result_payload()
                    done_payload: Dict[str, Any] = {"type": "done", "reply": deterministic, "user": meta["user"]}
                    if payload and payload.get("result_type") and payload.get("result"):
                        done_payload["result_type"] = payload["result_type"]
                        done_payload["result"] = payload["result"]
                    yield f"data: {json.dumps(meta)}\n\n"
                    yield f"data: {json.dumps({'type': 'stream_end'})}\n\n"
                    yield f"data: {json.dumps(done_payload)}\n\n"

                return StreamingResponse(
                    deterministic_stream(),
                    media_type="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
                )
        agent = create_agent_executor(
            context,
            db_manager,
            user_context,
            enable_dataset_tool=False,
            force_tool_call=force_tool_mode,
            force_tool_name=forced_tool,
        )
    except Exception:
        raise HTTPException(status_code=500, detail="Failed to initialize the Insight Engine.")

    q: asyncio.Queue = asyncio.Queue()
    progress_bus.set_queue(q)

    async def run_agent():
        try:
            messages = []
            for msg in req.chat_history:
                role = msg.get("role", "user")
                content = msg.get("content", "")
                if role in ("user", "assistant"):
                    messages.append({"role": role, "content": content})
            messages.append({"role": "user", "content": req.message})

            tracer = get_tracer()
            run_config = {}
            langfuse_cb = None
            if tracer:
                from app.agent.tracer import CustomLangfuseCallbackHandler

                session_id = request.headers.get("X-Session-Id", "unknown")
                cb = CustomLangfuseCallbackHandler(
                    tracer=tracer,
                    user_id=context.user_id,
                    session_id=session_id,
                    user_prompt=req.message,
                    metadata={"role": user_context.user_role, "teams": user_context.team_names},
                )
                langfuse_cb = cb
                run_config["callbacks"] = [cb]

            meta = {
                "type": "meta",
                "user": {
                    "display_name": context.display_name,
                    "role": user_context.user_role,
                    "teams": user_context.team_names,
                    "is_admin": user_context.is_admin,
                },
            }
            await q.put(meta)

            full_reply: list[str] = []
            token_buffer: list[str] = []
            batch_chars = 50

            async for event in agent.astream_events({"messages": messages}, config=run_config, version="v2"):
                kind = event.get("event", "")

                if kind == "on_chat_model_stream":
                    chunk = event.get("data", {}).get("chunk")
                    if chunk is None:
                        continue
                    raw = chunk.content if hasattr(chunk, "content") else ""
                    if isinstance(raw, list):
                        text = "".join(
                            p.get("text", "")
                            for p in raw
                            if isinstance(p, dict) and p.get("type") == "text"
                        )
                    else:
                        text = str(raw) if raw else ""
                    if not text:
                        continue

                    full_reply.append(text)
                    token_buffer.append(text)

                    if sum(len(t) for t in token_buffer) >= batch_chars:
                        token_buffer.clear()
                        await q.put({"type": "partial_done", "reply": "".join(full_reply), "user": meta["user"]})

                elif kind == "on_tool_start":
                    tool_name = event.get("name", "")
                    await q.put({"type": "status", "message": f"Running {tool_name}..."})

            if token_buffer:
                await q.put({"type": "partial_done", "reply": "".join(full_reply), "user": meta["user"]})

            reply = "".join(full_reply)
            settings = get_settings()
            if settings.llm_provider == "ollama" and force_tool_mode and _looks_like_tool_template_reply(reply):
                deterministic = await _run_deterministic_tool_fallback(
                    forced_tool=forced_tool,
                    message=req.message,
                    context=context,
                    db_manager=db_manager,
                    user_context=user_context,
                )
                if deterministic:
                    reply = deterministic
                    logger.warning("deterministic_tool_fallback_applied_stream", user=context.user_id, tool=forced_tool)
            if langfuse_cb:
                asyncio.create_task(langfuse_cb.flush(reply))
            done_event: Dict[str, Any] = {"type": "done", "reply": reply, "user": meta["user"]}
            payload = get_result_payload()
            if payload and payload.get("result_type") and payload.get("result"):
                done_event["result_type"] = payload["result_type"]
                done_event["result"] = payload["result"]
            await q.put(done_event)

        except asyncio.CancelledError:
            await q.put({"type": "cancelled"})
        except Exception as exc:
            err = str(exc)
            if "RESOURCE_EXHAUSTED" in err or "429" in err:
                err = "I'm temporarily rate-limited. Please wait 30-60 seconds and try again."
            await q.put({"type": "error", "reply": err[:200]})

    async def event_generator() -> AsyncGenerator[str, None]:
        _task = asyncio.create_task(run_agent())
        yield f"data: {json.dumps({'type': 'status', 'message': 'Thinking...'})}\n\n"

        keepalive_counter = 0
        while True:
            try:
                item = await asyncio.wait_for(q.get(), timeout=0.1)
            except asyncio.TimeoutError:
                keepalive_counter += 1
                if keepalive_counter >= 150:
                    keepalive_counter = 0
                    yield ": keepalive\n\n"
                continue

            if isinstance(item, str):
                yield f"data: {json.dumps({'type': 'status', 'message': item})}\n\n"
                continue

            event_type = item.get("type")
            if event_type == "partial_done":
                msg = {"type": "done", "reply": item.get("reply"), "user": item.get("user")}
                yield f"data: {json.dumps(msg)}\n\n"
            elif event_type == "done":
                yield f"data: {json.dumps({'type': 'stream_end'})}\n\n"
                yield f"data: {json.dumps(item)}\n\n"
                break
            else:
                yield f"data: {json.dumps(item)}\n\n"
                if event_type in ("error", "cancelled"):
                    break

        progress_bus.set_queue(asyncio.Queue())

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
