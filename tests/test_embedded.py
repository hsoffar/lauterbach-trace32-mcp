"""Tests for the embedded-debugging tools (embedded.py).

The TRACE32 connection is a MagicMock. Window captures are simulated by a
fake ``_get_window_content`` that serves text per window command, paged the
same way pyrcl does (at most requested-1 bytes per call).
"""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

import lauterbachdebugger_mcp.server as srv
from lauterbachdebugger_mcp import embedded as emb
from lauterbachdebugger_mcp.server import call_tool, list_tools


@pytest.fixture(autouse=True)
def reset_connection():
    srv._dbg = None
    srv._config.update(t32_dir="~/t32", hints=None)
    yield
    srv._dbg = None
    srv._config.update(t32_dir="~/t32", hints=None)


@pytest.fixture()
def dbg():
    d = MagicMock()
    d.address.from_string.side_effect = lambda s: s
    d.get_message.return_value = SimpleNamespace(text="", type=0)
    srv._dbg = d
    return d


def run(coro):
    return asyncio.run(coro)


def call(name, args=None):
    return json.loads(run(call_tool(name, args or {}))[0].text)


def call_error(name, args=None):
    with pytest.raises(ValueError) as exc_info:
        run(call_tool(name, args or {}))
    return json.loads(str(exc_info.value))


def set_windows(d, mapping):
    """Serve window text per command; values may be str or an Exception."""
    calls = []

    def getter(command, requested, offset, fmt):
        calls.append((command, requested, offset, fmt))
        val = mapping.get(command)
        if isinstance(val, Exception):
            raise val
        data = (val or "").encode()[offset:offset + requested - 1]
        return len(data), data

    d._get_window_content.side_effect = getter
    return calls


def fnc_map(d, mapping, default_exc=None):
    default_exc = default_exc or RuntimeError("no such function")

    def fnc(expr):
        if expr in mapping:
            val = mapping[expr]
            if isinstance(val, Exception):
                raise val
            return val
        raise default_exc

    d.fnc.side_effect = fnc


def cmds(d):
    return [c.args[0] for c in d.cmd.call_args_list]


# ─────────────────────────────────────────────────────────────────────────────
# Registry / wiring
# ─────────────────────────────────────────────────────────────────────────────

class TestRegistry:
    def test_all_embedded_tools_listed_by_server(self):
        names = {t.name for t in run(list_tools())}
        assert set(emb.REGISTRY) <= names

    def test_schemas_and_descriptions(self):
        for spec in emb.REGISTRY.values():
            assert spec.tool.description
            assert spec.tool.inputSchema["type"] == "object"
            for req in spec.tool.inputSchema.get("required", []):
                assert req in spec.tool.inputSchema["properties"]

    def test_destructive_annotations(self):
        for name in ("flash_program", "flash_erase"):
            assert emb.REGISTRY[name].tool.annotations.destructiveHint is True
        for name in ("read_window", "analyze_fault", "list_tasks", "trace_list"):
            ann = emb.REGISTRY[name].tool.annotations
            assert ann.readOnlyHint is True
            assert ann.destructiveHint is False

    def test_requires_connection(self):
        data = call_error("read_window", {"command": "Register.view"})
        assert "connect" in data["suggestion"].lower()

    def test_instructions_mention_workflows(self):
        assert "analyze_fault" in srv.INSTRUCTIONS
        assert "read_window" in srv.INSTRUCTIONS


# ─────────────────────────────────────────────────────────────────────────────
# Window capture helpers
# ─────────────────────────────────────────────────────────────────────────────

