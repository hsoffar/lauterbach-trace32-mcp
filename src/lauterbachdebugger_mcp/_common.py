"""Helpers shared by the core server and the embedded-debugging tools.

Kept free of MCP/server imports so any tool module can use them without
creating an import cycle with ``server.py``.
"""

from __future__ import annotations

from typing import Any

STATE_NAMES = {0: "stopped", 1: "running", 2: "halted", 3: "background_running"}


def to_int(value: Any) -> int:
    """Convert a TRACE32 function result to int.

    pyrcl already decodes hex/decimal results to ``int``; strings such as
    ``"0x1000"`` or ``"42."`` (PRACTICE decimal notation) are handled too.
    """
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    text = str(value).strip()
    text = text.removesuffix(".")
    return int(text, 0)


def decode_state(raw_state: Any) -> int:
    """Normalise ``Debugger.get_state()`` output to an int."""
    if isinstance(raw_state, (bytes, bytearray)):
        return int.from_bytes(raw_state, "little")
    if raw_state is None:
        return 0
    return int(raw_state)


def fnc_safe(dbg: Any, expr: str, default: Any = None) -> Any:
    """Evaluate a PRACTICE function, returning *default* on any failure."""
    try:
        return dbg.fnc(expr)
    except Exception:  # noqa: BLE001 - graceful degradation is the point
        return default


def resolve_symbol_at(dbg: Any, addr: str) -> dict[str, Any]:
    """Resolve function/source info at an address. Graceful on failure."""
    info: dict[str, Any] = {}
    for key, expr in (
        ("function", "sYmbol.FUNCTION(D:{addr})"),
        ("source_file", "sYmbol.SOURCEFILE(D:{addr})"),
        ("source_line", "sYmbol.SOURCELINE(D:{addr})"),
    ):
        info[key] = fnc_safe(dbg, expr.format(addr=addr))
    return info


def get_brief_context(dbg: Any) -> dict[str, Any]:
    """Read PC and resolve symbol info. Returns partial data on failure."""
    ctx: dict[str, Any] = {}
    try:
        ctx["pc"] = hex(to_int(dbg.fnc("Register(PC)")))
    except Exception:  # noqa: BLE001
        ctx["pc"] = None
    if ctx["pc"] is not None:
        ctx.update(resolve_symbol_at(dbg, ctx["pc"]))
    else:
        ctx.update(function=None, source_file=None, source_line=None)
    return ctx
