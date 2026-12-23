import os
import re
import json
import subprocess
import time
import uuid
import functools
from datetime import datetime, timezone

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
JOBS_DIR = os.path.join(PROJECT_ROOT, "jobs")
MAPLEF_TEMPLATE = os.path.join(PROJECT_ROOT, "mapLEF.tcl")

DEFAULT_TLEF = os.path.expanduser(
    "~/Desktop/Projects2/OpenROAD-flow-scripts/flow/platforms/sky130hd/lef/sky130_fd_sc_hd.tlef"
)
DEFAULT_LEF = os.path.expanduser(
    "~/Desktop/Projects2/OpenROAD-flow-scripts/flow/platforms/sky130hd/lef/sky130_fd_sc_hd_merged.lef"
)
DEFAULT_LIBERTY = os.path.expanduser(
    "~/Desktop/Projects2/OpenROAD-flow-scripts/flow/platforms/sky130hd/lib/sky130_fd_sc_hd__tt_025C_1v80.lib"
)
OPENROAD_FLOW_SCRIPTS_ROOT = os.path.expanduser("~/Desktop/Projects2/OpenROAD-flow-scripts")
PLATFORMS_DIR = os.path.join(OPENROAD_FLOW_SCRIPTS_ROOT, "flow", "platforms")

# Resolve the real `openroad` executable rather than assuming it's on PATH:
# an OPENROAD_BIN env var wins if set, otherwise fall back to this locally
# built standalone OpenROAD checkout (a separate build from
# OpenROAD-flow-scripts/tools/OpenROAD, which is source-only here), otherwise
# fall back to the bare 'openroad' command name (works if it's ever put on
# PATH, and gives a clear "not found" error either way).
_LOCAL_OPENROAD_BUILD = os.path.expanduser("~/Desktop/Projects2/OpenROAD/build/bin/openroad")
DEFAULT_OPENROAD_BIN = (
    os.environ.get("OPENROAD_BIN")
    or (_LOCAL_OPENROAD_BUILD if os.path.exists(_LOCAL_OPENROAD_BUILD) else "openroad")
)

# Same resolution pattern for `yosys`: a YOSYS_BIN env var wins if set,
# otherwise this locally built standalone yosys checkout, otherwise the bare
# 'yosys' command name.
_LOCAL_YOSYS_BUILD = os.path.expanduser("~/Desktop/Projects2/yosys/build/yosys")
DEFAULT_YOSYS_BIN = (
    os.environ.get("YOSYS_BIN")
    or (_LOCAL_YOSYS_BUILD if os.path.exists(_LOCAL_YOSYS_BUILD) else "yosys")
)

# Same resolution pattern for `klayout` (used by klayout_agent's GDS export
# via OpenROAD-flow-scripts' def2stream.py): a KLAYOUT_BIN env var wins if
# set, otherwise the confirmed system install, otherwise the bare 'klayout'
# command name (works if it's ever put on PATH elsewhere).
_SYSTEM_KLAYOUT_BUILD = "/usr/bin/klayout"
DEFAULT_KLAYOUT_BIN = (
    os.environ.get("KLAYOUT_BIN")
    or (_SYSTEM_KLAYOUT_BUILD if os.path.exists(_SYSTEM_KLAYOUT_BUILD) else "klayout")
)

# Cap on how much raw tool stdout/stderr is returned directly to the LLM. Large
# designs (e.g. picorv32) can produce hundreds of thousands of tokens of Yosys/
# OpenROAD debug output; returning all of it verbatim as a tool result blows up
# the conversation's context on every subsequent turn (worse once sessions are
# resumable, since it never gets discarded). The full untruncated content is
# always persisted to disk (jobs/<job_id>.log) regardless of this cap, so
# get_synthesis_stats(job_id=...) still parses exact numbers from the complete
# log -- only what's shown to the LLM directly is bounded.
LLM_PREVIEW_CHARS = 8000

def _truncate_for_llm(text: str, max_chars: int = LLM_PREVIEW_CHARS) -> str:
    if len(text) <= max_chars:
        return text
    omitted = len(text) - max_chars
    return (
        f"[... {omitted} characters omitted here to avoid blowing up context; "
        f"the complete output is on disk -- use get_synthesis_stats(job_id=...) "
        f"for exact numbers rather than reading this preview ...]\n"
        + text[-max_chars:]
    )