class TestWindowText:
    def test_pages_until_short_chunk(self, dbg):
        big = "A" * (emb.WINDOW_CHUNK - 1) + "BBB"
        calls = set_windows(dbg, {"X.view": big})
        text, truncated = emb.window_text(dbg, "X.view")
        assert text == big
        assert truncated is False
        assert [c[2] for c in calls] == [0, emb.WINDOW_CHUNK - 1]

    def test_accepts_plain_bytes_result(self, dbg):
        dbg._get_window_content.return_value = b"hello\r\nworld\x00"
        text, _ = emb.window_text(dbg, "X.view")
        assert text == "hello\nworld"

    def test_truncates_at_max_bytes(self, dbg):
        set_windows(dbg, {"X.view": "A" * (emb.WINDOW_CHUNK * 3)})
        text, truncated = emb.window_text(dbg, "X.view", max_bytes=emb.WINDOW_CHUNK)
        assert truncated is True
        assert len(text) == emb.WINDOW_CHUNK - 1

    def test_missing_pyrcl_support(self):
        with pytest.raises(emb.T32ToolError, match="upgrade"):
            emb.window_text(SimpleNamespace(), "X.view")

    def test_shape_lines_head_and_tail(self):
        text = "\n".join(f"l{i}" for i in range(10))
        head = emb.shape_lines(text, 3)
        tail = emb.shape_lines(text, 3, tail=True)
        assert head == {"text": "l0\nl1\nl2", "lines": 10, "truncated": True}
        assert tail["text"] == "l7\nl8\nl9"
        assert emb.shape_lines("a\nb", 5)["truncated"] is False


class TestReadWindow:
    def test_captures_window(self, dbg):
        set_windows(dbg, {"Register.view": "R0 1\nR1 2\n"})
        data = call("read_window", {"command": "Register.view"})
        assert data["window"] == "Register.view"
        assert data["text"] == "R0 1\nR1 2"
        assert data["lines"] == 2

    def test_csv_format_passed_through(self, dbg):
        calls = set_windows(dbg, {"Register.view": "a,b"})
        call("read_window", {"command": "Register.view", "format": "CSV"})
        assert calls[0][3] == "CSV"

    def test_rejects_bad_format_and_multiline(self, dbg):
        assert "format" in call_error("read_window", {"command": "X", "format": "PDF"})["message"]
        assert "single line" in call_error("read_window", {"command": "A\nB"})["message"]


# ─────────────────────────────────────────────────────────────────────────────
# Program loading & flash
# ─────────────────────────────────────────────────────────────────────────────

class TestLoadProgram:
    def test_load_sets_entry_context(self, dbg):
        fnc_map(dbg, {"Register(PC)": 0x8000, "sYmbol.FUNCTION(D:0x8000)": "Reset_Handler"})
        data = call("load_program", {"file": "/fw/app.elf"})
        assert cmds(dbg) == ['Data.LOAD.Elf "/fw/app.elf"']
        assert data["loaded"] is True
        assert data["entry"]["pc"] == "0x8000"
        assert data["entry"]["function"] == "Reset_Handler"

    def test_symbols_only(self, dbg):
        call("load_program", {"file": "app.elf", "mode": "symbols", "options": "/NoClear"})
        assert cmds(dbg) == ['Data.LOAD.Elf "app.elf" /NoClear /NoCODE']

    def test_binary_needs_address(self, dbg):
        assert "address" in call_error("load_program", {"file": "a.bin", "format": "binary"})["message"]
        call("load_program", {"file": "a.bin", "format": "binary", "address": "0x20000000"})
        assert cmds(dbg) == ['Data.LOAD.Binary "a.bin" 0x20000000']

    def test_verify_match_and_mismatch(self, dbg):
        assert call("load_program", {"file": "a.elf", "mode": "verify"})["match"] is True
        assert cmds(dbg)[-1] == 'Data.LOAD.Elf "a.elf" /ComPare'
        dbg.cmd.side_effect = RuntimeError("compare error")
        dbg.get_message.return_value = SimpleNamespace(text="compare error at P:0x100", type=2)
        data = call("load_program", {"file": "a.elf", "mode": "verify"})
        assert data["match"] is False
        assert "0x100" in data["message"]

    def test_rejects_quotes_in_path(self, dbg):
        assert "quotes" in call_error("load_program", {"file": 'a".elf'})["message"]

    def test_unknown_format(self, dbg):
        assert "Unknown format" in call_error("load_program", {"file": "a", "format": "coff"})["message"]


