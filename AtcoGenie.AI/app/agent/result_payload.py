from __future__ import annotations

from contextvars import ContextVar
from typing import Any, Optional

_result_payload_var: ContextVar[Optional[dict[str, Any]]] = ContextVar("result_payload", default=None)
_last_result_payload_global: Optional[dict[str, Any]] = None


def reset_result_payload() -> None:
    global _last_result_payload_global
    _result_payload_var.set(None)
    _last_result_payload_global = None


def set_result_payload(payload: dict[str, Any]) -> None:
    global _last_result_payload_global
    _result_payload_var.set(payload)
    _last_result_payload_global = payload


def get_result_payload() -> Optional[dict[str, Any]]:
    payload = _result_payload_var.get()
    return payload if payload is not None else _last_result_payload_global