def _resolve_output_filename(output_name: str, default_name: str) -> str:
    """
    Resolve the filename to write a generated netlist to. If output_name is
    given, use it (stripped to just a basename -- no directory components, so
    a caller can never write outside the intended out/ dir this way -- and
    given a '.v' extension if it doesn't already have one). Otherwise fall
    back to default_name.
    """
    if not output_name or not output_name.strip():
        return default_name
    name = os.path.basename(output_name.strip())
    if not name:
        return default_name
    if not name.lower().endswith(".v"):
        name += ".v"
    return name

_STAT_MODULE_HEADER_RE = re.compile(r'^=== (\S+) ===\s*$', re.MULTILINE)
# Area column can be plain decimal (6.256) or scientific notation (7.57E+04) for
# large designs.
_AREA_RE = r'[\d.]+(?:[eE][+-]?\d+)?'
# Plain `stat`:          "<count> <label>"                e.g. "7446 wires"
# Liberty `stat -liberty`: "<count>  [<area>|-]  <label>" e.g. "6        - wires", "6691 7.57E+04 cells"
_STAT_SUMMARY_RE = re.compile(
    r'^(\d+)\s+(?:' + _AREA_RE + r'|-)?\s*(wires|wire bits|public wires|public wire bits|'
    r'memories|memory bits|processes|ports|port bits|cells)$'
)
# Plain: "<count>   $cellname"; liberty: "<count>   <area>   <cellname>" (no '$' prefix)
_STAT_CELL_RE = re.compile(r'^(\d+)\s+(?:' + _AREA_RE + r'\s+)?(\S+)$')

# sky130_fd_sc_hd liberty cell function-name prefixes (after stripping the
# "sky130_fd_sc_hd__" library prefix and "_<drive_strength>" suffix). Confirmed
# against the actual .lib cell list — "dl" alone is NOT used since it also
# matches non-sequential delay cells (dlygate*, dlymetal*).
_LIBERTY_FF_PREFIXES = ("df", "sdf", "edf")
_LIBERTY_LATCH_PREFIXES = ("dlx", "dlr", "dlclkp", "sdlclkp")

def _classify_stat_cell(cell_name: str) -> tuple[bool, bool]:
    """
    Returns (is_dff, is_latch) for a cell type name from a Yosys `stat` block.
    Handles Yosys's generic internal cells ($_DFF_P_, $dff, $_DLATCH_*, ...) via
    substring match, and sky130_fd_sc_hd liberty cell names (dfxtp/sdfxtp/edfxtp
    = DFF, dlxtp/dlrtp/dlclkp/sdlclkp = latch) via known prefixes. Other cell
    libraries' naming conventions may not be recognized.
    """
    upper = cell_name.upper()
    if "DFF" in upper:
        return True, False
    if "LATCH" in upper:
        return False, True

    base = cell_name.rsplit("__", 1)[-1]
    base = re.sub(r'_\d+$', '', base).lower()
    if base.startswith(_LIBERTY_FF_PREFIXES):
        return True, False
    if base.startswith(_LIBERTY_LATCH_PREFIXES):
        return False, True

    return False, False

# Dictionary to keep track of active background jobs: job_id -> (proc, log_file, log_path)
ACTIVE_JOBS = {}

SESSION_LOG_FILENAME = "session_log.json"