class TestFlash:
    def test_program_sequence_and_verify(self, dbg):
        data = call("flash_program", {"file": "app.elf"})
        assert cmds(dbg) == [
            "FLASH.ReProgram ALL /Erase",
            'Data.LOAD.Elf "app.elf"',
            "FLASH.ReProgram OFF",
            'Data.LOAD.Elf "app.elf" /ComPare',
        ]
        assert data["programmed"] is True
        assert data["verified"] is True

    def test_program_without_erase_or_verify(self, dbg):
        call("flash_program", {"file": "app.hex", "format": "intelhex",
                               "erase_unused": False, "verify": False})
        assert cmds(dbg) == ["FLASH.ReProgram ALL", 'Data.LOAD.IntelHex "app.hex"',
                             "FLASH.ReProgram OFF"]

    def test_program_failure_explains_state(self, dbg):
        dbg.cmd.side_effect = [None, RuntimeError("flash algorithm failed")]
        data = call_error("flash_program", {"file": "app.elf"})
        assert data["error"] == "T32ToolError"
        assert "ReProgram" in data["message"]

    def test_verify_mismatch_reported(self, dbg):
        dbg.cmd.side_effect = [None, None, None, RuntimeError("diff")]
        data = call("flash_program", {"file": "app.elf"})
        assert data["verified"] is False
        assert data["verify_message"] == "diff"

    def test_erase_default_and_range(self, dbg):
        call("flash_erase")
        call("flash_erase", {"range": "0x08000000--0x0800FFFF"})
        assert cmds(dbg) == ["FLASH.Erase ALL", "FLASH.Erase 0x08000000--0x0800FFFF"]

    def test_info(self, dbg):
        set_windows(dbg, {"FLASH.List": "address type state\n0x0 TARGET pending"})
        assert "TARGET" in call("flash_info")["text"]


# ─────────────────────────────────────────────────────────────────────────────
# Trace
# ─────────────────────────────────────────────────────────────────────────────

class TestTrace:
    def test_control_method_and_arm(self, dbg):
        fnc_map(dbg, {"Trace.RECORDS()": 0, "Trace.SIZE()": 1024})
        data = call("trace_control", {"action": "arm", "method": "Onchip"})
        assert cmds(dbg) == ["Trace.METHOD Onchip", "Trace.Arm"]
        assert data["size"] == 1024

    def test_control_status_runs_no_command(self, dbg):
        fnc_map(dbg, {})
        data = call("trace_control")
        assert cmds(dbg) == []
        assert data["records"] is None

    def test_control_bad_action(self, dbg):
        assert "action" in call_error("trace_control", {"action": "explode"})["message"]

    def test_list_computes_range(self, dbg):
        fnc_map(dbg, {"Trace.FIRST()": -5000, "Trace.LAST()": -1})
        calls = set_windows(dbg, {"Trace.List (-100.)--(-1.)": "rec1\nrec2"})
        data = call("trace_list", {"records": 100})
        assert calls[0][0] == "Trace.List (-100.)--(-1.)"
        assert data["text"] == "rec1\nrec2"

    def test_list_range_clamped_to_first(self, dbg):
        fnc_map(dbg, {"Trace.FIRST()": -10, "Trace.LAST()": -1})
        calls = set_windows(dbg, {})
        call("trace_list", {"records": 100})
        assert calls[0][0] == "Trace.List (-10.)--(-1.)"

    def test_list_falls_back_to_tail(self, dbg):
        fnc_map(dbg, {})
        set_windows(dbg, {"Trace.List DEFault": "\n".join(f"r{i}" for i in range(500))})
        data = call("trace_list", {"items": "DEFault", "max_lines": 3})
        assert data["text"] == "r497\nr498\nr499"
        assert data["truncated"] is True

    def test_list_explicit_range(self, dbg):
        fnc_map(dbg, {})
        calls = set_windows(dbg, {})
        call("trace_list", {"range": "(-50.)--(0.)"})
        assert calls[0][0] == "Trace.List (-50.)--(0.)"

    @pytest.mark.parametrize("view,window", list(emb.TRACE_VIEWS.items()))
    def test_analyze_views(self, dbg, view, window):
        set_windows(dbg, {window: f"{view} data"})
        assert call("trace_analyze", {"view": view})["text"] == f"{view} data"


# ─────────────────────────────────────────────────────────────────────────────
# RTOS
# ─────────────────────────────────────────────────────────────────────────────

