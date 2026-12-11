"""Embedded-debugging tools: program loading, flash, trace, RTOS awareness,
fault analysis, multi-core, advanced breakpoints, variable inspection,
coverage, profiling and target output capture.

Tools are registered in ``REGISTRY`` with the ``@tool`` decorator and are
dispatched by ``server.call_tool`` through :func:`dispatch`.  Handlers take
``(dbg, args, config)`` and return a JSON-serialisable value (or an
awaitable of one).  Exceptions propagate to the server, which turns them
into structured MCP errors.

Many TRACE32 features (trace, task lists, coverage, profiling, flash
declarations) are only exposed as *windows*.  :func:`window_text` reads a
window's printed content over the Remote API (``T32_GetWindowContent``), so
no shared filesystem between this server and TRACE32 is needed.
"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mcp import types

from ._common import (
    decode_state,
    fnc_safe,
    get_brief_context,
    resolve_symbol_at,
    to_int,
)


class T32ToolError(Exception):
    """A tool-level failure with a message meant for the LLM."""


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------
Handler = Callable[[Any, dict[str, Any], dict[str, Any]], Any]


@dataclass(frozen=True)
class ToolSpec:
    tool: types.Tool
    handler: Handler
    needs_connection: bool = True


REGISTRY: dict[str, ToolSpec] = {}


def tool(
    name: str,
    description: str,
    properties: dict[str, Any] | None = None,
    required: tuple[str, ...] = (),
    *,
    needs_connection: bool = True,
    read_only: bool = False,
    destructive: bool = False,
) -> Callable[[Handler], Handler]:
    """Register a handler as an MCP tool."""

    def deco(fn: Handler) -> Handler:
        schema: dict[str, Any] = {"type": "object", "properties": properties or {}}
        if required:
            schema["required"] = list(required)
        REGISTRY[name] = ToolSpec(
            tool=types.Tool(
                name=name,
                description=description,
                inputSchema=schema,
                annotations=types.ToolAnnotations(
                    readOnlyHint=read_only,
                    destructiveHint=destructive,
                ),
            ),
            handler=fn,
            needs_connection=needs_connection,
        )
        return fn

    return deco


def tools() -> list[types.Tool]:
    return [spec.tool for spec in REGISTRY.values()]


async def dispatch(
    name: str,
    arguments: dict[str, Any],
    get_dbg: Callable[[], Any],
    config: dict[str, Any],
) -> Any:
    spec = REGISTRY[name]
    dbg = get_dbg() if spec.needs_connection else None
    result = spec.handler(dbg, arguments, config)
    if inspect.isawaitable(result):
        result = await result
    return result


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
WINDOW_CHUNK = 16384
WINDOW_MAX_BYTES = 512 * 1024
PRINT_FORMATS = ("ASCII", "CSV", "XML")


def window_text(
    dbg: Any,
    command: str,
    *,
    fmt: str = "ASCII",
    max_bytes: int = WINDOW_MAX_BYTES,
) -> tuple[str, bool]:
    """Return the printed content of a TRACE32 window and a truncation flag.

    Uses pyrcl's ``_get_window_content`` (T32_GetWindowContent), paging
    through the window in ``WINDOW_CHUNK`` byte pieces.
    """
    getter = getattr(dbg, "_get_window_content", None)
    if getter is None:
        raise T32ToolError(
            "Installed pyrcl does not support window capture "
            "(T32_GetWindowContent); upgrade lauterbach-trace32-rcl."
        )
    chunks: list[bytes] = []
    offset = 0
    truncated = False
    while True:
        res = getter(command, WINDOW_CHUNK, offset, fmt)
        data = res[1] if isinstance(res, tuple) else res
        if isinstance(data, str):
            data = data.encode()
        data = bytes(data or b"")
        if not data:
            break
        chunks.append(data)
        offset += len(data)
        # pyrcl caps a full chunk at requested-1 bytes
        if len(data) < WINDOW_CHUNK - 1:
            break
        if offset + WINDOW_CHUNK - 1 > max_bytes:
            truncated = True
            break
    text = b"".join(chunks).rstrip(b"\x00").decode("utf-8", errors="replace")
    return text.replace("\r\n", "\n"), truncated


def shape_lines(text: str, max_lines: int, tail: bool = False) -> dict[str, Any]:
    """Trim window text to *max_lines* (head or tail) for token economy."""
    lines = text.rstrip().splitlines()
    total = len(lines)
    max_lines = max(1, int(max_lines))
    truncated = total > max_lines
    if truncated:
        lines = lines[-max_lines:] if tail else lines[:max_lines]
    return {"text": "\n".join(lines), "lines": total, "truncated": truncated}


def capture(
    dbg: Any, command: str, max_lines: int = 200, tail: bool = False,
    fmt: str = "ASCII",
) -> dict[str, Any]:
    text, byte_truncated = window_text(dbg, command, fmt=fmt)
    shaped = shape_lines(text, max_lines, tail)
    if byte_truncated:
        shaped["truncated"] = True
    return {"window": command, **shaped}


def _quote_path(path: str) -> str:
    path = str(path).strip()
    if not path:
        raise T32ToolError("A file path is required.")
    if '"' in path or "\n" in path:
        raise T32ToolError("File paths must not contain double quotes or newlines.")
    return f'"{path}"'


def _single_line(value: str, what: str) -> str:
    value = str(value).strip()
    if "\n" in value or "\r" in value:
        raise T32ToolError(f"{what} must be a single line.")
    return value


def _paren(expr: str) -> str:
    expr = _single_line(expr, "Expression")
    return expr if expr.startswith("(") and expr.endswith(")") else f"({expr})"


def _with_class(address: str, default_class: str = "D") -> str:
    address = str(address).strip()
    return address if ":" in address else f"{default_class}:{address}"


def _message(dbg: Any) -> str | None:
    try:
        return dbg.get_message().text or None
    except Exception:  # noqa: BLE001
        return None


LOAD_COMMANDS = {
    "elf": "Data.LOAD.Elf",
    "auto": "Data.LOAD.auto",
    "binary": "Data.LOAD.Binary",
    "intelhex": "Data.LOAD.IntelHex",
    "srecord": "Data.LOAD.S3record",
}


def _load_command(args: dict[str, Any], extra: str = "") -> str:
    fmt = args.get("format", "elf")
    if fmt not in LOAD_COMMANDS:
        raise T32ToolError(f"Unknown format '{fmt}'. Use one of {sorted(LOAD_COMMANDS)}.")
    cmd = f"{LOAD_COMMANDS[fmt]} {_quote_path(args['file'])}"
    if fmt == "binary":
        if not args.get("address"):
            raise T32ToolError("format='binary' requires 'address' (load address).")
        cmd += f" {_single_line(args['address'], 'address')}"
    options = args.get("options")
    if options:
        cmd += f" {_single_line(options, 'options')}"
    if extra:
        cmd += f" {extra}"
    return cmd


_FILE_PROPS = {
    "file": {
        "type": "string",
        "description": "Path to the image as seen by the TRACE32 host.",
    },
    "format": {
        "type": "string",
        "enum": sorted(LOAD_COMMANDS),
        "default": "elf",
        "description": "Image format. Default: elf.",
    },
    "address": {
        "type": "string",
        "description": "Load address (required for format=binary).",
    },
    "options": {
        "type": "string",
        "description": "Extra Data.LOAD options, e.g. '/NoClear /RelPATH'.",
    },
}

_MAX_LINES = {
    "type": "integer",
    "default": 200,
    "description": "Maximum lines of window text to return.",
}


# ---------------------------------------------------------------------------
# Generic window capture
# ---------------------------------------------------------------------------
@tool(
    "read_window",
    "Capture the text of any TRACE32 window over the Remote API, e.g. "
    "'Register.view', 'Frame.view /Locals /Caller', 'Var.View %Open s', "
    "'TASK.TaskList', 'MMU.List.PageTable'. Use when no dedicated tool exists.",
    {
        "command": {"type": "string", "description": "Window command, e.g. 'Frame.view /Locals'."},
        "max_lines": _MAX_LINES,
        "tail": {"type": "boolean", "default": False,
                 "description": "Return the last lines instead of the first."},
        "format": {"type": "string", "enum": list(PRINT_FORMATS), "default": "ASCII"},
    },
    ("command",),
    read_only=True,
)
def read_window(dbg: Any, args: dict[str, Any], _cfg: dict[str, Any]) -> Any:
    command = _single_line(args["command"], "command")
    fmt = args.get("format", "ASCII")
    if fmt not in PRINT_FORMATS:
        raise T32ToolError(f"format must be one of {PRINT_FORMATS}.")
    return capture(dbg, command, int(args.get("max_lines", 200)),
                   bool(args.get("tail", False)), fmt)


# ---------------------------------------------------------------------------
# Program loading
# ---------------------------------------------------------------------------
@tool(
    "load_program",
    "Load a program image (ELF etc.) into target RAM and symbols. "
    "mode=load: code+symbols (sets PC to entry). mode=symbols: symbols only "
    "(/NoCODE, use when code is already in flash). mode=verify: compare "
    "target memory against the file (/ComPare) without writing.",
    {
        **_FILE_PROPS,
        "mode": {"type": "string", "enum": ["load", "symbols", "verify"],
                 "default": "load"},
    },
    ("file",),
)
def load_program(dbg: Any, args: dict[str, Any], _cfg: dict[str, Any]) -> Any:
    mode = args.get("mode", "load")
    extra = {"load": "", "symbols": "/NoCODE", "verify": "/ComPare"}.get(mode)
    if extra is None:
        raise T32ToolError("mode must be load, symbols or verify.")
    cmd = _load_command(args, extra)
    if mode == "verify":
        try:
            dbg.cmd(cmd)
        except Exception as exc:  # noqa: BLE001 - mismatch is reported as data
            return {"file": args["file"], "match": False, "command": cmd,
                    "message": _message(dbg) or str(exc)}
        return {"file": args["file"], "match": True, "command": cmd}
    dbg.cmd(cmd)
    result: dict[str, Any] = {"file": args["file"], "mode": mode, "loaded": True,
                              "command": cmd}
    if mode == "load":
        result["entry"] = get_brief_context(dbg)
    return result


# ---------------------------------------------------------------------------
# Flash
# ---------------------------------------------------------------------------
@tool(
    "flash_info",
    "List declared flash sectors and their state (FLASH.List). Empty output "
    "means no flash is declared: run the board's flash setup script first.",
    {"max_lines": _MAX_LINES},
    read_only=True,
)
def flash_info(dbg: Any, args: dict[str, Any], _cfg: dict[str, Any]) -> Any:
    return capture(dbg, "FLASH.List", int(args.get("max_lines", 200)))


@tool(
    "flash_program",
    "Program an image into on-chip/external flash using FLASH.ReProgram "
    "(only changed sectors are written), then optionally verify. Requires "
    "flash to be declared (see flash_info). DESTRUCTIVE: overwrites flash.",
    {
        **_FILE_PROPS,
        "erase_unused": {"type": "boolean", "default": True,
                         "description": "Erase declared sectors not covered by the image (/Erase)."},
        "verify": {"type": "boolean", "default": True,
                   "description": "Compare flash with the file afterwards."},
    },
    ("file",),
    destructive=True,
)
def flash_program(dbg: Any, args: dict[str, Any], _cfg: dict[str, Any]) -> Any:
    load_cmd = _load_command(args)
    start = "FLASH.ReProgram ALL /Erase" if args.get("erase_unused", True) else "FLASH.ReProgram ALL"
    dbg.cmd(start)
    try:
        dbg.cmd(load_cmd)
        dbg.cmd("FLASH.ReProgram OFF")
    except Exception as exc:
        raise T32ToolError(
            f"Flash programming failed: {exc}. TRACE32 may still be in "
            "FLASH.ReProgram mode; check flash_info, then run "
            "'FLASH.ReProgram OFF' or retry. "
            f"T32 message: {_message(dbg)}"
        ) from exc
    result: dict[str, Any] = {"file": args["file"], "programmed": True,
                              "commands": [start, load_cmd, "FLASH.ReProgram OFF"]}
    if args.get("verify", True):
        verify_cmd = _load_command(args, "/ComPare")
        try:
            dbg.cmd(verify_cmd)
            result["verified"] = True
        except Exception as exc:  # noqa: BLE001
            result["verified"] = False
            result["verify_message"] = _message(dbg) or str(exc)
    return result


@tool(
    "flash_erase",
    "Erase flash (FLASH.Erase). DESTRUCTIVE. range: 'ALL' or an address "
    "range like '0x08000000--0x0800FFFF'.",
    {"range": {"type": "string", "default": "ALL"}},
    destructive=True,
)
def flash_erase(dbg: Any, args: dict[str, Any], _cfg: dict[str, Any]) -> Any:
    rng = _single_line(args.get("range") or "ALL", "range")
    dbg.cmd(f"FLASH.Erase {rng}")
    return {"erased": rng}


# ---------------------------------------------------------------------------
# Trace
# ---------------------------------------------------------------------------
TRACE_ACTIONS = {"status": None, "init": "Trace.Init", "arm": "Trace.Arm",
                 "off": "Trace.OFF"}


@tool(
    "trace_control",
    "Configure and control the trace recorder. method selects the trace "
    "source (e.g. Onchip, Analyzer, CAnalyzer, ART, LOGGER). action: "
    "init (clear buffer), arm (start recording on next Go), off, status.",
    {
        "action": {"type": "string", "enum": list(TRACE_ACTIONS), "default": "status"},
        "method": {"type": "string", "description": "Trace.METHOD to select first (optional)."},
    },
)
def trace_control(dbg: Any, args: dict[str, Any], _cfg: dict[str, Any]) -> Any:
    action = args.get("action", "status")
    if action not in TRACE_ACTIONS:
        raise T32ToolError(f"action must be one of {list(TRACE_ACTIONS)}.")
    done: list[str] = []
    method = args.get("method")
    if method:
        cmd = f"Trace.METHOD {_single_line(method, 'method')}"
        dbg.cmd(cmd)
        done.append(cmd)
    cmd = TRACE_ACTIONS[action]
    if cmd:
        dbg.cmd(cmd)
        done.append(cmd)
    return {
        "action": action,
        "commands": done,
        "records": fnc_safe(dbg, "Trace.RECORDS()"),
        "size": fnc_safe(dbg, "Trace.SIZE()"),
    }


@tool(
    "trace_list",
    "List recorded trace (program flow, with source and symbols). Returns "
    "the most recent records. Halt the target first.",
    {
        "records": {"type": "integer", "default": 100,
                    "description": "Number of most recent records."},
        "items": {"type": "string",
                  "description": "Trace.List columns, e.g. 'TIme.Back DEFault'."},
        "range": {"type": "string",
                  "description": "Explicit record range, e.g. '(-500.)--(-1.)'. Overrides records."},
        "max_lines": _MAX_LINES,
    },
    read_only=True,
)
def trace_list(dbg: Any, args: dict[str, Any], _cfg: dict[str, Any]) -> Any:
    records = max(1, int(args.get("records", 100)))
    rng = args.get("range")
    if not rng:
        first = fnc_safe(dbg, "Trace.FIRST()")
        last = fnc_safe(dbg, "Trace.LAST()")
        try:
            first_i, last_i = to_int(first), to_int(last)
            rng = f"({max(first_i, last_i - records + 1)}.)--({last_i}.)"
        except (TypeError, ValueError):
            rng = None  # fall back to tail of full listing
    parts = ["Trace.List"]
    if rng:
        parts.append(_single_line(rng, "range"))
    if args.get("items"):
        parts.append(_single_line(args["items"], "items"))
    result = capture(dbg, " ".join(parts), int(args.get("max_lines", 200)), tail=True)
    result["records_fnc"] = fnc_safe(dbg, "Trace.RECORDS()")
    return result


TRACE_VIEWS = {
    "functions": "Trace.STATistic.Func",
    "calltree": "Trace.STATistic.TREE",
    "nesting": "Trace.ListNesting",
}


@tool(
    "trace_analyze",
    "Analyse recorded trace: functions = per-function runtime statistics, "
    "calltree = call tree with timing, nesting = function entry/exit list.",
    {
        "view": {"type": "string", "enum": list(TRACE_VIEWS), "default": "functions"},
        "max_lines": _MAX_LINES,
    },
    read_only=True,
)
def trace_analyze(dbg: Any, args: dict[str, Any], _cfg: dict[str, Any]) -> Any:
    view = args.get("view", "functions")
    if view not in TRACE_VIEWS:
        raise T32ToolError(f"view must be one of {list(TRACE_VIEWS)}.")
    return capture(dbg, TRACE_VIEWS[view], int(args.get("max_lines", 200)))


# ---------------------------------------------------------------------------
# RTOS awareness
# ---------------------------------------------------------------------------
def scan_rtos_configs(t32_dir: str, name_filter: str | None = None) -> list[dict[str, str]]:
    """Find OS-awareness configs under <t32>/demo/<arch>/kernel/<rtos>/*.t32."""
    root = Path(t32_dir).expanduser()
    demo = root / "demo"
    if not demo.is_dir():
        return []
    found: list[dict[str, str]] = []
    for cfg in sorted(demo.glob("*/kernel/*/*.t32")):
        rtos = cfg.parent.name
        arch = cfg.parent.parent.parent.name
        if name_filter and name_filter.lower() not in rtos.lower():
            continue
        rel = cfg.relative_to(root).as_posix()
        found.append({"rtos": rtos, "arch": arch, "file": cfg.name,
                      "path": f"~~/{rel}"})
    return found


@tool(
    "list_rtos_awareness",
    "List OS-awareness configs (.t32) shipped with TRACE32 "
    "(demo/<arch>/kernel/<rtos>/). Works without a target connection.",
    {"filter": {"type": "string", "description": "Substring of the RTOS name, e.g. 'freertos'."}},
    needs_connection=False,
    read_only=True,
)
def list_rtos_awareness(_dbg: Any, args: dict[str, Any], cfg: dict[str, Any]) -> Any:
    items = scan_rtos_configs(cfg.get("t32_dir", "~/t32"), args.get("filter"))
    return {"configs": items[:200], "total": len(items)}


@tool(
    "load_rtos_awareness",
    "Enable RTOS awareness (TASK.CONFIG) so tasks/threads become visible. "
    "Give rtos (e.g. 'freertos', 'zephyr') and arch (e.g. 'arm', 'arm64', "
    "'riscv'), or an explicit config path. Load symbols first.",
    {
        "rtos": {"type": "string"},
        "arch": {"type": "string", "description": "Demo arch folder, picks among multiple matches."},
        "config": {"type": "string", "description": "Explicit .t32 path (overrides rtos/arch)."},
        "args": {"type": "string", "description": "Extra TASK.CONFIG arguments (e.g. magic address, stack size)."},
    },
)
def load_rtos_awareness(dbg: Any, args: dict[str, Any], cfg: dict[str, Any]) -> Any:
    path = args.get("config")
    if not path:
        rtos = args.get("rtos")
        if not rtos:
            raise T32ToolError("Pass 'rtos' (see list_rtos_awareness) or 'config'.")
        matches = [c for c in scan_rtos_configs(cfg.get("t32_dir", "~/t32"))
                   if c["rtos"].lower() == rtos.lower()]
        if args.get("arch"):
            matches = [c for c in matches if c["arch"].lower() == args["arch"].lower()]
        preferred = [c for c in matches if c["file"].lower() == f"{rtos.lower()}.t32"]
        if len({c["arch"] for c in matches}) == 1 and preferred:
            matches = preferred[:1]
        if not matches:
            raise T32ToolError(
                f"No awareness config found for '{rtos}' under the T32 demo folder. "
                "Check list_rtos_awareness or pass 'config'."
            )
        if len(matches) > 1:
            return {"loaded": False, "candidates": matches,
                    "hint": "Multiple configs match; pass 'arch' or 'config'."}
        path = matches[0]["path"]
    cmd = f"TASK.CONFIG {_single_line(path, 'config')}"
    if args.get("args"):
        cmd += f" {_single_line(args['args'], 'args')}"
    dbg.cmd(cmd)
    return {"loaded": True, "command": cmd}


TASK_WINDOWS = ("TASK.List.tasks", "TASK.TaskList", "TASK.THRead", "TASK.DTask")


@tool(
    "list_tasks",
    "List RTOS tasks/threads with state and priority. Tries the generic and "
    "RTOS-specific task windows; pass window to force one. Requires "
    "load_rtos_awareness.",
    {
        "window": {"type": "string", "description": "Task window command to use, e.g. 'TASK.TaskList'."},
        "include_stack": {"type": "boolean", "default": False,
                          "description": "Also capture per-task stack usage (TASK.STacK.view)."},
        "max_lines": _MAX_LINES,
    },
    read_only=True,
)
def list_tasks(dbg: Any, args: dict[str, Any], _cfg: dict[str, Any]) -> Any:
    max_lines = int(args.get("max_lines", 200))
    candidates = [args["window"]] if args.get("window") else list(TASK_WINDOWS)
    errors: dict[str, str] = {}
    result: dict[str, Any] | None = None
    for window in candidates:
        try:
            captured = capture(dbg, _single_line(window, "window"), max_lines)
        except Exception as exc:  # noqa: BLE001 - try the next window
            errors[window] = str(exc)
            continue
        if captured["text"].strip():
            result = captured
            break
        errors[window] = "empty"
    if result is None:
        raise T32ToolError(
            "No task window produced output. Load RTOS awareness with "
            f"load_rtos_awareness first, or pass 'window'. Tried: {errors}"
        )
    if args.get("include_stack"):
        try:
            result["stack"] = capture(dbg, "TASK.STacK.view", max_lines)["text"]
        except Exception as exc:  # noqa: BLE001
            result["stack"] = None
            result["stack_error"] = str(exc)
    return result


# ---------------------------------------------------------------------------
# Fault analysis
# ---------------------------------------------------------------------------
SCB_REGS = {
    "ICSR": 0xE000ED04,
    "SHCSR": 0xE000ED24,
    "CFSR": 0xE000ED28,
    "HFSR": 0xE000ED2C,
    "DFSR": 0xE000ED30,
    "MMFAR": 0xE000ED34,
    "BFAR": 0xE000ED38,
    "AFSR": 0xE000ED3C,
}

CFSR_CAUSES = {
    0: ("IACCVIOL", ("MemManage: instruction fetch from a protected/XN region "
                    "(bad function pointer or corrupted return address)")),
    1: ("DACCVIOL", "MemManage: data access violated MPU permissions"),
    3: ("MUNSTKERR", "MemManage fault while unstacking on exception return"),
    4: ("MSTKERR", ("MemManage fault while stacking on exception entry "
                   "(stack overflow into an MPU guard region?)")),
    5: ("MLSPERR", "MemManage fault during lazy FP state preservation"),
    8: ("IBUSERR", "BusFault on instruction fetch"),
    9: ("PRECISERR", ("Precise data BusFault: stacked PC is the faulting "
                     "instruction, BFAR holds the address")),
    10: ("IMPRECISERR", ("Imprecise data BusFault: stacked PC is AFTER the "
                        "faulting store; set ACTLR.DISDEFWBUF=1 to make it precise")),
    11: ("UNSTKERR", "BusFault while unstacking on exception return"),
    12: ("STKERR", ("BusFault while stacking on exception entry "
                   "(invalid SP or stack overflow)")),
    13: ("LSPERR", "BusFault during lazy FP state preservation"),
    16: ("UNDEFINSTR", "UsageFault: undefined instruction (corrupted code or executing data)"),
    17: ("INVSTATE", ("UsageFault: invalid EPSR state, usually a branch to an "
                     "address with bit0=0 (bad function pointer / missing Thumb bit)")),
    18: ("INVPC", "UsageFault: invalid EXC_RETURN (corrupted LR or stack)"),
    19: ("NOCP", "UsageFault: FPU/coprocessor used while disabled (enable it in CPACR)"),
    20: ("STKOF", "UsageFault: stack limit register violation - stack overflow (Armv8-M)"),
    24: ("UNALIGNED", "UsageFault: unaligned access (CCR.UNALIGN_TRP or LDM/STM/LDRD)"),
    25: ("DIVBYZERO", "UsageFault: integer divide by zero (CCR.DIV_0_TRP set)"),
}
MMARVALID_BIT = 7
BFARVALID_BIT = 15

HFSR_CAUSES = {
    1: ("VECTTBL", "HardFault reading the vector table (bad VTOR or corrupted table)"),
    30: ("FORCED", ("Escalated configurable fault (fault handler disabled or "
                   "fault inside a handler); the CFSR bits give the real cause")),
    31: ("DEBUGEVT", "Debug event escalated to HardFault (BKPT with no debugger?)"),
}

CM_EXCEPTIONS = {
    1: "Reset", 2: "NMI", 3: "HardFault", 4: "MemManage", 5: "BusFault",
    6: "UsageFault", 7: "SecureFault", 11: "SVCall", 12: "DebugMonitor",
    14: "PendSV", 15: "SysTick",
}

ESR_CLASSES = {
    0x00: "Unknown reason",
    0x01: "Trapped WFI/WFE",
    0x07: "SVE/SIMD/FP access trapped",
    0x0E: "Illegal execution state",
    0x15: "SVC in AArch64",
    0x16: "HVC in AArch64",
    0x17: "SMC in AArch64",
    0x18: "Trapped MSR/MRS/system instruction",
    0x20: "Instruction abort from lower EL",
    0x21: "Instruction abort from same EL",
    0x22: "PC alignment fault",
    0x24: "Data abort from lower EL",
    0x25: "Data abort from same EL",
    0x26: "SP alignment fault",
    0x2C: "Trapped floating-point exception",
    0x2F: "SError interrupt",
    0x30: "Breakpoint from lower EL",
    0x31: "Breakpoint from same EL",
    0x32: "Software step from lower EL",
    0x33: "Software step from same EL",
    0x34: "Watchpoint from lower EL",
    0x35: "Watchpoint from same EL",
    0x3C: "BRK instruction",
}


def decode_fsc(fsc: int) -> str:
    level = fsc & 0x3
    group = fsc >> 2
    if group == 0:
        return f"Address size fault, level {level}"
    if group == 1:
        return f"Translation fault, level {level} (unmapped address / NULL pointer?)"
    if group == 2:
        return f"Access flag fault, level {level}"
    if group == 3:
        return f"Permission fault, level {level}"
    return {
        0x10: "Synchronous external abort",
        0x11: "Synchronous tag check fault (MTE)",
        0x21: "Alignment fault",
        0x30: "TLB conflict abort",
    }.get(fsc, f"Fault status code 0x{fsc:02x}")


def _bits(value: int, table: dict[int, tuple[str, str]]) -> list[dict[str, str]]:
    return [{"flag": name, "meaning": text}
            for bit, (name, text) in sorted(table.items()) if value >> bit & 1]


def _read_u32(dbg: Any, address: int) -> int:
    return int(dbg.memory.read_uint32(dbg.address.from_string(f"D:{address:#x}")))


def _reg_int(dbg: Any, name: str) -> int | None:
    value = fnc_safe(dbg, f"Register({name})")
    if value is None:
        return None
    try:
        return to_int(value)
    except (TypeError, ValueError):
        return None


def _arg_int(args: dict[str, Any], key: str) -> int | None:
    if args.get(key) is None:
        return None
    return to_int(args[key])


def analyze_cortex_m(dbg: Any, args: dict[str, Any]) -> dict[str, Any]:
    regs = {name: _read_u32(dbg, addr) for name, addr in SCB_REGS.items()}
    cfsr, hfsr = regs["CFSR"], regs["HFSR"]
    notes: list[str] = []

    exc_return = _arg_int(args, "exc_return")
    if exc_return is None:
        exc_return = _reg_int(dbg, "LR")
    is_exc_return = exc_return is not None and (exc_return >> 24) == 0xFF
    if exc_return is not None and not is_exc_return:
        notes.append(
            "LR does not hold an EXC_RETURN value (the handler may have pushed it). "
            "Stack frame assumed on MSP; pass exc_return/stack_pointer to override."
        )
    use_psp = bool(is_exc_return and exc_return is not None and exc_return >> 2 & 1)
    fp_frame = bool(is_exc_return and exc_return is not None and not exc_return >> 4 & 1)

    sp = _arg_int(args, "stack_pointer")
    if sp is None:
        sp = _reg_int(dbg, "PSP" if use_psp else "MSP")
    if sp is None:
        sp = _reg_int(dbg, "SP")

    frame: dict[str, Any] | None = None
    if sp is not None:
        try:
            names = ("r0", "r1", "r2", "r3", "r12", "lr", "pc", "xpsr")
            frame = {n: hex(_read_u32(dbg, sp + 4 * i)) for i, n in enumerate(names)}
            frame["pc_symbol"] = resolve_symbol_at(dbg, frame["pc"])
            frame["lr_symbol"] = resolve_symbol_at(dbg, frame["lr"])
        except Exception as exc:  # noqa: BLE001
            notes.append(f"Could not read stacked frame at {sp:#x}: {exc}")
            frame = None

    active = regs["ICSR"] & 0x1FF
    causes = _bits(hfsr, HFSR_CAUSES) + _bits(cfsr, CFSR_CAUSES)
    if not causes:
        notes.append("No fault status bits set: target may not be in a fault, "
                     "or the status was already cleared by software.")
    return {
        "arch": "cortex-m",
        "active_exception": (CM_EXCEPTIONS.get(active, f"IRQ{active - 16}")
                             if active else "Thread mode"),
        "causes": causes,
        "fault_address": {
            "mmfar": hex(regs["MMFAR"]) if cfsr >> MMARVALID_BIT & 1 else None,
            "bfar": hex(regs["BFAR"]) if cfsr >> BFARVALID_BIT & 1 else None,
        },
        "registers": {k: hex(v) for k, v in regs.items()},
        "exc_return": hex(exc_return) if exc_return is not None else None,
        "stack": {"pointer": hex(sp) if sp is not None else None,
                  "which": "PSP" if use_psp else "MSP", "fp_frame": fp_frame},
        "stacked_frame": frame,
        "notes": notes,
    }


def analyze_aarch64(dbg: Any, args: dict[str, Any]) -> dict[str, Any]:
    el = args.get("el", 1)
    esr = _arg_int(args, "esr")
    if esr is None:
        esr = _reg_int(dbg, f"ESR_EL{el}")
    if esr is None:
        raise T32ToolError(
            f"Could not read ESR_EL{el}. Pass esr (and far/elr) explicitly, "
            "e.g. from read_window('Register.view /SpotLight')."
        )
    far = _arg_int(args, "far")
    if far is None:
        far = _reg_int(dbg, f"FAR_EL{el}")
    elr = _arg_int(args, "elr")
    if elr is None:
        elr = _reg_int(dbg, f"ELR_EL{el}")
    ec = esr >> 26 & 0x3F
    iss = esr & 0x1FFFFFF
    result: dict[str, Any] = {
        "arch": "aarch64",
        "esr": hex(esr),
        "exception_class": {"ec": hex(ec), "meaning": ESR_CLASSES.get(ec, "Reserved/other")},
        "il_32bit": bool(esr >> 25 & 1),
        "far": hex(far) if far is not None else None,
        "elr": hex(elr) if elr is not None else None,
        "elr_symbol": resolve_symbol_at(dbg, hex(elr)) if elr is not None else None,
    }
    if ec in (0x20, 0x21, 0x24, 0x25):
        fsc = iss & 0x3F
        result["fault_status"] = {"fsc": hex(fsc), "meaning": decode_fsc(fsc)}
        if ec in (0x24, 0x25):
            result["access"] = "write" if iss >> 6 & 1 else "read"
    return result


@tool(
    "analyze_fault",
    "Diagnose a crash. Cortex-M: decodes CFSR/HFSR/MMFAR/BFAR, finds the "
    "stacked exception frame (via EXC_RETURN) and resolves the faulting PC/LR "
    "to source. AArch64: decodes ESR/FAR/ELR. Halt in the fault handler first.",
    {
        "arch": {"type": "string", "enum": ["auto", "cortex-m", "aarch64"], "default": "auto"},
        "exc_return": {"type": "string", "description": "Cortex-M: EXC_RETURN if LR was overwritten."},
        "stack_pointer": {"type": "string", "description": "Cortex-M: SP of the stacked frame (override)."},
        "el": {"type": "integer", "default": 1, "description": "AArch64 exception level (1-3)."},
        "esr": {"type": "string"}, "far": {"type": "string"}, "elr": {"type": "string"},
    },
    read_only=True,
)
def analyze_fault(dbg: Any, args: dict[str, Any], _cfg: dict[str, Any]) -> Any:
    arch = args.get("arch", "auto")
    if arch == "auto":
        if args.get("esr") is not None or _reg_int(dbg, "ESR_EL1") is not None:
            arch = "aarch64"
        elif _reg_int(dbg, "MSP") is not None:
            arch = "cortex-m"
        else:
            raise T32ToolError(
                "Could not detect the architecture. Pass arch='cortex-m' or 'aarch64'."
            )
    if arch == "cortex-m":
        return analyze_cortex_m(dbg, args)
    if arch == "aarch64":
        return analyze_aarch64(dbg, args)
    raise T32ToolError("arch must be auto, cortex-m or aarch64.")


# ---------------------------------------------------------------------------
# Multi-core
# ---------------------------------------------------------------------------
@tool(
    "list_cores",
    "List cores with PC and current function, and which core the debugger "
    "view is on. Uses CORE.NUMBER(); probes up to max_cores otherwise.",
    {"max_cores": {"type": "integer", "default": 16}},
    read_only=True,
)
def list_cores(dbg: Any, args: dict[str, Any], _cfg: dict[str, Any]) -> Any:
    count: int | None = None
    raw = fnc_safe(dbg, "CORE.NUMBER()")
    if raw is not None:
        try:
            count = to_int(raw)
        except (TypeError, ValueError):
            count = None
    limit = count if count else max(1, int(args.get("max_cores", 16)))
    cores: list[dict[str, Any]] = []
    for i in range(limit):
        entry: dict[str, Any] = {"core": i}
        try:
            reg = dbg.register.read("PC", core=i)
            entry["pc"] = hex(to_int(reg.value))
            entry["function"] = fnc_safe(dbg, f"sYmbol.FUNCTION(D:{entry['pc']})")
        except Exception as exc:  # noqa: BLE001
            if count is None:
                break  # probing past the last core
            entry["pc"] = None
            entry["error"] = str(exc)
        cores.append(entry)
    return {"count": count if count else len(cores),
            "current": fnc_safe(dbg, "CORE()"), "cores": cores}


@tool(
    "select_core",
    "Switch the debugger view to a core (CORE.select). Registers, stack and "
    "source views then refer to that core. In SMP, run control stays global.",
    {"core": {"type": "integer"}},
    ("core",),
)
def select_core(dbg: Any, args: dict[str, Any], _cfg: dict[str, Any]) -> Any:
    core = int(args["core"])
    dbg.cmd(f"CORE.select {core}")
    return {"core": core, **get_brief_context(dbg)}


# ---------------------------------------------------------------------------
# Advanced breakpoints & watchpoints
# ---------------------------------------------------------------------------
BP_TYPES = {"program": "/Program", "read": "/Read", "write": "/Write",
            "readwrite": "/ReadWrite"}
BP_IMPLS = {"auto": "", "soft": "/SOFT", "onchip": "/Onchip"}
DATA_WIDTH = {1: "Byte", 2: "Word", 4: "Long", 8: "Quad"}


def _location_address(dbg: Any, location: str) -> str | None:
    try:
        sym = dbg.symbol.query_by_name(location)
        return str(sym.address) if sym.address else None
    except Exception:  # noqa: BLE001
        return None


@tool(
    "set_advanced_breakpoint",
    "Set a breakpoint with condition, pass count, action or task filter. "
    "location: symbol, address or 'file\\line'. condition: PRACTICE expression "
    "(e.g. 'Register(R0)==0x5'); hll_condition: C expression (e.g. 'x>10 && y==2'). "
    "command + resume=true makes a non-stopping logging breakpoint.",
    {
        "location": {"type": "string"},
        "type": {"type": "string", "enum": list(BP_TYPES), "default": "program"},
        "impl": {"type": "string", "enum": list(BP_IMPLS), "default": "auto"},
        "condition": {"type": "string"},
        "hll_condition": {"type": "string"},
        "count": {"type": "integer", "description": "Stop on the Nth hit."},
        "command": {"type": "string", "description": "PRACTICE command run on hit."},
        "resume": {"type": "boolean", "default": False,
                   "description": "Continue after running command."},
        "task": {"type": "string", "description": "Only stop in this RTOS task (name or magic)."},
        "disabled": {"type": "boolean", "default": False},
    },
    ("location",),
)
def set_advanced_breakpoint(dbg: Any, args: dict[str, Any], _cfg: dict[str, Any]) -> Any:
    location = _single_line(args["location"], "location")
    bp_type = args.get("type", "program")
    impl = args.get("impl", "auto")
    if bp_type not in BP_TYPES or impl not in BP_IMPLS:
        raise T32ToolError(f"type must be in {list(BP_TYPES)}, impl in {list(BP_IMPLS)}.")
    if args.get("condition") and args.get("hll_condition"):
        raise T32ToolError("Use either condition or hll_condition, not both.")
    opts = [BP_TYPES[bp_type]]
    if BP_IMPLS[impl]:
        opts.append(BP_IMPLS[impl])
    if args.get("condition"):
        opts.append(f"/CONDition {_paren(args['condition'])}")
    if args.get("hll_condition"):
        opts.append(f"/VarCONDition {_paren(args['hll_condition'])}")
    if args.get("count"):
        opts.append(f"/COUNT {int(args['count'])}.")
    if args.get("command"):
        command = _single_line(args["command"], "command")
        if '"' in command:
            raise T32ToolError("command must not contain double quotes.")
        opts.append(f'/CMD "{command}"')
        if args.get("resume"):
            opts.append("/RESUME")
    if args.get("task"):
        opts.append(f'/TASK "{_single_line(args["task"], "task")}"')
    if args.get("disabled"):
        opts.append("/DISable")
    cmd = f"Break.Set {location} {' '.join(opts)}"
    dbg.cmd(cmd)
    return {"location": location, "command": cmd,
            "address": _location_address(dbg, location)}


WATCH_ACCESS = {"write": "/Write", "read": "/Read", "readwrite": "/ReadWrite"}


@tool(
    "set_watchpoint",
    "Stop when memory is accessed (on-chip data breakpoint). Give variable "
    "(C expression, e.g. 'g_state' or 'buf[3]') or address (+ size). value "
    "stops only when the location holds that value after the access.",
    {
        "variable": {"type": "string"},
        "address": {"type": "string"},
        "size": {"type": "integer", "enum": [1, 2, 4, 8], "default": 4,
                 "description": "Bytes watched at address."},
        "access": {"type": "string", "enum": list(WATCH_ACCESS), "default": "write"},
        "value": {"type": "string", "description": "Stop only when the value equals this."},
    },
)
def set_watchpoint(dbg: Any, args: dict[str, Any], _cfg: dict[str, Any]) -> Any:
    access = args.get("access", "write")
    if access not in WATCH_ACCESS:
        raise T32ToolError(f"access must be one of {list(WATCH_ACCESS)}.")
    variable, address = args.get("variable"), args.get("address")
    if bool(variable) == bool(address):
        raise T32ToolError("Pass exactly one of variable or address.")
    value = args.get("value")
    if variable:
        variable = _single_line(variable, "variable")
        cmd = f"Var.Break.Set {variable} {WATCH_ACCESS[access]}"
        if value is not None:
            cmd += f" /VarCONDition ({variable}=={_single_line(str(value), 'value')})"
    else:
        size = int(args.get("size", 4))
        if size not in DATA_WIDTH:
            raise T32ToolError("size must be 1, 2, 4 or 8.")
        address = _single_line(str(address), "address")
        location = address if size == 1 else f"{address}++{size - 1:#x}"
        cmd = f"Break.Set {location} {WATCH_ACCESS[access]} /Onchip"
        if value is not None:
            cmd += (f" /CONDition (Data.{DATA_WIDTH[size]}({_with_class(address)})"
                    f"=={_single_line(str(value), 'value')})")
    dbg.cmd(cmd)
    return {"command": cmd, "access": access, "target": variable or address}


# ---------------------------------------------------------------------------
# Variable inspection
# ---------------------------------------------------------------------------
_OPEN = {"(": ")", "{": "}", "[": "]"}


def _split_top(text: str) -> list[str]:
    parts: list[str] = []
    depth = 0
    quote: str | None = None
    current: list[str] = []
    for ch in text:
        if quote:
            current.append(ch)
            if ch == quote:
                quote = None
            continue
        if ch in "\"'":
            quote = ch
        elif ch in _OPEN:
            depth += 1
        elif ch in _OPEN.values():
            depth -= 1
        elif ch == "," and depth == 0:
            parts.append("".join(current).strip())
            current = []
            continue
        current.append(ch)
    tail = "".join(current).strip()
    if tail:
        parts.append(tail)
    return parts


def _wraps_whole(text: str) -> bool:
    if len(text) < 2 or text[0] not in _OPEN or _OPEN[text[0]] != text[-1]:
        return False
    depth = 0
    for i, ch in enumerate(text):
        if ch in _OPEN:
            depth += 1
        elif ch in _OPEN.values():
            depth -= 1
            if depth == 0 and i != len(text) - 1:
                return False
    return depth == 0


def parse_aggregate(text: Any, depth: int) -> Any:
    """Best-effort parse of TRACE32 aggregate text '(a = 1, b = (c = 2))'.

    Returns a dict (struct), list (array) or the original string when the
    text is a scalar, the depth is exhausted, or the format is unexpected.
    """
    if not isinstance(text, str):
        return text
    stripped = text.strip()
    if depth <= 0 or not _wraps_whole(stripped):
        return text
    parts = _split_top(stripped[1:-1])
    fields = [p.split(" = ", 1) for p in parts]
    if parts and all(len(f) == 2 for f in fields):
        return {k.strip(): parse_aggregate(v, depth - 1) for k, v in fields}
    if all(len(f) == 1 for f in fields):
        return [parse_aggregate(p, depth - 1) for p in parts]
    return text


@tool(
    "inspect_variable",
    "Inspect a C/C++ expression: type, size, address, formatted value and, "
    "for structs/arrays, members parsed up to depth levels.",
    {
        "expression": {"type": "string"},
        "depth": {"type": "integer", "default": 2},
    },
    ("expression",),
    read_only=True,
)
def inspect_variable(dbg: Any, args: dict[str, Any], _cfg: dict[str, Any]) -> Any:
    expr = _single_line(args["expression"], "expression")
    var_type = dbg.fnc(f"Var.TYPEOF({expr})")  # raises if expr is invalid
    value = fnc_safe(dbg, f"Var.STRing({expr})")
    size = fnc_safe(dbg, f"Var.SIZEOF({expr})")
    address = fnc_safe(dbg, f"Var.ADDRESS({expr})")
    result: dict[str, Any] = {
        "expression": expr,
        "type": var_type,
        "size": size,
        "address": str(address) if address is not None else None,
        "value": value,
    }
    members = parse_aggregate(value, int(args.get("depth", 2)))
    if isinstance(members, (dict, list)):
        result["members"] = members
    return result


# ---------------------------------------------------------------------------
# Coverage & profiling
# ---------------------------------------------------------------------------
COVERAGE_ACTIONS = {"list": None, "init": "COVerage.Init",
                    "add": "COVerage.ADD", "reset": "COVerage.RESet"}
COVERAGE_VIEWS = {"functions": "COVerage.ListFunc", "modules": "COVerage.ListModule"}


@tool(
    "coverage",
    "Code coverage from trace. Typical flow: trace_control(arm) -> run -> "
    "halt -> coverage(add) to merge the trace into coverage -> coverage(list). "
    "init/reset clear the coverage database.",
    {
        "action": {"type": "string", "enum": list(COVERAGE_ACTIONS), "default": "list"},
        "view": {"type": "string", "enum": list(COVERAGE_VIEWS), "default": "functions"},
        "max_lines": _MAX_LINES,
    },
)
def coverage(dbg: Any, args: dict[str, Any], _cfg: dict[str, Any]) -> Any:
    action = args.get("action", "list")
    view = args.get("view", "functions")
    if action not in COVERAGE_ACTIONS or view not in COVERAGE_VIEWS:
        raise T32ToolError(f"action in {list(COVERAGE_ACTIONS)}, view in {list(COVERAGE_VIEWS)}.")
    cmd = COVERAGE_ACTIONS[action]
    if cmd:
        dbg.cmd(cmd)
        if action != "add":
            return {"action": action, "command": cmd}
    result = capture(dbg, COVERAGE_VIEWS[view], int(args.get("max_lines", 200)))
    result["action"] = action
    return result


PERF_METHODS = {"snoop": "Snoop", "stopandgo": "StopAndGo"}


@tool(
    "profile",
    "Statistical PC-sampling profile for `duration` seconds (PERF). Starts "
    "the target if halted and halts it again afterwards; a running target "
    "is left running. Returns the per-function hit list. snoop is "
    "non-intrusive where supported; stopandgo briefly halts the core per sample.",
    {
        "duration": {"type": "number", "default": 1.0, "description": "Seconds (0.1-60)."},
        "method": {"type": "string", "enum": list(PERF_METHODS), "default": "snoop"},
        "max_lines": {"type": "integer", "default": 100},
    },
)
async def profile(dbg: Any, args: dict[str, Any], _cfg: dict[str, Any]) -> Any:
    duration = min(max(float(args.get("duration", 1.0)), 0.1), 60.0)
    method = args.get("method", "snoop")
    if method not in PERF_METHODS:
        raise T32ToolError(f"method must be one of {list(PERF_METHODS)}.")
    dbg.cmd("PERF.RESet")
    dbg.cmd(f"PERF.METHOD {PERF_METHODS[method]}")
    try:
        dbg.cmd("PERF.Mode PC")
    except Exception:  # noqa: BLE001,S110 - not all targets accept Mode PC
        pass
    dbg.cmd("PERF.Arm")
    started = False
    try:
        if decode_state(dbg.get_state()) != 1:
            dbg.go()
            started = True
        await asyncio.sleep(duration)
    finally:
        if started:
            dbg.break_()
        dbg.cmd("PERF.OFF")
    result = capture(dbg, "PERF.ListFunc", int(args.get("max_lines", 100)))
    result.update(duration=duration, method=method, target_restarted=started)
    if started:
        result["halted_at"] = get_brief_context(dbg)
    return result


# ---------------------------------------------------------------------------
# Target output
# ---------------------------------------------------------------------------
@tool(
    "read_output",
    "Read target/debugger text output: source=term for the semihosting/DCC "
    "terminal (TERM.view), source=area for the TRACE32 message AREA "
    "(PRACTICE PRINT output, errors).",
    {
        "source": {"type": "string", "enum": ["term", "area"], "default": "term"},
        "name": {"type": "string", "description": "AREA name (default area if omitted)."},
        "max_lines": _MAX_LINES,
    },
    read_only=True,
)
def read_output(dbg: Any, args: dict[str, Any], _cfg: dict[str, Any]) -> Any:
    source = args.get("source", "term")
    if source == "term":
        command = "TERM.view"
    elif source == "area":
        command = "AREA.view"
        if args.get("name"):
            command += f" {_single_line(args['name'], 'name')}"
    else:
        raise T32ToolError("source must be term or area.")
    return capture(dbg, command, int(args.get("max_lines", 200)), tail=True)


EMBEDDED_INSTRUCTIONS = """\

## Embedded Workflows
- Bring-up: `flash_info` -> `flash_program` (or `load_program` for RAM)
  -> `load_program(mode=symbols)` when code is already in flash.
- Crash: halt in the fault handler -> `analyze_fault` -> `backtrace`.
- RTOS: `load_rtos_awareness(rtos, arch)` -> `list_tasks`.
- Trace: `trace_control(action=arm)` -> run -> halt -> `trace_list` /
  `trace_analyze`; merge into coverage with `coverage(action=add)`.
- Hot spots: `profile(duration)`.
- Multi-core: `list_cores`, `select_core`.
- Breakpoints with conditions/counts/logging: `set_advanced_breakpoint`;
  data watchpoints: `set_watchpoint`.
- Any TRACE32 window (no dedicated tool): `read_window(command)`.
"""