def record_session_files(workdir: str, **fields) -> dict:
    """
    Merge fields into <workdir>/session_log.json -- a persistent, tool-written
    (never LLM-written) record of which real files this session has actually
    used: RTL source, synthesized/mapped netlist, liberty/tlef/lef library
    files, SDC, and other significant generated artifacts. Written directly
    by the tool functions themselves (run_yosys_synthesis,
    openroad_agent's load_design, ...) right after
    each one succeeds, so it survives independently of whether the LLM
    remembered to report a path correctly -- same rationale as openroad_agent's
    own or_state.json checkpoint tracking. None-valued fields are dropped
    rather than overwriting a previously recorded real value with nothing.
    Readable later via the ordinary read_file tool (it lives inside workdir,
    same as any other file).
    """
    path = os.path.join(workdir, SESSION_LOG_FILENAME)
    log = {}
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            log = json.load(f)
    log.update({k: v for k, v in fields.items() if v is not None})
    os.makedirs(workdir, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(log, f, indent=2)
    return log

def resolve_and_validate_path(path: str, workdir: str) -> str:
    """
    Resolve path and validate that it is within the workdir boundary.
    Raises ValueError if path lies outside the workdir.
    """
    abs_workdir = os.path.realpath(workdir)
    if os.path.isabs(path):
        abs_path = os.path.realpath(path)
    else:
        abs_path = os.path.realpath(os.path.join(abs_workdir, path))
    
    if abs_path == abs_workdir or abs_path.startswith(abs_workdir + os.sep):
        return abs_path
    raise ValueError(f"Access denied: path '{path}' is outside of workdir '{workdir}'")

def run_shell_async(command: str, cwd: str, workdir: str) -> dict:
    """
    Launch a shell command asynchronously, with stdout/stderr logged to jobs/<job_id>.log.
    """
    abs_cwd = resolve_and_validate_path(cwd, workdir)
    os.makedirs(JOBS_DIR, exist_ok=True)
    job_id = str(uuid.uuid4())
    log_path = os.path.join(JOBS_DIR, f"{job_id}.log")
    
    log_file = open(log_path, "w", encoding="utf-8")
    
    proc = subprocess.Popen(
        command,
        shell=True,
        cwd=abs_cwd,
        stdout=log_file,
        stderr=subprocess.STDOUT,
        close_fds=True,
    )
    
    ACTIVE_JOBS[job_id] = (proc, log_file, log_path)
    return {"job_id": job_id}

def check_job(job_id: str, workdir: str) -> dict:
    """
    Check the status of an asynchronous job. Sleep 1s to prevent busy-spinning.
    While running, returns a tail of the log. Once the job is done or failed,
    also returns the full log content (job logs live outside any agent's
    workdir, so this is the only way to retrieve them).
    """
    time.sleep(1)
    log_path = os.path.join(JOBS_DIR, f"{job_id}.log")

    if job_id not in ACTIVE_JOBS:
        if os.path.exists(log_path):
            status = "done"
        else:
            raise ValueError(f"Job ID '{job_id}' not found.")
    else:
        proc, log_file, _ = ACTIVE_JOBS[job_id]
        poll = proc.poll()
        if poll is None:
            status = "running"
        else:
            try:
                log_file.close()
            except Exception:
                pass

            if proc.returncode == 0:
                status = "done"
            else:
                status = "failed"

    log_tail = ""
    full_log = None
    if os.path.exists(log_path):
        try:
            with open(log_path, "r", encoding="utf-8", errors="replace") as f:
                content = f.read()
            log_tail = "".join(content.splitlines(keepends=True)[-60:])
            if status in ("done", "failed"):
                full_log = content
        except Exception as e:
            log_tail = f"Error reading log: {str(e)}"

    result = {
        "status": status,
        "log_tail": log_tail,
    }
    if full_log is not None:
        result["log"] = full_log
    return result

def parse_yosys_stat(log_text: str) -> dict:
    """
    Parse the last `=== <module> ===` block produced by Yosys's `stat` command
    into exact, structured counts. Deterministic regex parsing — no LLM
    guessing about cell/DFF/latch counts.
    """
    headers = list(_STAT_MODULE_HEADER_RE.finditer(log_text))
    if not headers:
        raise ValueError(
            "No Yosys 'stat' output found in log (expected a '=== <module> ===' "
            "block). Make sure the yosys command includes the 'stat' pass."
        )

    last_header = headers[-1]
    module_name = last_header.group(1)

    lines = log_text[last_header.end():].splitlines()
    block_lines = []
    started = False
    for line in lines:
        stripped = line.strip()
        if not started:
            if stripped == "":
                continue
            started = True
        if stripped == "":
            break
        block_lines.append(stripped)

    summary = {}
    cell_types = {}
    for stripped in block_lines:
        if stripped.startswith("+") or stripped.startswith("|"):
            continue
        m = _STAT_SUMMARY_RE.match(stripped)
        if m:
            summary[m.group(2)] = int(m.group(1))
            continue
        m = _STAT_CELL_RE.match(stripped)
        if m:
            cell_types[m.group(2)] = int(m.group(1))

    dff_count = 0
    latch_count = 0
    for name, count in cell_types.items():
        is_dff, is_latch = _classify_stat_cell(name)
        if is_dff:
            dff_count += count
        elif is_latch:
            latch_count += count

    return {
        "module": module_name,
        "wires": summary.get("wires"),
        "wire_bits": summary.get("wire bits"),
        "public_wires": summary.get("public wires"),
        "public_wire_bits": summary.get("public wire bits"),
        "ports": summary.get("ports"),
        "port_bits": summary.get("port bits"),
        "total_cells": summary.get("cells"),
        "cell_types": cell_types,
        "dff_count": dff_count,
        "latch_count": latch_count,
        "purely_combinational": dff_count == 0 and latch_count == 0,
    }

def get_synthesis_stats(workdir: str, job_id: str = None, log_text: str = None) -> dict:
    """
    Return exact synthesis statistics parsed from Yosys 'stat' output (cell
    counts by type, DFF/latch counts, purely_combinational). Accepts exactly
    one of:
      - job_id: reads a completed job's log by id (works for both
        run_yosys_synthesis's and run_shell_async's job_id, since both write
        to jobs/<job_id>.log). Preferred.
      - log_text: parses raw log text passed directly, for callers with no
        job_id available.
    Requires the underlying yosys command to have run the 'stat' pass. Use
    this instead of reading/eyeballing the raw log for these numbers.
    """
    if (job_id is None) == (log_text is None):
        raise ValueError("Provide exactly one of 'job_id' or 'log_text'.")

    if job_id is not None:
        log_path = os.path.join(JOBS_DIR, f"{job_id}.log")
        if not os.path.exists(log_path):
            raise ValueError(f"Job ID '{job_id}' not found.")
        with open(log_path, "r", encoding="utf-8", errors="replace") as f:
            content = f.read()
    else:
        content = log_text

    return parse_yosys_stat(content)

def run_yosys_synthesis(verilog_file: str, top_module: str, workdir: str,
                         liberty_file: str = None, tlef_file: str = None,
                         lef_file: str = None, output_name: str = None) -> dict:
    """
    Run the full liberty-aware Yosys synthesis flow synchronously via
    subprocess: read_liberty -lib; read_verilog; hierarchy -check -top; proc;
    opt; fsm; opt; memory; opt; techmap; opt; dfflibmap -liberty;
    abc -liberty; clean; opt; write_verilog; stat -liberty. Never parses the
    output — use get_synthesis_stats for that (via the returned 'job_id', not
    by retyping 'stdout').

    liberty_file is required for dfflibmap/abc tech-mapping and defaults to
    the sky130hd platform liberty (DEFAULT_LIBERTY) if not given -- the
    calling agent should always resolve/confirm a real path first via
    list_available_platforms/list_platform_libraries rather than relying on
    this default silently.

    tlef_file/lef_file are optional (unused by the Yosys script itself --
    Yosys only ever touches the .lib). If BOTH are given, once Yosys succeeds
    this also renders and runs a per-run OpenROAD script (read_lef tlef;
    read_lef lef; read_liberty; read_verilog <netlist>; link_design) to load
    the netlist into floorplan context, same as before -- see the 'openroad'
    field in the result (None if tlef_file/lef_file were omitted, or if the
    Yosys stage failed). If only one of the two is given, it's ignored (both
    are needed to load into OpenROAD) but still recorded to session_log.json.

    output_name optionally names the output netlist file (a '.v' extension is
    added if missing; any directory components are stripped, so it's always
    written under workdir/out/). Defaults to '<top_module>_synth.v'.

    The COMPLETE stdout is persisted to jobs/<job_id>.log, but the 'stdout'
    field in the returned dict is capped at LLM_PREVIEW_CHARS (see
    _truncate_for_llm) — large designs can produce hundreds of thousands of
    tokens of synthesis debug output, which would blow up the conversation's
    context if returned verbatim (especially since sessions are resumable and
    never discard prior tool results). Use get_synthesis_stats(job_id=...) for
    exact numbers from the full log; the truncated 'stdout' here is only a
    preview for quick sanity-checking / debugging failures.
    """
    liberty_file = os.path.expanduser(liberty_file or DEFAULT_LIBERTY)
    if not os.path.exists(liberty_file):
        raise FileNotFoundError(f"liberty_file not found: '{liberty_file}'")

    tlef_file = os.path.expanduser(tlef_file) if tlef_file else None
    lef_file = os.path.expanduser(lef_file) if lef_file else None
    for label, path in (("tlef_file", tlef_file), ("lef_file", lef_file)):
        if path and not os.path.exists(path):
            raise FileNotFoundError(f"{label} not found: '{path}'")

    abs_verilog = resolve_and_validate_path(verilog_file, workdir)
    if not os.path.exists(abs_verilog):
        raise FileNotFoundError(f"Verilog file not found: '{verilog_file}'")

    out_dir = os.path.join(workdir, "out")
    os.makedirs(out_dir, exist_ok=True)
    filename = _resolve_output_filename(output_name, f"{top_module}_synth.v")
    output_netlist = os.path.join(out_dir, filename)

    script = (
        f"read_liberty -lib {liberty_file}; "
        f"read_verilog {abs_verilog}; "
        f"hierarchy -check -top {top_module}; "
        f"proc; opt; fsm; opt; memory; opt; techmap; opt; "
        f"dfflibmap -liberty {liberty_file}; "
        f"abc -liberty {liberty_file}; "
        f"clean; "
        f"opt; "
        f"write_verilog {output_netlist}; "
        f"stat -liberty {liberty_file};"
    )

    proc = subprocess.run(
        [DEFAULT_YOSYS_BIN, "-p", script],
        cwd=workdir,
        capture_output=True,
        text=True,
    )

    os.makedirs(JOBS_DIR, exist_ok=True)
    job_id = str(uuid.uuid4())
    log_path = os.path.join(JOBS_DIR, f"{job_id}.log")
    with open(log_path, "w", encoding="utf-8") as f:
        f.write(proc.stdout)

    success = proc.returncode == 0 and os.path.exists(output_netlist)

    if success:
        record_session_files(
            workdir,
            rtl_file=abs_verilog,
            top_module=top_module,
            liberty_file=liberty_file,
            tlef_file=tlef_file,
            lef_file=lef_file,
            synthesized_netlist=output_netlist,
        )

    result = {
        "success": success,
        "exit_code": proc.returncode,
        "stdout": _truncate_for_llm(proc.stdout),
        "stderr": _truncate_for_llm(proc.stderr),
        "output_netlist": output_netlist,
        "job_id": job_id,
        "openroad": None,
    }

    if success and tlef_file and lef_file:
        with open(MAPLEF_TEMPLATE, "r", encoding="utf-8") as f:
            template_text = f.read()
        rendered_script = _render_maplef_script(
            template_text, tlef_file, lef_file, liberty_file, output_netlist, top_module
        )
        run_script_path = os.path.join(out_dir, "mapLEF_run.tcl")
        with open(run_script_path, "w", encoding="utf-8") as f:
            f.write(rendered_script)

        openroad_proc = subprocess.run(
            [DEFAULT_OPENROAD_BIN, "-no_init", "-exit", run_script_path],
            cwd=workdir,
            capture_output=True,
            text=True,
        )
        result["openroad"] = {
            "success": openroad_proc.returncode == 0,
            "exit_code": openroad_proc.returncode,
            "stdout": _truncate_for_llm(openroad_proc.stdout),
            "stderr": _truncate_for_llm(openroad_proc.stderr),
            "script_used": run_script_path,
        }

    return result

def _render_maplef_script(template_text: str, tlef_file: str, lef_file: str,
                           liberty_file: str, mapped_verilog_path: str, top_module: str) -> str:
    """
    Render a per-run OpenROAD tcl script from the mapLEF.tcl template, substituting
    the tlef/lef/liberty/verilog/top_module lines with the values for this run.
    Any other lines in the template are preserved verbatim (single source of truth
    stays the template file; only the known directive lines are swapped).
    """
    out_lines = []
    tlef_substituted = False
    for line in template_text.splitlines():
        stripped = line.strip()
        if stripped.startswith("read_lef") and not tlef_substituted:
            out_lines.append(f"read_lef {tlef_file}")
            tlef_substituted = True
        elif stripped.startswith("read_lef"):
            out_lines.append(f"read_lef {lef_file}")
        elif stripped.startswith("read_liberty"):
            out_lines.append(f"read_liberty {liberty_file}")
        elif stripped.startswith("read_verilog"):
            out_lines.append(f"read_verilog {mapped_verilog_path}")
        elif stripped.startswith("link_design"):
            out_lines.append(f"link_design {top_module}")
        else:
            out_lines.append(line)
    return "\n".join(out_lines) + "\n"

def list_available_platforms() -> list[str]:
    """
    List standard-cell library platforms actually available under
    OpenROAD-flow-scripts/flow/platforms (e.g. sky130hd, sky130hs, asap7,
    nangate45, gf180, ...). Deterministic directory listing -- use this to
    show the user real, currently-installed options instead of only ever
    offering the sky130hd default.
    """
    if not os.path.isdir(PLATFORMS_DIR):
        return []
    return sorted(
        name for name in os.listdir(PLATFORMS_DIR)
        if name != "common" and os.path.isdir(os.path.join(PLATFORMS_DIR, name))
    )

def list_platform_libraries(platform: str) -> dict:
    """
    List the liberty (.lib), technology LEF (.tlef), and other .lef files
    found under OpenROAD-flow-scripts/flow/platforms/<platform>, so a concrete
    choice (e.g. which corner) can be offered to the user instead of guessing
    or assuming only one file of each type exists.

    tlef_files matches the '.tlef' extension specifically -- sky130hd/sky130hs
    use this reliably, but most other platforms (asap7, nangate45, gf180, ...)
    package their technology LEF as a plain .lef file instead (often with
    'tech' somewhere in the name). This function does not attempt to guess
    which lef_files entry is the technology LEF for those platforms -- when
    tlef_files is empty, the right file must be picked manually from
    lef_files.
    """
    platform_dir = os.path.join(PLATFORMS_DIR, platform)
    if not os.path.isdir(platform_dir):
        available = list_available_platforms()
        raise FileNotFoundError(
            f"Platform '{platform}' not found under {PLATFORMS_DIR}. "
            f"Available platforms: {', '.join(available) if available else '(none found)'}"
        )

    libs, tlefs, lefs = [], [], []
    for dirpath, _, filenames in os.walk(platform_dir):
        for fn in filenames:
            full = os.path.join(dirpath, fn)
            lower = fn.lower()
            if lower.endswith(".tlef"):
                tlefs.append(full)
            elif lower.endswith(".lib"):
                libs.append(full)
            elif lower.endswith(".lef"):
                lefs.append(full)

    return {
        "platform": platform,
        "liberty_files": sorted(libs),
        "tlef_files": sorted(tlefs),
        "lef_files": sorted(lefs),
    }

def read_observations(agent_dir: str) -> str:
    """
    Read this agent type's persistent, cross-session observations log
    (agent_dir/observations.md) -- durable lessons from past runs (errors
    encountered, commands that had to be retried/fixed, gotchas discovered)
    that any future session of this SAME agent, in ANY conversation, should
    know about. Unlike learned_commands.md (scoped to one session's own
    workdir), this file is shared by every session of this agent, forever.
    """
    path = os.path.join(agent_dir, "observations.md")
    if not os.path.exists(path):
        return "(no observations recorded yet)"
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        return _truncate_for_llm(f.read())

def append_observation(text: str, agent_dir: str) -> dict:
    """
    Append a new dated entry to this agent type's persistent observations.md
    (creating it if missing) -- a true append, no read-modify-write needed.
    Use for durable lessons worth remembering across ALL future sessions of
    this agent (e.g. "run_yosys_synthesis failed for X because Y, fixed by
    Z", "a design needed two retries because <reason>"). Do not use this for
    routine per-run facts about one specific run -- that's what
    learned_commands.md (session-local) is for.
    """
    os.makedirs(agent_dir, exist_ok=True)
    path = os.path.join(agent_dir, "observations.md")
    timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    entry = f"\n## {timestamp}\n{text.strip()}\n"
    with open(path, "a", encoding="utf-8") as f:
        f.write(entry)
    return {"ok": True, "path": path}

def read_file(path: str, workdir: str) -> str:
    """
    Read the contents of a file within the workdir. Capped at LLM_PREVIEW_CHARS
    (see _truncate_for_llm) -- a generated netlist (write_verilog output) can be
    hundreds of KB for a large design, and unlike run_yosys_synthesis's
    stdout, there is no separate "full content" record
    for an arbitrary file read this way, so this cap is the only thing standing
    between reading the wrong file and blowing up the conversation's context.
    Use get_synthesis_stats for cell/DFF/latch numbers instead of reading a
    netlist file directly -- there is rarely a good reason to read a full
    generated netlist's text.
    """
    abs_path = resolve_and_validate_path(path, workdir)
    if not os.path.exists(abs_path):
        raise FileNotFoundError(f"File not found: '{path}'")
    if os.path.isdir(abs_path):
        raise IsADirectoryError(f"Cannot read directory as file: '{path}'")
    with open(abs_path, "r", encoding="utf-8", errors="replace") as f:
        return _truncate_for_llm(f.read())

def write_file(path: str, content: str, workdir: str) -> dict:
    """
    Write contents to a file within the workdir.
    """
    abs_path = resolve_and_validate_path(path, workdir)
    os.makedirs(os.path.dirname(abs_path), exist_ok=True)
    with open(abs_path, "w", encoding="utf-8") as f:
        f.write(content)
    return {"ok": True}

def list_dir(path: str, workdir: str) -> list[str]:
    """
    List files and directories in the specified path within the workdir.
    """
    abs_path = resolve_and_validate_path(path, workdir)
    if not os.path.exists(abs_path):
        raise FileNotFoundError(f"Directory not found: '{path}'")
    if not os.path.isdir(abs_path):
        raise NotADirectoryError(f"Not a directory: '{path}'")
    return os.listdir(abs_path)

def get_bound_tools(workdir: str, agent_dir: str = None) -> dict[str, callable]:
    """
    Helper to bind the workdir to all tools, preparing them for the agent loop.

    agent_dir, if given, is the agent type's own stable directory (e.g.
    agents/synth_agent/, NOT the per-session workdir) -- it's where
    observations.md lives, shared across every session of this agent. If
    omitted, read_observations/append_observation are not included.
    """
    tools = {
        "run_shell_async": functools.partial(run_shell_async, workdir=workdir),
        "check_job": functools.partial(check_job, workdir=workdir),
        "run_yosys_synthesis": functools.partial(run_yosys_synthesis, workdir=workdir),
        "get_synthesis_stats": functools.partial(get_synthesis_stats, workdir=workdir),
        "list_available_platforms": list_available_platforms,
        "list_platform_libraries": list_platform_libraries,
        "read_file": functools.partial(read_file, workdir=workdir),
        "write_file": functools.partial(write_file, workdir=workdir),
        "list_dir": functools.partial(list_dir, workdir=workdir),
    }
    if agent_dir:
        tools["read_observations"] = functools.partial(read_observations, agent_dir=agent_dir)
        tools["append_observation"] = functools.partial(append_observation, agent_dir=agent_dir)
    return tools

TOOL_SCHEMAS = [
    {
        "type": "function",
        "function": {
            "name": "run_shell_async",
            "description": "Run a shell command asynchronously in the specified directory. Returns a job_id.",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {
                        "type": "string",
                        "description": "The shell command to run."
                    },
                    "cwd": {
                        "type": "string",
                        "description": "The directory (relative or absolute within workdir) to run the command in."
                    }
                },
                "required": ["command", "cwd"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "check_job",
            "description": "Check the status of an asynchronous job by its job_id. Returns 'log_tail' (last 60 lines) always, and once the job reaches 'done' or 'failed', also returns 'log' with the complete log content. Job logs are not accessible via read_file, so use the 'log' field for full output.",
            "parameters": {
                "type": "object",
                "properties": {
                    "job_id": {
                        "type": "string",
                        "description": "The job ID returned by run_shell_async."
                    }
                },
                "required": ["job_id"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "run_yosys_synthesis",
            "description": (
                "Run the full liberty-aware Yosys synthesis flow synchronously "
                "(read_liberty -lib; read_verilog; hierarchy -check -top; proc; "
                "opt; fsm; opt; memory; opt; techmap; opt; dfflibmap -liberty; "
                "abc -liberty; clean; opt; write_verilog; stat -liberty) and "
                "return exit code plus a stdout/stderr preview (may be truncated "
                "for large designs -- the full log is always available via "
                "job_id) and a 'job_id'. Blocks until finished. Never parses the "
                "output — immediately afterwards, "
                "call get_synthesis_stats(job_id=<the 'job_id' field from this "
                "result>) for exact cell/DFF/latch counts. Do NOT copy/retype the "
                "'stdout' text into another tool call; always use the job_id. "
                "liberty_file defaults to the sky130hd platform liberty if "
                "omitted -- always resolve/confirm the real path first via "
                "list_available_platforms/list_platform_libraries rather than "
                "relying on this default silently. tlef_file/lef_file are "
                "optional and unused by Yosys itself; if BOTH are given, once "
                "Yosys succeeds this also loads the netlist into an OpenROAD "
                "LEF/liberty floorplan context by running a per-run rendering "
                "of mapLEF.tcl (read_lef tlef; read_lef lef; read_liberty; "
                "read_verilog <netlist>; link_design) -- see the 'openroad' "
                "field in the result (null if tlef_file/lef_file were omitted "
                "or the yosys stage failed)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "verilog_file": {
                        "type": "string",
                        "description": "Path to the Verilog source file (relative or absolute within workdir)."
                    },
                    "top_module": {
                        "type": "string",
                        "description": "Name of the top-level module to synthesize."
                    },
                    "liberty_file": {
                        "type": "string",
                        "description": "Absolute path to a .lib liberty file. Omit to use the default sky130hd tt_025C_1v80 corner -- but resolve/confirm the real path via list_available_platforms/list_platform_libraries first."
                    },
                    "tlef_file": {
                        "type": "string",
                        "description": "Absolute path to a .tlef technology LEF file. Optional -- only needed to continue into the OpenROAD load step (must be given together with lef_file)."
                    },
                    "lef_file": {
                        "type": "string",
                        "description": "Absolute path to a merged .lef cell LEF file. Optional -- only needed to continue into the OpenROAD load step (must be given together with tlef_file)."
                    },
                    "output_name": {
                        "type": "string",
                        "description": (
                            "Optional filename for the output netlist (e.g. "
                            "'my_design.v'; '.v' added automatically if omitted). "
                            "Ask the user if they want a specific name; if they "
                            "don't say, omit this and a sensible default "
                            "('<top_module>_synth.v') is used automatically."
                        )
                    }
                },
                "required": ["verilog_file", "top_module"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "list_available_platforms",
            "description": (
                "List standard-cell library platforms actually available under "
                "OpenROAD-flow-scripts/flow/platforms (e.g. sky130hd, sky130hs, "
                "asap7, nangate45, gf180, ...). Call this when confirming which "
                "library the user wants for tech-mapping/LEF work, so you can "
                "show them REAL options instead of only ever offering the "
                "sky130hd default. Deterministic directory listing -- no "
                "arguments needed."
            ),
            "parameters": {"type": "object", "properties": {}}
        }
    },
    {
        "type": "function",
        "function": {
            "name": "list_platform_libraries",
            "description": (
                "List the liberty (.lib), technology LEF (.tlef), and other "
                ".lef files found under OpenROAD-flow-scripts/flow/platforms/"
                "<platform> (get the platform name from list_available_platforms "
                "first). Use the results to show the user concrete choices (e.g. "
                "which corner) rather than guessing there's only one file of "
                "each type, and to get the exact paths to pass as liberty_file/"
                "tlef_file/lef_file to run_yosys_synthesis. Note: tlef_files "
                "will be empty for most platforms other than sky130hd/sky130hs "
                "(they don't use the .tlef extension) -- for those, the "
                "technology LEF must be picked manually from lef_files."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "platform": {
                        "type": "string",
                        "description": "Platform directory name from list_available_platforms, e.g. 'sky130hd'."
                    }
                },
                "required": ["platform"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "read_observations",
            "description": (
                "Read this agent's persistent, cross-session observations log -- "
                "durable lessons from past runs (errors, retries, gotchas) that "
                "any past session of this agent recorded for future sessions. "
                "Call this early when starting a new task, especially before "
                "something that has caused issues before (e.g. LEF mapping), to "
                "check for relevant prior lessons before you start."
            ),
            "parameters": {"type": "object", "properties": {}}
        }
    },
    {
        "type": "function",
        "function": {
            "name": "append_observation",
            "description": (
                "Append a durable, dated lesson to this agent's persistent "
                "cross-session observations log -- for future sessions (in ANY "
                "conversation) to benefit from. Use this when a command had to "
                "be retried or ran into a real error worth remembering (what "
                "happened, why, and how it was resolved), or another genuinely "
                "reusable gotcha was discovered. Do not use this for routine "
                "per-run facts about one specific successful run -- that's what "
                "learned_commands.md is for."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {
                        "type": "string",
                        "description": "The observation to record -- concise, but with enough context (what/why/fix) to be useful later."
                    }
                },
                "required": ["text"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "get_synthesis_stats",
            "description": (
                "Get exact, machine-parsed synthesis statistics (cell count, "
                "per-cell-type breakdown, DFF count, latch count, and whether "
                "the design is purely combinational). Parses the Yosys 'stat' "
                "output directly, so the numbers are exact — never estimate or "
                "guess these values yourself; call this tool instead. Requires "
                "the underlying yosys command to have included the 'stat' pass. "
                "Provide job_id (the 'job_id' field returned by run_yosys_synthesis "
                "or run_shell_async) — this is the normal case, and preferred over "
                "log_text since it avoids retyping potentially huge log text. Only "
                "use log_text (raw synthesis output pasted directly) if you have no "
                "job_id available. Provide exactly ONE of the two."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "job_id": {
                        "type": "string",
                        "description": "The job_id returned by run_yosys_synthesis or run_shell_async. Preferred — omit log_text when using this."
                    },
                    "log_text": {
                        "type": "string",
                        "description": "Raw synthesis output to parse directly. Only use this if job_id is unavailable — omit job_id when using this."
                    }
                }
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": (
                "Read the contents of a file within the workdir. Content is capped "
                "(truncated with a note if the file is large) to avoid blowing up "
                "the conversation's context. Do NOT use this to inspect a generated "
                "netlist (e.g. out/*_synth.v, out/*_mapped.v) -- those can be hundreds of "
                "KB and reading them is rarely useful; use get_synthesis_stats for "
                "cell/DFF/latch numbers instead."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "The path to the file (relative or absolute within workdir)."
                    }
                },
                "required": ["path"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "Write contents to a file within the workdir.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "The path to the file (relative or absolute within workdir)."
                    },
                    "content": {
                        "type": "string",
                        "description": "The content to write to the file."
                    }
                },
                "required": ["path", "content"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "list_dir",
            "description": "List files and directories in the specified path within the workdir.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "The path to the directory (relative or absolute within workdir)."
                    }
                },
                "required": ["path"]
            }
        }
    }
]