@pytest.fixture()
def t32_tree(tmp_path):
    for arch, rtos, files in (
        ("arm", "freertos", ["freertos.t32", "freertos_extra.t32"]),
        ("arm64", "freertos", ["freertos.t32"]),
        ("arm", "zephyr", ["zephyr.t32"]),
    ):
        d = tmp_path / "demo" / arch / "kernel" / rtos
        d.mkdir(parents=True)
        for f in files:
            (d / f).write_text("; config")
    srv._config["t32_dir"] = str(tmp_path)
    return tmp_path


class TestRtos:
    def test_list_without_connection(self, t32_tree):
        data = call("list_rtos_awareness", {"filter": "free"})
        assert data["total"] == 3
        assert {"rtos": "freertos", "arch": "arm64", "file": "freertos.t32",
                "path": "~~/demo/arm64/kernel/freertos/freertos.t32"} in data["configs"]

    def test_list_missing_demo_dir(self, tmp_path):
        srv._config["t32_dir"] = str(tmp_path)
        assert call("list_rtos_awareness")["total"] == 0

    def test_load_by_name_and_arch(self, dbg, t32_tree):
        data = call("load_rtos_awareness", {"rtos": "FreeRTOS", "arch": "arm"})
        assert data["loaded"] is True
        assert cmds(dbg) == ["TASK.CONFIG ~~/demo/arm/kernel/freertos/freertos.t32"]

    def test_load_ambiguous_returns_candidates(self, dbg, t32_tree):
        data = call("load_rtos_awareness", {"rtos": "freertos"})
        assert data["loaded"] is False
        assert len(data["candidates"]) == 3
        assert cmds(dbg) == []

    def test_load_unique(self, dbg, t32_tree):
        call("load_rtos_awareness", {"rtos": "zephyr", "args": "0x2000 256."})
        assert cmds(dbg) == ["TASK.CONFIG ~~/demo/arm/kernel/zephyr/zephyr.t32 0x2000 256."]

    def test_load_not_found(self, dbg, t32_tree):
        assert "No awareness config" in call_error("load_rtos_awareness", {"rtos": "vxworks"})["message"]

    def test_load_explicit_config(self, dbg):
        call("load_rtos_awareness", {"config": "C:/os/my.t32"})
        assert cmds(dbg) == ["TASK.CONFIG C:/os/my.t32"]

    def test_load_needs_rtos_or_config(self, dbg):
        assert "rtos" in call_error("load_rtos_awareness")["message"]

    def test_list_tasks_falls_back(self, dbg):
        set_windows(dbg, {
            "TASK.List.tasks": RuntimeError("unknown command"),
            "TASK.TaskList": "",
            "TASK.THRead": "magic name state\n0x2000 idle ready",
        })
        data = call("list_tasks")
        assert data["window"] == "TASK.THRead"
        assert "idle" in data["text"]

    def test_list_tasks_with_stack(self, dbg):
        set_windows(dbg, {"TASK.TaskList": "t1", "TASK.STacK.view": "t1 40%"})
        data = call("list_tasks", {"window": "TASK.TaskList", "include_stack": True})
        assert data["stack"] == "t1 40%"

    def test_list_tasks_none_available(self, dbg):
        set_windows(dbg, {})
        assert "load_rtos_awareness" in call_error("list_tasks")["message"]


# ─────────────────────────────────────────────────────────────────────────────
# Fault analysis
# ─────────────────────────────────────────────────────────────────────────────

def cortex_m_target(d, mem, regs):
    d.memory.read_uint32.side_effect = lambda addr: mem.get(int(addr.split(":")[1], 16), 0)
    fnc_map(d, {f"Register({k})": v for k, v in regs.items()})


