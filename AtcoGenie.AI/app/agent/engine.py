"""
HCMSGenie AI Engine - LangChain Agent

Builds a recruitment-focused tool-calling agent while keeping external API contracts stable.
"""

from __future__ import annotations

from typing import Any

from langchain.agents import create_agent
from langchain_google_genai import ChatGoogleGenerativeAI

from app.agent.sp_context import build_router_context
from app.agent.tools import get_agent_tools
from app.agent.user_context import ResolvedUserContext
from app.config import get_settings
from app.database.manager import DatabaseManager
from app.logging_config import get_logger
from app.security.context import SecurityContext

logger = get_logger(__name__)

SYSTEM_PROMPT = """You are HCMSGenie, an AI assistant for HCMS Recruitment analytics.

Primary responsibilities:
- Use recruitment tools to answer questions about applicants, requisitions, interview pipeline, and shortlist/reject outcomes.
- Do not invent data. If no records are returned, say so clearly.
- Keep answers concise and business-friendly.

Tool-calling rules:
- For recruitment data questions, call the appropriate tool before answering.
- Never return a JSON/function template to the user; execute tools directly.
- Use `export_report_to_csv` only when the user explicitly asks to export/download.
- If a tool returns ACCESS DENIED or wiring/config errors, return that message directly without rewriting it.

User Context
- Name: {display_name}
- Role: {user_role}
- Teams: {team_names}
{admin_note}
"""


def build_system_prompt(
    security_context: SecurityContext,
    user_context: ResolvedUserContext,
) -> str:
    admin_note = ""
    if user_context.is_admin:
        admin_note = "- Admin override is active for cross-team recruitment access."

    team_names = ", ".join(user_context.team_names) if user_context.team_names else "No teams resolved"
    prompt = SYSTEM_PROMPT.format(
        display_name=security_context.display_name,
        user_role=user_context.user_role,
        team_names=team_names,
        admin_note=admin_note,
    )

    settings = get_settings()
    router_context = build_router_context()
    if router_context and settings.llm_provider != "ollama":
        prompt = f"{prompt}\n\n---\n\n{router_context}"
    return prompt


def get_llm(force_tool_call: bool = False, force_tool_name: str | None = None):
    settings = get_settings()
    if settings.llm_provider == "google":
        return ChatGoogleGenerativeAI(
            model=settings.google_model,
            google_api_key=settings.google_api_key,
            temperature=0,
            max_retries=2,
            max_output_tokens=4096,
            model_kwargs={"thinking": {"thinking_budget": 0}},
        )

    if settings.llm_provider == "ollama":
        try:
            from langchain_openai import ChatOpenAI
        except ImportError as exc:
            raise ImportError(
                "langchain_openai is required when llm_provider is 'ollama'. Install with: pip install langchain-openai"
            ) from exc

        model_kwargs = {}
        if force_tool_call:
            if force_tool_name:
                model_kwargs["tool_choice"] = {"type": "function", "function": {"name": force_tool_name}}
            else:
                model_kwargs["tool_choice"] = "required"
            model_kwargs["parallel_tool_calls"] = False

        return ChatOpenAI(
            model=settings.ollama_model,
            api_key=settings.ollama_api_key or "ollama",
            base_url=settings.ollama_base_url,
            temperature=0,
            timeout=settings.ollama_timeout_seconds,
            model_kwargs=model_kwargs,
            extra_body={
                "options": {
                    "num_ctx": settings.ollama_num_ctx,
                    "num_predict": settings.ollama_num_predict,
                }
            },
        )

    try:
        from langchain_openai import ChatOpenAI
    except ImportError as exc:
        raise ImportError(
            "langchain_openai is required when llm_provider is 'openai'. Install with: pip install langchain-openai"
        ) from exc

    return ChatOpenAI(
        model=settings.openai_model,
        api_key=settings.openai_api_key,
        temperature=0,
    )


_agent_cache: dict[tuple, Any] = {}
_AGENT_CACHE_MAX = 64


def create_agent_executor(
    security_context: SecurityContext,
    db_manager: DatabaseManager,
    user_context: ResolvedUserContext,
    enable_dataset_tool: bool = False,
    force_tool_call: bool = False,
    force_tool_name: str | None = None,
):
    cache_key = (
        security_context.user_id,
        user_context.user_role,
        user_context.team_ids_csv,
        user_context.is_admin,
        force_tool_call,
        force_tool_name,
    )

    if cache_key in _agent_cache:
        logger.debug("agent_cache_hit", user=security_context.user_id)
        return _agent_cache[cache_key]

    llm = get_llm(force_tool_call=force_tool_call, force_tool_name=force_tool_name)
    tools = get_agent_tools(security_context, db_manager, user_context)

    logger.info(
        "agent_tools_selected",
        user=security_context.user_id,
        force_tool_call=force_tool_call,
        force_tool_name=force_tool_name,
        tool_names=[getattr(t, "name", type(t).__name__) for t in tools],
    )

    system_prompt = build_system_prompt(security_context, user_context)
    agent = create_agent(model=llm, tools=tools, system_prompt=system_prompt)

    if len(_agent_cache) >= _AGENT_CACHE_MAX:
        oldest_key = next(iter(_agent_cache))
        del _agent_cache[oldest_key]
        logger.info("agent_cache_evicted", evicted_user=oldest_key[0])

    _agent_cache[cache_key] = agent
    return agent
