# Vision: Profiling & Analysis for the TRACE32 MCP Server

> Status: **draft vision**. No code yet. Builds on PR #3 (embedded-debugging
> tools), which must be validated on hardware first.

## 1. The goal in one sentence

Let an AI assistant answer **"where does the time go, is timing met, and what
got worse?"** using evidence measured on the real target, with a few tool
calls and compact answers.

## 2. Questions we want answered

| Question a firmware engineer asks | Today (after PR #3) | Target |
|---|---|---|
| Which functions burn the CPU? | `profile` returns raw `PERF.ListFunc` text | Top-N table with % and sample count, per core and per task |
| How long does `control_loop()` take, worst case? | Not possible without manual scripting | `function_timing` → min / avg / max / count, from trace or cycle counter |
| Is task X missing its deadline? What's the CPU load per task? | Not possible | `task_load` → per-task runtime %, activations, max response time |
| How often does ISR Y fire, and what's its latency? | Not possible | `interrupt_stats` → rate, min/max duration, nesting |
| Time between event A and event B (e.g. IRQ → handler done)? | Not possible | `measure_interval(a, b)` → distribution |
| Did build N+1 get slower? | Not possible | `compare_profiles(baseline, current)` → regressions ranked |
| How close is each stack to overflowing? | `list_tasks(include_stack)` text | `stack_usage` → high-water mark and % per task/MSP |
| Where does flash/RAM go? | Not possible | `memory_footprint` → size per section/module/symbol, offline from the ELF |
| Which code never ran in the test? | `coverage` returns raw text | Structured coverage % per function/module, list of untested functions |
| Why is it slow: cache, stalls, memory? | Not possible | `hw_counters` → CPI, LSU, exceptions, sleep (DWT/PMU) |

## 3. Design principles

1. **Structured, not text blobs.** Read TRACE32 windows in **CSV** (PR #3 already
   passes `format=CSV` through `T32_GetWindowContent`) and return rows the LLM
   can rank and compare. Keep raw text only as a fallback.
2. **Bounded output.** Every analysis tool takes `top`/`threshold`, sorts
   results, and reports what it left out (`omitted: 412 functions < 0.5 %`).
   Target: a hotspot answer in **< 2 k tokens**.
3. **Say how a number was measured.** Every result is tagged with its
   `method` (`sampled`, `traced`, `cycle-counter`, `breakpoint`), whether the
   measurement was `intrusive`, and how many samples it rests on. The LLM must
   not treat a 50-sample stop-and-go profile like a full trace.
4. **Adapt to the hardware.** Detect once what the probe and core can do,
   then pick the best method automatically. Explain when a capability is
   missing instead of failing with an obscure command error.
5. **Non-intrusive by default.** Intrusive methods (StopAndGo, conditional
   breakpoints, stack painting) need an explicit flag and are reported as such.
6. **Reproducible.** Save every profile/measurement locally as JSON with
   build ID, method and timestamp so later runs can be compared.

## 4. Capability tiers

Not every setup has a trace port. The feature set must still work on a plain
debug probe and get better as hardware allows.

```mermaid
flowchart LR
    T0["Tier 0: any probe<br/>(JTAG/SWD, no trace)"]
    T1["Tier 1: on-chip trace<br/>(ETB/ETF/TMC buffer)"]
    T2["Tier 2: off-chip trace<br/>(PowerTrace / CombiProbe)"]
    T0 --> T1 --> T2
    T0 -.- A0["StopAndGo PC sampling<br/>DWT cycle counter<br/>breakpoint hit counts<br/>stack painting<br/>ELF size analysis"]
    T1 -.- A1["short exact timing windows<br/>function stats on short runs<br/>small call trees"]
    T2 -.- A2["long-run function timing / WCET<br/>task & ISR timing<br/>full code coverage<br/>regression baselines"]
```

`profiling_capabilities` (Phase 1) detects the tier and returns which tools and
methods are available, so the LLM picks the right path in one call.

## 5. Proposed tools

### Phase 1: Foundation (structured data + Tier 0)

| Tool | Purpose | How (to be validated on hardware) |
|---|---|---|
| `profiling_capabilities` | Detect tier: trace method, PERF availability, DWT/PMU presence, cores, RTOS awareness | Try `Trace.METHOD`/`Trace.SIZE()`, read `DWT_CTRL` (0xE0001000, NOCYCCNT bit), `CORE.NUMBER()`, `TASK.CONFIG()`; cache the result |
| `window_table` *(helper)* | Turn any window into rows/columns | `T32_GetWindowContent(..., CSV)` → `csv` module → typed rows |
| `profile` **v2** | Hotspots as a ranked table, `by=function\|task\|module`, `per_core` | `PERF.ListFunc` / `PERF.ListTASK` in CSV; method auto-picked by tier |
| `measure_cycles` | Cycles/µs between two locations on *any* Cortex-M3+ without trace | Enable `DEMCR.TRCENA` (0xE000EDFC bit 24) + `DWT_CTRL.CYCCNTENA`; break at start → zero `DWT_CYCCNT` (0xE0001004) → break at end → read; repeat N times → min/avg/max. Convert with core clock (user-supplied or `SYStem.CLOCK`) |
| `stack_usage` | High-water mark per task stack and MSP | Use RTOS stack coverage when available (`TASK.STacK`); otherwise opt-in painting: fill the free stack with a pattern, run, scan |
| `memory_footprint` | Flash/RAM by section, module and largest symbols | **Offline**: parse the ELF locally (`pyelftools`), no target needed. Optional `budget` to flag overruns |

### Phase 2: Timing analysis (Tier 1/2) + comparison

| Tool | Purpose | How |
|---|---|---|
| `function_timing` | min/avg/max/count, gross vs net time for named functions | `Trace.STATistic.Func` (CSV), filtered; Tier 0 falls back to `measure_cycles` |
| `task_load` | CPU % per task, activations, max runtime, task switches | Trace task statistics (`Trace.STATistic.TASK`-family; exact command TBD per RTOS) or PERF task mode |
| `interrupt_stats` | Rate, duration and nesting per ISR | Trace function stats filtered to vector-table handlers (handler list from the ELF) |
| `measure_interval` | Distribution of time between event A and event B | Trace search/statistics between two addresses; Tier 0: two breakpoints + cycle counter |
| `call_tree` | Hot paths as a pruned tree (`min_percent`) | `Trace.STATistic.TREE` in CSV → tree → prune |
| `save_profile` / `compare_profiles` | Store results as baselines; rank regressions/improvements | JSON in `~/.cache/lauterbach-t32-mcp/profiles/`, exposed as MCP resources `trace32://profiles/<id>` |
| `coverage` **v2** | Structured coverage % and list of untested functions | `COVerage.ListFunc` in CSV |

### Phase 3: Deeper insight + MCP integration

| Item | Purpose |
|---|---|
| `hw_counters` | DWT CPICNT/EXCCNT/SLEEPCNT/LSUCNT/FOLDCNT (0xE0001008–0xE0001018) on Cortex-M; PMU events (cache misses, branch mispredicts) on Cortex-A/R |
| MCP **prompts** | `performance-triage`, `deadline-check`, `regression-hunt`, `stack-audit`: guided workflows that chain the tools |
| **Progress notifications** | Long profiling/trace runs report progress and can be cancelled |
| Multi-core load balance | Per-core utilization side by side; flag idle vs saturated cores |
| `explain_hotspot` | Combine the hottest function with source lines, disassembly and counters into one evidence pack |

## 6. Example: what a session should look like

> **User:** "Our 1 kHz control loop sometimes misses its deadline."

1. `profiling_capabilities` → Tier 0, Cortex-M7, DWT present, FreeRTOS loaded.
2. `measure_cycles(start="control_loop", end="control_loop_exit", runs=200)`
   → avg 612 µs, **max 1 140 µs**, method `cycle-counter`, non-intrusive timing.
3. `task_load` → `logger_task` takes 31 % at a higher priority than expected.
4. `profile(by=function, top=5)` → `vsnprintf` 22 % called from `logger_task`.
5. Answer: *"The loop's worst case exceeds 1 ms when `logger_task` formats
   strings at higher priority. Lower its priority or move formatting out
   of the hot path."* Every number in it carries its method and sample count.

Target: **≤ 6 tool calls, < 6 k tokens of tool output.**

## 7. Hardware validation plan

This doubles as the checklist for PR #3. `profiling_capabilities` will run
each probe command and report what works, so one call on a real target tells
us which assumptions hold.

- [ ] `T32_GetWindowContent` with `CSV` for `PERF.ListFunc`, `Trace.STATistic.Func`, `COVerage.ListFunc`: confirm column headers
- [ ] `PERF.METHOD Snoop` vs `StopAndGo` availability on the test core
- [ ] `Trace.FIRST()` / `Trace.LAST()` / `Trace.RECORDS()` names
- [ ] DWT cycle counter readable/writable through `D:` (or `E:`/`AD:`) access while halted
- [ ] RTOS task statistics command name for the RTOS in use
- [ ] Clock source for cycle→time conversion (`SYStem.CLOCK` or user-supplied)

## 8. Non-goals (for now)

- Replacing the TRACE32 GUI's charts. We return data; the client can plot it.
- Energy/power profiling (needs PowerProbe/PowerIntegrator hardware). Revisit later.
- Changing target firmware automatically (instrumentation, ITM printf).
  Stack painting is the only target-memory write, and it is opt-in.

## 9. Open questions

1. **Hardware:** which probe (PowerDebug only, or PowerTrace/CombiProbe) and
   which cores (Cortex-M? A? R? RISC-V?) will this be tested on? This decides
   whether Phase 1 or Phase 2 brings the most value first.
2. **Priority:** CPU hotspots, deadline/WCET checks, or memory/stack budgets?
3. **Baselines:** keep saved profiles only locally, or support a shared folder
   for CI/regression use?
4. **Clock:** is the core clock reliably known from TRACE32, or must users
   configure it (`--core-clock-hz`)?

## 10. Proposed delivery

| PR | Content | Depends on |
|---|---|---|
| this PR (draft) | Vision document, then the Phase 1 code on the same branch | PR #3 merged and validated |
| next | Phase 2 timing + comparison | Phase 1 + a trace-capable setup |
| later | Phase 3 counters, prompts, progress | Phase 2 |