class TestAnalyzeFault:
    def test_cortex_m_precise_bus_fault_on_psp(self, dbg):
        psp = 0x20001000
        mem = {
            emb.SCB_REGS["CFSR"]: (1 << 9) | (1 << 15),   # PRECISERR | BFARVALID
            emb.SCB_REGS["HFSR"]: 1 << 30,                # FORCED
            emb.SCB_REGS["BFAR"]: 0xDEADBEEF,
            emb.SCB_REGS["ICSR"]: 3,                      # HardFault active
            psp + 0x18: 0x08000123,                       # stacked PC
            psp + 0x14: 0x08000201,                       # stacked LR
        }
        cortex_m_target(dbg, mem, {"MSP": 0x20008000, "PSP": psp, "LR": 0xFFFFFFFD})
        data = call("analyze_fault")
        assert data["arch"] == "cortex-m"
        assert data["active_exception"] == "HardFault"
        flags = [c["flag"] for c in data["causes"]]
        assert flags == ["FORCED", "PRECISERR"]
        assert data["fault_address"] == {"mmfar": None, "bfar": "0xdeadbeef"}
        assert data["stack"] == {"pointer": hex(psp), "which": "PSP", "fp_frame": False}
        assert data["stacked_frame"]["pc"] == "0x8000123"
        assert data["notes"] == []

    def test_cortex_m_msp_fp_frame(self, dbg):
        cortex_m_target(dbg, {emb.SCB_REGS["CFSR"]: 1 << 17},
                        {"MSP": 0x20008000, "LR": 0xFFFFFFE9})
        data = call("analyze_fault", {"arch": "cortex-m"})
        assert data["stack"]["which"] == "MSP"
        assert data["stack"]["fp_frame"] is True
        assert data["causes"][0]["flag"] == "INVSTATE"

    def test_cortex_m_lr_overwritten_note_and_override(self, dbg):
        cortex_m_target(dbg, {0x20000100 + 0x18: 0x1234},
                        {"MSP": 0x20008000, "LR": 0x08000555})
        data = call("analyze_fault", {"arch": "cortex-m", "stack_pointer": "0x20000100"})
        assert any("EXC_RETURN" in n for n in data["notes"])
        assert any("No fault status" in n for n in data["notes"])
        assert data["stacked_frame"]["pc"] == "0x1234"

    def test_aarch64_data_abort(self, dbg):
        esr = (0x25 << 26) | (1 << 25) | (1 << 6) | 0x07
        fnc_map(dbg, {"Register(ESR_EL1)": esr, "Register(FAR_EL1)": 0x10,
                      "Register(ELR_EL1)": 0xFFFF000000081000})
        data = call("analyze_fault")
        assert data["arch"] == "aarch64"
        assert data["exception_class"]["ec"] == "0x25"
        assert data["fault_status"]["meaning"].startswith("Translation fault, level 3")
        assert data["access"] == "write"
        assert data["far"] == "0x10"

    def test_aarch64_explicit_values(self, dbg):
        fnc_map(dbg, {})
        data = call("analyze_fault", {"arch": "aarch64", "esr": "0x56000000"})
        assert data["exception_class"]["meaning"] == "SVC in AArch64"
        assert "fault_status" not in data

    def test_auto_detect_failure(self, dbg):
        fnc_map(dbg, {})
        assert "arch" in call_error("analyze_fault")["message"]

    @pytest.mark.parametrize("fsc,text", [
        (0x00, "Address size fault, level 0"),
        (0x05, "Translation fault, level 1"),
        (0x0B, "Access flag fault, level 3"),
        (0x0E, "Permission fault, level 2"),
        (0x10, "Synchronous external abort"),
        (0x21, "Alignment fault"),
        (0x3F, "Fault status code 0x3f"),
    ])
    def test_decode_fsc(self, fsc, text):
        assert emb.decode_fsc(fsc).startswith(text)


# ─────────────────────────────────────────────────────────────────────────────
# Multi-core
# ─────────────────────────────────────────────────────────────────────────────

class TestCores:
    def test_list_with_core_number(self, dbg):
        fnc_map(dbg, {"CORE.NUMBER()": 2, "CORE()": 1,
                      "sYmbol.FUNCTION(D:0x100)": "main",
                      "sYmbol.FUNCTION(D:0x200)": "idle"})
        dbg.register.read.side_effect = lambda name, core: SimpleNamespace(
            value=0x100 * (core + 1))
        data = call("list_cores")
        assert data["count"] == 2
        assert data["current"] == 1
        assert data["cores"] == [{"core": 0, "pc": "0x100", "function": "main"},
                                 {"core": 1, "pc": "0x200", "function": "idle"}]

    def test_probe_stops_at_first_missing_core(self, dbg):
        fnc_map(dbg, {})

        def read(name, core):
            if core >= 3:
                raise RuntimeError("invalid core")
            return SimpleNamespace(value=core)

        dbg.register.read.side_effect = read
        data = call("list_cores")
        assert data["count"] == 3

    def test_select_core(self, dbg):
        fnc_map(dbg, {"Register(PC)": 0x40})
        data = call("select_core", {"core": 2})
        assert cmds(dbg) == ["CORE.select 2"]
        assert data["core"] == 2
        assert data["pc"] == "0x40"


# ─────────────────────────────────────────────────────────────────────────────
# Breakpoints & watchpoints
# ─────────────────────────────────────────────────────────────────────────────

class TestAdvancedBreakpoints:
    def test_full_options(self, dbg):
        dbg.symbol.query_by_name.return_value = SimpleNamespace(address="P:0x8000")
        data = call("set_advanced_breakpoint", {
            "location": "uart_isr", "impl": "onchip",
            "hll_condition": "rx_count > 10 && err",
            "count": 3, "command": "PRINT Register(R0)", "resume": True,
            "task": "rx_task",
        })
        assert cmds(dbg) == [(
            'Break.Set uart_isr /Program /Onchip /VarCONDition (rx_count > 10 && err) '
            '/COUNT 3. /CMD "PRINT Register(R0)" /RESUME /TASK "rx_task"'
        )]
        assert data["address"] == "P:0x8000"

    def test_practice_condition_already_parenthesised(self, dbg):
        call("set_advanced_breakpoint", {"location": "0x100", "type": "write",
                                         "condition": "(Register(R0)==5)", "disabled": True})
        assert cmds(dbg) == ["Break.Set 0x100 /Write /CONDition (Register(R0)==5) /DISable"]

    def test_rejects_both_conditions(self, dbg):
        data = call_error("set_advanced_breakpoint",
                          {"location": "f", "condition": "1", "hll_condition": "1"})
        assert "either" in data["message"]

    def test_rejects_quoted_command(self, dbg):
        assert "quotes" in call_error("set_advanced_breakpoint",
                                      {"location": "f", "command": 'PRINT "x"'})["message"]

    def test_watch_variable_with_value(self, dbg):
        call("set_watchpoint", {"variable": "g_state", "value": "3"})
        assert cmds(dbg) == ["Var.Break.Set g_state /Write /VarCONDition (g_state==3)"]

    def test_watch_address_range_with_value(self, dbg):
        call("set_watchpoint", {"address": "0x20000010", "size": 2,
                                "access": "readwrite", "value": "0xFFFF"})
        assert cmds(dbg) == [(
            "Break.Set 0x20000010++0x1 /ReadWrite /Onchip "
            "/CONDition (Data.Word(D:0x20000010)==0xFFFF)"
        )]

    def test_watch_single_byte_keeps_class(self, dbg):
        call("set_watchpoint", {"address": "SD:0x10", "size": 1, "access": "read"})
        assert cmds(dbg) == ["Break.Set SD:0x10 /Read /Onchip"]

    def test_watch_requires_exactly_one_target(self, dbg):
        assert "exactly one" in call_error("set_watchpoint")["message"]
        assert "exactly one" in call_error("set_watchpoint",
                                           {"variable": "a", "address": "0x1"})["message"]


# ─────────────────────────────────────────────────────────────────────────────
# Variable inspection
# ─────────────────────────────────────────────────────────────────────────────

class TestParseAggregate:
    def test_nested_struct_and_array(self):
        text = "(id = 7, pos = (x = 1, y = -2), buf = (1, 2, 3), name = \"a, b\")"
        assert emb.parse_aggregate(text, 3) == {
            "id": "7",
            "pos": {"x": "1", "y": "-2"},
            "buf": ["1", "2", "3"],
            "name": "\"a, b\"",
        }

    def test_depth_limit_keeps_text(self):
        text = "(a = (b = 1))"
        assert emb.parse_aggregate(text, 1) == {"a": "(b = 1)"}

    @pytest.mark.parametrize("text", ["42", "(a) + (b)", "", "(a = 1, 2)"])
    def test_non_aggregates_returned_unchanged(self, text):
        assert emb.parse_aggregate(text, 3) == text

    def test_braces(self):
        assert emb.parse_aggregate("{a = 1}", 2) == {"a": "1"}


class TestInspectVariable:
    def test_struct_members(self, dbg):
        fnc_map(dbg, {
            "Var.TYPEOF(cfg)": "struct config",
            "Var.STRing(cfg)": "(baud = 115200, parity = 0)",
            "Var.SIZEOF(cfg)": 8,
            "Var.ADDRESS(cfg)": "D:0x20000000",
        })
        data = call("inspect_variable", {"expression": "cfg"})
        assert data["type"] == "struct config"
        assert data["size"] == 8
        assert data["address"] == "D:0x20000000"
        assert data["members"] == {"baud": "115200", "parity": "0"}

    def test_scalar_has_no_members(self, dbg):
        fnc_map(dbg, {"Var.TYPEOF(x)": "int", "Var.STRing(x)": "5"})
        data = call("inspect_variable", {"expression": "x"})
        assert data["value"] == "5"
        assert "members" not in data

    def test_invalid_expression_errors(self, dbg):
        fnc_map(dbg, {}, default_exc=RuntimeError("symbol not found"))
        data = call_error("inspect_variable", {"expression": "nope"})
        assert "symbol" in data["message"].lower()


# ─────────────────────────────────────────────────────────────────────────────
# Coverage, profiling, output
# ─────────────────────────────────────────────────────────────────────────────

class TestCoverage:
    def test_add_then_lists(self, dbg):
        set_windows(dbg, {"COVerage.ListFunc": "main 100%"})
        data = call("coverage", {"action": "add"})
        assert cmds(dbg) == ["COVerage.ADD"]
        assert data["text"] == "main 100%"

    def test_init_does_not_capture(self, dbg):
        data = call("coverage", {"action": "init"})
        assert data == {"action": "init", "command": "COVerage.Init"}
        dbg._get_window_content.assert_not_called()

    def test_list_modules(self, dbg):
        set_windows(dbg, {"COVerage.ListModule": "uart.c 50%"})
        assert call("coverage", {"view": "modules"})["text"] == "uart.c 50%"


class TestProfile:
    def _run(self, dbg, state, args=None):
        dbg.get_state.return_value = state
        fnc_map(dbg, {"Register(PC)": 0x10})
        set_windows(dbg, {"PERF.ListFunc": "main 60%\nidle 40%"})
        with patch("lauterbachdebugger_mcp.embedded.asyncio.sleep") as sleep:
            async def _noop(_):
                return None
            sleep.side_effect = _noop
            return call("profile", args or {}), sleep

    def test_halted_target_started_and_stopped(self, dbg):
        data, sleep = self._run(dbg, 2, {"duration": 0.5, "method": "stopandgo"})
        assert cmds(dbg) == ["PERF.RESet", "PERF.METHOD StopAndGo", "PERF.Mode PC",
                             "PERF.Arm", "PERF.OFF"]
        dbg.go.assert_called_once()
        dbg.break_.assert_called_once()
        sleep.assert_called_once_with(0.5)
        assert data["target_restarted"] is True
        assert data["halted_at"]["pc"] == "0x10"
        assert "main" in data["text"]

    def test_running_target_left_running(self, dbg):
        data, _ = self._run(dbg, 1)
        dbg.go.assert_not_called()
        dbg.break_.assert_not_called()
        assert "halted_at" not in data

    def test_duration_clamped(self, dbg):
        _, sleep = self._run(dbg, 1, {"duration": 999})
        sleep.assert_called_once_with(60.0)

    def test_mode_pc_failure_tolerated(self, dbg):
        dbg.cmd.side_effect = lambda c: (_ for _ in ()).throw(RuntimeError("x")) \
            if c == "PERF.Mode PC" else None
        data, _ = self._run(dbg, 1)
        assert data["method"] == "snoop"


class TestReadOutput:
    def test_term_tail(self, dbg):
        set_windows(dbg, {"TERM.view": "\n".join(f"log{i}" for i in range(5))})
        data = call("read_output", {"max_lines": 2})
        assert data["text"] == "log3\nlog4"

    def test_named_area(self, dbg):
        calls = set_windows(dbg, {"AREA.view MYAREA": "hello"})
        assert call("read_output", {"source": "area", "name": "MYAREA"})["text"] == "hello"
        assert calls[0][0] == "AREA.view MYAREA"

    def test_bad_source(self, dbg):
        assert "source" in call_error("read_output", {"source": "uart"})["message"]
