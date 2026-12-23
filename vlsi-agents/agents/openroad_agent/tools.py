import os
import re
import json
import subprocess
import time
import uuid
import functools

from shared.tools import (
    JOBS_DIR,
    PLATFORMS_DIR,
    MAPLEF_TEMPLATE,
    DEFAULT_TLEF,
    DEFAULT_LEF,
    DEFAULT_LIBERTY,
    DEFAULT_OPENROAD_BIN,
    resolve_and_validate_path,
    record_session_files,
    _truncate_for_llm,
    _render_maplef_script,
    run_shell_async,
    check_job,
    read_file,
    write_file,
    list_dir,
    read_observations,
    append_observation,
    list_available_platforms,
    list_platform_libraries,
)

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
DEFAULT_SDC = os.path.join(PROJECT_ROOT, "constraints.sdc")

SKY130HD_DIR = os.path.join(PLATFORMS_DIR, "sky130hd")
DEFAULT_PDN_CONFIG = os.path.join(SKY130HD_DIR, "pdn.tcl")
DEFAULT_RCX_RULES = os.path.join(SKY130HD_DIR, "rcx_patterns.rules")
DEFAULT_SETRC = os.path.join(SKY130HD_DIR, "setRC.tcl")

DEFAULT_SITE = "unithd"
DEFAULT_TAP_DISTANCE = 14
DEFAULT_TAP_CELL_MASTER = "sky130_fd_sc_hd__tapvpwrvgnd_1"
DEFAULT_HOR_LAYER = "met3"
DEFAULT_VER_LAYER = "met2"
DEFAULT_MIN_ROUTING_LAYER = "met1"
DEFAULT_MAX_ROUTING_LAYER = "met5"
DEFAULT_ROUTING_LAYER_ADJUSTMENT = 0.15
DEFAULT_PLACE_DENSITY = 0.60
# Assumed sane defaults for sky130hd -- not scraped from a specific platform
# config value (root_buf/buf_list aren't set in sky130hd/config.mk itself),
# but a commonly used sky130_fd_sc_hd clock buffer cell for CTS.
DEFAULT_CTS_BUF = "sky130_fd_sc_hd__clkbuf_4"
# sky130hd's real tie-off cell (config.mk: TIEHI_CELL_AND_PORT/TIELO_CELL_AND_PORT
# both name sky130_fd_sc_hd__conb_1, HI/LO respectively) and the real default
# TIE_SEPARATION (0, from OpenROAD-flow-scripts/flow/scripts/variables.yaml).
DEFAULT_TIE_CELL_MASTER = "sky130_fd_sc_hd__conb_1"
DEFAULT_TIE_SEPARATION = 0

STATE_FILENAME = "or_state.json"

# Server-side long-poll bounds for check_stage_job. A real openroad stage can
# run from seconds (load_design) to well over an hour (global/detailed
# routing, sometimes placement, on a large design) -- see _launch_openroad_
# script / check_stage_job below for why every stage tool returns a job_id
# immediately instead of blocking the caller for that whole duration.
DEFAULT_POLL_WAIT_SECONDS = 60
MAX_POLL_WAIT_SECONDS = 300

# ---------------------------------------------------------------------------
# Per-session state: each stage script below runs in a brand-new `openroad`
# subprocess (no state persists in-memory between calls). OpenROAD physical
# design state (floorplan, placement, routing, ...) is carried across calls
# via write_db/read_db (an .odb checkpoint file), but SDC timing constraints
# and the liberty library are NOT stored in the .odb -- they must be re-read
# at the top of every single script, exactly like the reference ORFS flow's
# load_design proc (flow/scripts/load.tcl) does for every stage. This state
# file is what lets each stage function do that automatically without the
# caller (the LLM) needing to re-pass liberty_file/sdc_file/top_module and
# the exact previous checkpoint path on every single call.
# ---------------------------------------------------------------------------

def _state_path(workdir: str) -> str:
    return os.path.join(workdir, "out", STATE_FILENAME)

def _load_state(workdir: str) -> dict:
    path = _state_path(workdir)
    if not os.path.exists(path):
        raise ValueError(
            "No OpenROAD session state found -- call load_design(...) first "
            "to establish a checkpoint before running any other stage."
        )
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)

def _save_state(workdir: str, **updates) -> dict:
    path = _state_path(workdir)
    state = {}
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            state = json.load(f)
    state.update(updates)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)
    return state

# Canonical stage order -- used both to know each stage's own predecessor
# checkpoint and to invalidate now-stale downstream checkpoints when an
# earlier stage is redone (see _save_stage_checkpoint below).
STAGE_ORDER = [
    "load_design", "run_floorplan", "run_power_planning", "run_placement",
    "run_clock_tree", "run_routing", "extract_parasitics",
]

def _get_stage_checkpoint(state: dict, stage_name: str) -> str:
    """
    Look up stage_name's own checkpoint (not "whatever the latest checkpoint
    happens to be") -- see _save_stage_checkpoint for why this distinction is
    the whole point.
    """
    checkpoints = state.get("checkpoints", {})
    if stage_name not in checkpoints:
        raise ValueError(
            f"Cannot proceed: '{stage_name}' has not completed successfully (or its "
            f"checkpoint was invalidated by an earlier stage being re-run -- see "
            f"_save_stage_checkpoint) in this workdir yet. Run/re-run it before this stage."
        )
    return checkpoints[stage_name]

def _save_stage_checkpoint(workdir: str, stage_name: str, checkpoint_path: str, **extra_fields) -> dict:
    """
    Record stage_name's own checkpoint, keyed independently per stage --
    every stage function reads its OWN specific predecessor's checkpoint via
    _get_stage_checkpoint, never "whatever the latest checkpoint currently
    is". This is what makes retrying an EARLIER stage with different
    parameters (e.g. run_floorplan with a bigger die area after run_routing
    failed) behave correctly: the retry reads from the untouched load_design
    checkpoint, not from a much-later, already-fully-routed one.

    Confirmed from a real bug report: with a single "latest checkpoint"
    pointer, retrying run_floorplan after a failed run_routing re-applied
    initialize_floorplan ON TOP OF the already placed-and-routed database
    from that failed attempt -- corrupting OpenROAD's internal state badly
    enough to segfault (exit_code -11) on the next run_clock_tree call.

    Also invalidates (removes) the checkpoint for every stage that comes
    AFTER stage_name in STAGE_ORDER: once an earlier stage is redone,
    everything downstream of it is stale and must be redone in order too,
    even if the next call skips a step by mistake.
    """
    state = _load_state(workdir)
    checkpoints = dict(state.get("checkpoints", {}))
    checkpoints[stage_name] = checkpoint_path
    if stage_name in STAGE_ORDER:
        idx = STAGE_ORDER.index(stage_name)
        for later_stage in STAGE_ORDER[idx + 1:]:
            checkpoints.pop(later_stage, None)
    return _save_state(workdir, checkpoints=checkpoints, stage=stage_name, **extra_fields)

# ---------------------------------------------------------------------------
# Async stage-job execution. Every stage below used to run `openroad -exit
# <script>` via a blocking subprocess.run() -- fine for load_design (seconds)
# but not for placement/CTS/routing on a real design, which can run well past
# an hour. The GUI layer (interface/gui.py) already has to assume a single
# AgentSession.send() call can take a while (HEARTBEAT_SECONDS/GIVE_UP_SECONDS),
# but GIVE_UP_SECONDS is only 600s (10 min) -- past that it stops waiting and
# the eventual result is never shown to the user, even though the process kept
# running. A single tool call blocking for an hour would silently lose its own
# result. So instead: _launch_openroad_script starts the subprocess with Popen
# and returns a job_id immediately; check_stage_job is a separate tool the
# agent re-invokes to poll (itself long-polling server-side for up to
# MAX_POLL_WAIT_SECONDS per call, so the agent isn't forced to re-invoke it
# every second and burn a turn each time). Each stage function registers a
# 'finalize' closure that performs that stage's own checkpoint/state
# bookkeeping -- it only actually runs once, inside check_stage_job, the first
# time the job is observed to have exited.
# ---------------------------------------------------------------------------

_STAGE_JOBS: dict[str, dict] = {}

def _tail_log(log_path: str, n: int = 60) -> str:
    if not os.path.exists(log_path):
        return ""
    try:
        with open(log_path, "r", encoding="utf-8", errors="replace") as f:
            content = f.read()
        return "".join(content.splitlines(keepends=True)[-n:])
    except Exception as e:
        return f"Error reading log: {e}"

def _launch_openroad_script(script_text: str, workdir: str, script_name: str, stage: str) -> dict:
    """
    Write script_text to <workdir>/out/<script_name> and launch it via
    `openroad -no_init -exit <script>` with subprocess.Popen (non-blocking) --
    see the module-level note above for why this isn't subprocess.run.
    Registers the running process in _STAGE_JOBS under a fresh job_id and
    returns immediately; the calling stage function is responsible for
    setting _STAGE_JOBS[job_id]['finalize'] right after this returns (before
    handing job_id back to the caller), so check_stage_job has something to
    invoke once the process actually exits.
    """
    out_dir = os.path.join(workdir, "out")
    os.makedirs(out_dir, exist_ok=True)
    script_path = os.path.join(out_dir, script_name)
    with open(script_path, "w", encoding="utf-8") as f:
        f.write(script_text)

    os.makedirs(JOBS_DIR, exist_ok=True)
    job_id = str(uuid.uuid4())
    log_path = os.path.join(JOBS_DIR, f"{job_id}.log")
    log_file = open(log_path, "w", encoding="utf-8")

    proc = subprocess.Popen(
        [DEFAULT_OPENROAD_BIN, "-no_init", "-exit", script_path],
        cwd=workdir,
        stdout=log_file,
        stderr=subprocess.STDOUT,
        close_fds=True,
    )
    _STAGE_JOBS[job_id] = {
        "proc": proc,
        "log_file": log_file,
        "log_path": log_path,
        "script_used": script_path,
        "stage": stage,
        "finalize": None,
        "result": None,
    }
    return {"job_id": job_id, "script_used": script_path}

def check_stage_job(job_id: str, workdir: str, max_wait_seconds: int = DEFAULT_POLL_WAIT_SECONDS) -> dict:
    """
    Poll a stage job started by load_design/run_floorplan/run_power_planning/
    run_placement/run_clock_tree/run_routing/extract_parasitics/
    generate_reports. Long-polls SERVER-SIDE (checking the process every 2s)
    for up to max_wait_seconds (default 60, capped at 300/5min) before
    returning -- so a genuinely long stage does not require re-invoking this
    every second; one call already covers up to five minutes of real wait.

    While still running: returns {'status': 'running', 'log_tail': ...} (last
    60 lines of the live log, so progress is visible without waiting for
    completion). Once the process has exited: runs that stage's own
    finalization exactly once (checkpoint save, or_state.json update, etc --
    identical bookkeeping to what the old synchronous version did inline) and
    returns the SAME shape of result dict the stage would have returned
    synchronously (success, checkpoint, and stage-specific fields like
    routed_def/global_route_ok for run_routing or spef_file for
    extract_parasitics), plus 'status': 'done'/'failed'. That finalized
    result is cached -- calling this again with the same job_id afterward
    just returns it again, it is not recomputed.
    """
    if job_id not in _STAGE_JOBS:
        raise ValueError(f"Stage job ID '{job_id}' not found.")
    job = _STAGE_JOBS[job_id]

    if job["result"] is not None:
        return job["result"]

    wait = max(1, min(int(max_wait_seconds), MAX_POLL_WAIT_SECONDS))
    proc = job["proc"]
    deadline = time.time() + wait
    ret = proc.poll()
    while ret is None and time.time() < deadline:
        time.sleep(2)
        ret = proc.poll()

    if ret is None:
        return {
            "job_id": job_id,
            "stage": job["stage"],
            "status": "running",
            "log_tail": _tail_log(job["log_path"]),
        }

    try:
        job["log_file"].close()
    except Exception:
        pass
    with open(job["log_path"], "r", encoding="utf-8", errors="replace") as f:
        full_log = f.read()

    finalize = job["finalize"]
    result = finalize(exit_code=ret, full_log=full_log) if finalize else {"success": ret == 0}
    result["job_id"] = job_id
    result["stage"] = job["stage"]
    result["exit_code"] = ret
    result["stdout"] = _truncate_for_llm(full_log)
    result["script_used"] = job["script_used"]
    result["status"] = "done" if result.get("success") else "failed"
    job["result"] = result
    return result

_CURRENT_DESIGN_RE = re.compile(r'^(\s*current_design\s+)(\S+)(.*)$', re.MULTILINE)

def _render_sdc_for_top_module(sdc_file: str, top_module: str, workdir: str) -> str:
    """
    Render a per-run copy of sdc_file (the default project constraints.sdc, or
    a user-supplied one) with its 'current_design' line rewritten to
    top_module -- never mutates the source SDC, mirroring how mapLEF.tcl's
    template is rendered per-run in shared/tools.py. If the SDC has no
    'current_design' line at all, one is inserted at the top. This is what
    lets the same default constraints.sdc (which hardcodes 'current_design
    gcd') work automatically for any design's top_module, and lets a custom
    user-supplied SDC be used without the caller having to hand-edit it first.
    """
    with open(sdc_file, "r", encoding="utf-8") as f:
        content = f.read()

    if _CURRENT_DESIGN_RE.search(content):
        rendered = _CURRENT_DESIGN_RE.sub(
            lambda m: f"{m.group(1)}{top_module}{m.group(3)}", content, count=1
        )
    else:
        rendered = f"current_design {top_module}\n\n" + content

    out_dir = os.path.join(workdir, "out")
    os.makedirs(out_dir, exist_ok=True)
    rendered_path = os.path.join(out_dir, "constraints_run.sdc")
    with open(rendered_path, "w", encoding="utf-8") as f:
        f.write(rendered)
    return rendered_path

def _preamble(liberty_file: str, checkpoint: str, sdc_file: str) -> str:
    """
    The common header every stage script needs: reload the liberty timing
    library, restore physical design state from the previous stage's .odb
    checkpoint, reload SDC constraints, and source sky130hd's setRC.tcl for
    parasitics estimation resistance/capacitance-per-length. Mirrors
    flow/scripts/load.tcl's read_liberty + read_db + read_sdc + setRC.tcl
    pattern from the real OpenROAD-flow-scripts reference flow.
    """
    lines = [
        f"read_liberty {liberty_file}",
        f"read_db {checkpoint}",
        f"read_sdc {sdc_file}",
    ]
    if os.path.exists(DEFAULT_SETRC):
        lines.append(f"source {DEFAULT_SETRC}")
    return "\n".join(lines) + "\n"

def load_design(verilog_file: str, top_module: str, workdir: str, sdc_file: str = None,
                 liberty_file: str = None, tlef_file: str = None, lef_file: str = None) -> dict:
    """
    First stage of the place-and-route flow: load a (already synthesized /
    tech-mapped) gate-level Verilog netlist into OpenROAD and establish the
    first .odb checkpoint that every later stage builds on.

    The LEF/liberty/netlist-loading portion (read_lef tlef; read_lef lef;
    read_liberty; read_verilog; link_design) is rendered from the SAME
    mapLEF.tcl template synth_agent's run_yosys_synthesis uses (single source
    of truth for that command sequence -- see shared/tools.py's
    _render_maplef_script) and written out as workdir/out/mapLEF_run.tcl for
    inspection. read_sdc <rendered sdc> and write_db are then appended and the
    combined script is run as a single openroad invocation ("1_load.tcl").

    sdc_file/liberty_file/tlef_file/lef_file default to this project's
    constraints.sdc and the sky130hd platform files (same defaults as
    run_yosys_synthesis in shared/tools.py). Whichever SDC is used (the
    default, or a user-supplied path), its 'current_design' line is
    automatically rewritten to top_module before it's read -- the source SDC
    is never mutated; a per-run copy is written to workdir/out/
    constraints_run.sdc (see _render_sdc_for_top_module). This is why the
    project's default constraints.sdc can hardcode 'current_design gcd' and
    still work correctly for any design.

    Like every stage tool below, this returns IMMEDIATELY with a job_id and
    status:'running' -- it does not block until openroad actually finishes.
    Call check_stage_job(job_id) to poll for completion; only once that
    returns status:'done' has workdir/out/or_state.json (which every later
    stage function reads automatically) actually been written.
    """
    liberty_file = os.path.expanduser(liberty_file or DEFAULT_LIBERTY)
    tlef_file = os.path.expanduser(tlef_file or DEFAULT_TLEF)
    lef_file = os.path.expanduser(lef_file or DEFAULT_LEF)
    sdc_file = os.path.expanduser(sdc_file or DEFAULT_SDC)

    for label, path in (("liberty_file", liberty_file), ("tlef_file", tlef_file),
                        ("lef_file", lef_file), ("sdc_file", sdc_file)):
        if not os.path.exists(path):
            raise FileNotFoundError(f"{label} not found: '{path}'")

    abs_verilog = resolve_and_validate_path(verilog_file, workdir)
    if not os.path.exists(abs_verilog):
        raise FileNotFoundError(f"Verilog file not found: '{verilog_file}'")

    out_dir = os.path.join(workdir, "out")
    os.makedirs(out_dir, exist_ok=True)
    checkpoint = os.path.join(out_dir, "1_load.odb")
    rendered_sdc = _render_sdc_for_top_module(sdc_file, top_module, workdir)

    with open(MAPLEF_TEMPLATE, "r", encoding="utf-8") as f:
        maplef_template_text = f.read()
    rendered_maplef = _render_maplef_script(
        maplef_template_text, tlef_file, lef_file, liberty_file, abs_verilog, top_module
    )
    maplef_path = os.path.join(out_dir, "mapLEF_run.tcl")
    with open(maplef_path, "w", encoding="utf-8") as f:
        f.write(rendered_maplef)

    script = (
        rendered_maplef
        + f"read_sdc {rendered_sdc}\n"
        + f"write_db {checkpoint}\n"
    )
    launch = _launch_openroad_script(script, workdir, "1_load.tcl", "load_design")
    job_id = launch["job_id"]

    def _finalize(exit_code, full_log):
        success = exit_code == 0
        if success:
            # A fresh load_design supersedes any prior pipeline run in this
            # workdir -- reset checkpoints entirely (not merged with whatever
            # was there before) rather than going through
            # _save_stage_checkpoint, since there is no "predecessor" to
            # preserve here.
            _save_state(
                workdir,
                top_module=top_module,
                liberty_file=liberty_file,
                sdc_file=rendered_sdc,
                checkpoints={"load_design": checkpoint},
                stage="load_design",
            )
            # Also record into the shared session_log.json (same file
            # synth_agent's tools write into, when both agents share a common
            # session workdir) -- kept independent of or_state.json (which is
            # openroad_agent's own stage-checkpoint bookkeeping).
            record_session_files(
                workdir,
                rtl_file=abs_verilog,
                top_module=top_module,
                liberty_file=liberty_file,
                tlef_file=tlef_file,
                lef_file=lef_file,
                sdc_file=rendered_sdc,
            )
        return {
            "success": success,
            "checkpoint": checkpoint if success else None,
            "sdc_used": rendered_sdc,
            "maplef_used": maplef_path,
        }

    _STAGE_JOBS[job_id]["finalize"] = _finalize
    return {"job_id": job_id, "status": "running", "stage": "load_design", "script_used": launch["script_used"]}

def run_floorplan(workdir: str, die_area: str, core_area: str, site: str = DEFAULT_SITE,
                   hor_layers: str = DEFAULT_HOR_LAYER, ver_layers: str = DEFAULT_VER_LAYER,
                   tie_cell_master: str = DEFAULT_TIE_CELL_MASTER,
                   tie_separation: float = DEFAULT_TIE_SEPARATION) -> dict:
    """
    Floorplan stage: initialize_floorplan -die_area <die_area> -core_area
    <core_area> -site <site>; make_tracks (routing tracks from the tech LEF --
    required before global/detailed routing can run); place_pins -hor_layers
    <hor_layers> -ver_layers <ver_layers>; repair_tie_fanout on the tie-off
    cell's HI/LO pins.

    repair_tie_fanout matters more than it looks: without it, Yosys/ABC's
    raw tie-low/tie-high net (e.g. a net literally named 'zero_' driven by
    the tie cell's LO pin) is left as a single net OpenROAD classifies as
    signal type GROUND/POWER without it being a real special net -- detailed_
    route then refuses to route it at all (DRT-0305, "Net ... is not
    routable by TritonRoute. Move to special nets."), which silently kills
    the entire run_routing stage on some designs/floorplans despite
    global_route having succeeded moments earlier. repair_tie_fanout clones
    the tie cell near each load instead, avoiding this -- same as the real
    ORFS floorplan.tcl reference flow.

    die_area/core_area are each a "llx lly urx ury" string in microns, e.g.
    "0 0 1000 1000". site defaults to sky130hd's real placement site
    ('unithd'). tie_cell_master/tie_separation default to sky130hd's real
    tie-off cell ('sky130_fd_sc_hd__conb_1', HI/LO pins) and ORFS's real
    default separation (0). Requires load_design to have completed (check_
    stage_job returned status:'done') first in this workdir.

    Returns immediately with a job_id/status:'running' -- see load_design's
    docstring and check_stage_job for the polling contract every stage tool
    shares.
    """
    state = _load_state(workdir)
    predecessor_checkpoint = _get_stage_checkpoint(state, "load_design")
    out_dir = os.path.join(workdir, "out")
    checkpoint = os.path.join(out_dir, "2_floorplan.odb")

    script = (
        _preamble(state["liberty_file"], predecessor_checkpoint, state["sdc_file"])
        + f'initialize_floorplan -die_area "{die_area}" -core_area "{core_area}" -site {site}\n'
        + "make_tracks\n"
        + f"place_pins -hor_layers {hor_layers} -ver_layers {ver_layers}\n"
        + f"set tie_lib_name [get_name [get_property [lindex [get_lib_cell {tie_cell_master}] 0] library]]\n"
        + f"repair_tie_fanout -separation {tie_separation} $tie_lib_name/{tie_cell_master}/LO\n"
        + f"repair_tie_fanout -separation {tie_separation} $tie_lib_name/{tie_cell_master}/HI\n"
        + f"write_db {checkpoint}\n"
    )
    launch = _launch_openroad_script(script, workdir, "2_floorplan.tcl", "run_floorplan")
    job_id = launch["job_id"]

    def _finalize(exit_code, full_log):
        success = exit_code == 0
        if success:
            _save_stage_checkpoint(workdir, "run_floorplan", checkpoint)
        return {"success": success, "checkpoint": checkpoint if success else None}

    _STAGE_JOBS[job_id]["finalize"] = _finalize
    return {"job_id": job_id, "status": "running", "stage": "run_floorplan", "script_used": launch["script_used"]}

def run_power_planning(workdir: str, distance: float = DEFAULT_TAP_DISTANCE,
                        tapcell_master: str = DEFAULT_TAP_CELL_MASTER,
                        endcap_master: str = None, pdn_config: str = None) -> dict:
    """
    Power planning stage: tapcell -distance <distance> -tapcell_master
    <tapcell_master> [-endcap_master <endcap_master>] to insert welltap/endcap
    cells, then sources a PDN config (add_global_connection / set_voltage_domain
    / define_pdn_grid / add_pdn_stripe / add_pdn_connect directives) and runs
    pdngen to actually build the power grid.

    endcap_master is optional -- the real sky130hd production flow
    (flow/platforms/sky130hd/tapcell.tcl) does NOT pass -endcap_master, only
    -distance/-tapcell_master; pass it explicitly if endcap cells are wanted.
    pdn_config defaults to the real sky130hd flow/platforms/sky130hd/pdn.tcl
    (VDD/VSS met1/met4/met5 stripe grid + macro grids) -- pass a different
    path only for a non-default supply/grid setup. Requires run_floorplan to
    have completed first in this workdir.

    Returns immediately with a job_id/status:'running' -- see load_design's
    docstring and check_stage_job for the polling contract every stage tool
    shares.
    """
    state = _load_state(workdir)
    predecessor_checkpoint = _get_stage_checkpoint(state, "run_floorplan")
    out_dir = os.path.join(workdir, "out")
    checkpoint = os.path.join(out_dir, "3_power.odb")
    pdn_config = os.path.expanduser(pdn_config or DEFAULT_PDN_CONFIG)
    if not os.path.exists(pdn_config):
        raise FileNotFoundError(f"pdn_config not found: '{pdn_config}'")

    tapcell_line = f"tapcell -distance {distance} -tapcell_master {tapcell_master}"
    if endcap_master:
        tapcell_line += f" -endcap_master {endcap_master}"

    script = (
        _preamble(state["liberty_file"], predecessor_checkpoint, state["sdc_file"])
        + tapcell_line + "\n"
        + f"source {pdn_config}\n"
        + "pdngen\n"
        + f"write_db {checkpoint}\n"
    )
    launch = _launch_openroad_script(script, workdir, "3_power.tcl", "run_power_planning")
    job_id = launch["job_id"]

    def _finalize(exit_code, full_log):
        success = exit_code == 0
        if success:
            _save_stage_checkpoint(workdir, "run_power_planning", checkpoint)
        return {"success": success, "checkpoint": checkpoint if success else None}

    _STAGE_JOBS[job_id]["finalize"] = _finalize
    return {"job_id": job_id, "status": "running", "stage": "run_power_planning", "script_used": launch["script_used"]}

def run_placement(workdir: str, density: float = DEFAULT_PLACE_DENSITY,
                   pad_left: int = None, pad_right: int = None,
                   timing_driven: bool = False, routability_driven: bool = False,
                   max_displacement: float = None) -> dict:
    """
    Placement stage: global_placement -density <density> [-pad_left N]
    [-pad_right N] [-timing_driven] [-routability_driven], then
    detailed_placement [-max_displacement <max_displacement>] TWICE (a second,
    flag-less detailed_placement pass mops up anything the first pass -- with
    its displacement-limited legalization -- left unresolved, before the
    final legality check), then check_placement -verbose to validate legality.

    density defaults to sky130hd's real PLACE_DENSITY (0.60). pad_left/
    pad_right add extra site-width padding around each cell (useful for
    routability at high density) -- omitted by default. Requires
    run_power_planning to have completed first in this workdir.

    This is typically one of the two slowest stages (along with run_routing)
    on a real design -- global_placement can run well past an hour. Returns
    immediately with a job_id/status:'running' -- see load_design's docstring
    and check_stage_job for the polling contract every stage tool shares.
    """
    state = _load_state(workdir)
    predecessor_checkpoint = _get_stage_checkpoint(state, "run_power_planning")
    out_dir = os.path.join(workdir, "out")
    checkpoint = os.path.join(out_dir, "4_placement.odb")

    gp_flags = [f"-density {density}"]
    if pad_left is not None:
        gp_flags.append(f"-pad_left {pad_left}")
    if pad_right is not None:
        gp_flags.append(f"-pad_right {pad_right}")
    if timing_driven:
        gp_flags.append("-timing_driven")
    if routability_driven:
        gp_flags.append("-routability_driven")

    dp_flags = []
    if max_displacement is not None:
        dp_flags.append(f"-max_displacement {max_displacement}")

    script = (
        _preamble(state["liberty_file"], predecessor_checkpoint, state["sdc_file"])
        + "global_placement " + " ".join(gp_flags) + "\n"
        + "detailed_placement " + " ".join(dp_flags) + "\n"
        + "detailed_placement\n"
        + "check_placement -verbose\n"
        + f"write_db {checkpoint}\n"
    )
    launch = _launch_openroad_script(script, workdir, "4_placement.tcl", "run_placement")
    job_id = launch["job_id"]

    def _finalize(exit_code, full_log):
        success = exit_code == 0
        if success:
            _save_stage_checkpoint(workdir, "run_placement", checkpoint)
        return {"success": success, "checkpoint": checkpoint if success else None}

    _STAGE_JOBS[job_id]["finalize"] = _finalize
    return {"job_id": job_id, "status": "running", "stage": "run_placement", "script_used": launch["script_used"]}

def run_clock_tree(workdir: str, clock_name: str = None, root_buf: str = DEFAULT_CTS_BUF,
                    buf_list: str = DEFAULT_CTS_BUF, sink_clustering: bool = True) -> dict:
    """
    Clock tree synthesis stage: clock_tree_synthesis -root_buf <root_buf>
    -buf_list <buf_list> [-sink_clustering_enable], then
    set_propagated_clock (on the named clock, or [all_clocks] if clock_name
    is omitted) so downstream timing analysis uses actual (not ideal) clock
    latency, then a follow-up detailed_placement TWICE (mirroring
    run_placement's two-pass legalization -- the second, flag-less pass mops
    up anything the first left unresolved) + check_placement -verbose to
    legalize the newly inserted clock buffers (CTS places new cells that need
    re-legalizing -- same as the real ORFS cts.tcl flow).

    root_buf/buf_list default to sky130_fd_sc_hd__clkbuf_4 -- a reasonable
    sky130hd clock buffer choice, not a value pulled from a specific platform
    config (sky130hd/config.mk doesn't set CTS_BUF_LIST itself); override if
    a different buffer is wanted. clock_name should match a clock defined in
    the SDC (e.g. 'core_clock' in this project's constraints.sdc). Requires
    run_placement to have completed first in this workdir.

    Returns immediately with a job_id/status:'running' -- see load_design's
    docstring and check_stage_job for the polling contract every stage tool
    shares.
    """
    state = _load_state(workdir)
    predecessor_checkpoint = _get_stage_checkpoint(state, "run_placement")
    out_dir = os.path.join(workdir, "out")
    checkpoint = os.path.join(out_dir, "5_cts.odb")

    cts_flags = [f"-root_buf {root_buf}", f"-buf_list {buf_list}"]
    if sink_clustering:
        cts_flags.append("-sink_clustering_enable")

    clock_ref = f"[get_clocks {clock_name}]" if clock_name else "[all_clocks]"

    script = (
        _preamble(state["liberty_file"], predecessor_checkpoint, state["sdc_file"])
        + "clock_tree_synthesis " + " ".join(cts_flags) + "\n"
        + f"set_propagated_clock {clock_ref}\n"
        + "detailed_placement\n"
        + "detailed_placement\n"
        + "check_placement -verbose\n"
        + f"write_db {checkpoint}\n"
    )
    launch = _launch_openroad_script(script, workdir, "5_cts.tcl", "run_clock_tree")
    job_id = launch["job_id"]

    def _finalize(exit_code, full_log):
        success = exit_code == 0
        if success:
            _save_stage_checkpoint(workdir, "run_clock_tree", checkpoint)
        return {"success": success, "checkpoint": checkpoint if success else None}

    _STAGE_JOBS[job_id]["finalize"] = _finalize
    return {"job_id": job_id, "status": "running", "stage": "run_clock_tree", "script_used": launch["script_used"]}

def run_routing(workdir: str, min_layer: str = DEFAULT_MIN_ROUTING_LAYER,
                 max_layer: str = DEFAULT_MAX_ROUTING_LAYER,
                 layer_adjustment: float = DEFAULT_ROUTING_LAYER_ADJUSTMENT,
                 congestion_iterations: int = 50, allow_congestion: bool = True) -> dict:
    """
    Routing stage, run as its own fresh openroad session (read_liberty;
    read_db <run_clock_tree's checkpoint>; read_sdc; source setRC.tcl -- same
    _preamble every stage uses; called out explicitly here because unlike
    earlier stages this one's real command sequence was re-specified command-
    by-command against an actual openroad session, confirming it's the same
    "fresh subprocess, no in-memory state" pattern every stage already uses):
    set_global_routing_layer_adjustment <min>-<max> <layer_adjustment>;
    set_routing_layers -signal <min>-<max>; global_route [-congestion_iterations
    N] [-allow_congestion] (real output includes a "Global routing finished"
    line on success -- informational only, NOT what determines global_route_ok,
    see below); detailed_route -output_drc <path> (first pass); repair_antennas
    (fixes real, not just estimated, antenna violations found on the actual
    routed geometry -- there is no check_antennas call in this version, unlike
    the previous revision of this tool); detailed_route again, bare, second
    pass (re-legalizes/re-routes whatever repair_antennas changed -- running
    detailed_route twice here, with repair_antennas in between, is
    intentional, not a bug); write_def <workdir>/out/routed.def; then, in the
    SAME session, source setRC.tcl again and estimate_parasitics
    -global_routing -spef_file <workdir>/out/design.spef -- so this single
    stage now produces BOTH the routed DEF and a SPEF, same as running
    extract_parasitics(method='estimate') right after it used to. The
    separate extract_parasitics tool still exists for when the user wants the
    real, more-accurate -ext_model_file RC extraction instead of this fast
    estimate (it will overwrite this stage's design.spef with the more
    accurate one if run afterward). write_db <workdir>/out/6_routing.odb is
    still appended at the end (not part of the hand-typed command sequence
    this was specified from, but required here: every later stage function in
    this codebase reads its predecessor's checkpoint from disk, since each
    stage runs in a brand-new subprocess with no shared in-memory state).

    min_layer/max_layer default to sky130hd's real MIN/MAX_ROUTING_LAYER
    (met1/met5). layer_adjustment (0.15) and congestion_iterations (50)/
    allow_congestion (True) match real observed usage for this platform.
    detailed_route's layer range comes entirely from the set_routing_layers
    call above -- its own -bottom_routing_layer/-top_routing_layer flags are
    deprecated in this OpenROAD build (confirmed live: DRT-0509) and are
    deliberately not passed.

    global_route, both detailed_route passes, repair_antennas, and
    estimate_parasitics are each wrapped in their own Tcl catch, with an
    explicit OK/FAILED marker printed for each -- confirmed live that these
    can fail independently even when everything before them genuinely
    succeeded: global_route itself can hit an internal FastRoute error
    (GRT-0183, "heap underflow during 3D maze routing" -- a real congestion/
    capacity issue on some designs/floorplans); detailed_route can fail
    (DRT-0305, "Net ... of signal type GROUND is not routable by
    TritonRoute") on an OpenSTA-internal tie-off net some designs produce.
    Since this script runs in -exit mode, any of these left uncaught would
    abort everything after it (including write_def/write_db), discarding
    whatever real progress was made. A caught failure prints a FAILED marker
    instead of aborting, and write_def/write_db still run afterward
    regardless (so at least placement/CTS-only geometry, or global-route-only
    geometry, is preserved for inspection even when later steps didn't
    complete).

    Marker parsing (see check_stage_job) uses the PRESENCE of a stage's own
    explicit OK marker, never the ABSENCE of a FAILED marker -- if an earlier
    step aborts the whole script (uncaught), every LATER step's catch block
    never even runs, so "no FAILED marker" for it would be trivially,
    misleadingly true. Once check_stage_job reports this job done, the
    returned dict has: 'global_route_ok'; 'detailed_route_ok' (the SECOND,
    final detailed_route pass -- the one that actually matters after antenna
    repair); 'detailed_route_first_pass_ok' (the first pass, before
    repair_antennas -- informational); 'repair_antennas_ok'; and
    'estimate_parasitics_ok'. 'success' is real end-to-end routing
    correctness (proc exit 0 AND global_route_ok AND detailed_route_ok) --
    repair_antennas_ok/estimate_parasitics_ok are reported but do not gate
    'success', same as antenna checks didn't in the previous revision.
    'routed_def' may point to a real file written by write_def even when
    'success' is False (it just won't reflect complete routing geometry in
    that case -- always report success/detailed_route_ok/global_route_ok
    together, never routed_def's existence alone, as the true status).
    'spef_file' is only set (and only recorded into or_state.json) when
    'success' is True.

    This is typically the slowest stage on a real design (detailed_route
    especially -- well over an hour is normal for larger designs). Requires
    run_clock_tree to have completed first in this workdir. Returns
    immediately with a job_id/status:'running' -- see load_design's docstring
    and check_stage_job for the polling contract every stage tool shares (do
    NOT interpret check_stage_job's own status:'running' response as a
    routing failure -- it just means the process hasn't exited within that
    poll's wait window yet).
    """
    state = _load_state(workdir)
    predecessor_checkpoint = _get_stage_checkpoint(state, "run_clock_tree")
    out_dir = os.path.join(workdir, "out")
    checkpoint = os.path.join(out_dir, "6_routing.odb")
    drc_report = os.path.join(out_dir, "6_route_drc.rpt")
    routed_def = os.path.join(out_dir, "routed.def")
    spef_path = os.path.join(out_dir, "design.spef")

    gr_flags = [f"-congestion_iterations {congestion_iterations}"]
    if allow_congestion:
        gr_flags.append("-allow_congestion")

    def _catch_block(tcl_command: str, marker: str) -> str:
        return (
            f"if {{[catch {{{tcl_command}}} err]}} "
            f'{{ puts "MARKER {marker} FAILED: $err" }} '
            f'else {{ puts "MARKER {marker} OK" }}\n'
        )

    preamble = _preamble(state["liberty_file"], predecessor_checkpoint, state["sdc_file"])
    script = (
        preamble
        + f"set_global_routing_layer_adjustment {min_layer}-{max_layer} {layer_adjustment}\n"
        + f"set_routing_layers -signal {min_layer}-{max_layer}\n"
        + _catch_block("global_route " + " ".join(gr_flags), "global_route")
        + _catch_block(f"detailed_route -output_drc {drc_report}", "detailed_route_1")
        + _catch_block("repair_antennas", "repair_antennas")
        + _catch_block("detailed_route", "detailed_route_2")
        + f"write_def {routed_def}\n"
    )
    if os.path.exists(DEFAULT_SETRC):
        script += f"source {DEFAULT_SETRC}\n"
    script += (
        _catch_block(f"estimate_parasitics -global_routing -spef_file {spef_path}", "estimate_parasitics")
        + f"write_db {checkpoint}\n"
    )
    launch = _launch_openroad_script(script, workdir, "6_routing.tcl", "run_routing")
    job_id = launch["job_id"]

    def _finalize(exit_code, full_log):
        proc_success = exit_code == 0

        def _marker_ok(marker: str) -> bool:
            return f"MARKER {marker} OK" in full_log

        global_route_ok = _marker_ok("global_route")
        detailed_route_first_pass_ok = _marker_ok("detailed_route_1")
        repair_antennas_ok = _marker_ok("repair_antennas")
        detailed_route_ok = _marker_ok("detailed_route_2")
        estimate_parasitics_ok = _marker_ok("estimate_parasitics")
        overall_success = proc_success and global_route_ok and detailed_route_ok

        if overall_success:
            spef_written = estimate_parasitics_ok and os.path.exists(spef_path)
            _save_stage_checkpoint(
                workdir, "run_routing", checkpoint,
                **({"spef_file": spef_path, "parasitics_method": "estimate"} if spef_written else {}),
            )
            record_session_files(
                workdir,
                routed_def=routed_def if os.path.exists(routed_def) else None,
                spef_file=spef_path if spef_written else None,
            )

        # routed_def/checkpoint may exist even when success is False
        # (write_def/write_db still ran) -- they just won't reflect complete
        # routing in that case. Report them either way (with the _ok fields
        # telling the real story) rather than hiding a real file that was
        # actually written.
        return {
            "success": overall_success,
            "global_route_ok": global_route_ok,
            "detailed_route_ok": detailed_route_ok,
            "detailed_route_first_pass_ok": detailed_route_first_pass_ok,
            "repair_antennas_ok": repair_antennas_ok,
            "estimate_parasitics_ok": estimate_parasitics_ok,
            "checkpoint": checkpoint if os.path.exists(checkpoint) else None,
            "routed_def": routed_def if os.path.exists(routed_def) else None,
            "drc_report": drc_report if os.path.exists(drc_report) else None,
            "spef_file": spef_path if (overall_success and estimate_parasitics_ok and os.path.exists(spef_path)) else None,
        }

    _STAGE_JOBS[job_id]["finalize"] = _finalize
    return {"job_id": job_id, "status": "running", "stage": "run_routing", "script_used": launch["script_used"]}

def extract_parasitics(workdir: str, method: str = "extract", ext_model_file: str = None,
                        corner: str = None) -> dict:
    """
    Parasitics stage. method='extract' (default, real post-route flow) runs
    the full RC extractor: extract_parasitics -ext_model_file <ext_model_file>
    [-corner <corner>], then write_spef <workdir>/out/design.spef.
    method='estimate' instead runs the cheaper placement/routing-based
    estimator: estimate_parasitics -global_routing -spef_file <workdir>/out/
    design.spef -- still produces a real (if less accurate) SPEF, just
    without the full RC extraction pass. Note run_routing already runs this
    exact estimate as its own last step now (producing design.spef itself) --
    calling extract_parasitics(method='estimate') again afterward is
    normally redundant; use method='extract' here when the more accurate
    real RC extraction is actually wanted, which is what this tool is really
    for.

    ext_model_file defaults to sky130hd's real rcx_patterns.rules. Note:
    parasitics are NOT stored in the .odb checkpoint (OpenROAD's own reference
    flow re-derives them fresh in every process that needs them) -- this is
    why generate_reports below re-runs read_spef itself rather than assuming
    the checkpoint alone carries them forward. Requires run_routing to have
    completed first in this workdir.

    Returns immediately with a job_id/status:'running' -- see load_design's
    docstring and check_stage_job for the polling contract every stage tool
    shares.
    """
    if method not in ("extract", "estimate"):
        raise ValueError("method must be 'extract' or 'estimate'")

    state = _load_state(workdir)
    predecessor_checkpoint = _get_stage_checkpoint(state, "run_routing")
    out_dir = os.path.join(workdir, "out")
    checkpoint = os.path.join(out_dir, "7_parasitics.odb")
    spef_path = os.path.join(out_dir, "design.spef")

    script = _preamble(state["liberty_file"], predecessor_checkpoint, state["sdc_file"])

    if method == "extract":
        ext_model_file = os.path.expanduser(ext_model_file or DEFAULT_RCX_RULES)
        if not os.path.exists(ext_model_file):
            raise FileNotFoundError(f"ext_model_file not found: '{ext_model_file}'")
        extract_line = f"extract_parasitics -ext_model_file {ext_model_file}"
        if corner:
            extract_line += f" -corner {corner}"
        script += extract_line + "\n"
        script += f"write_spef {spef_path}\n"
    else:
        script += f"estimate_parasitics -global_routing -spef_file {spef_path}\n"

    script += f"write_db {checkpoint}\n"
    launch = _launch_openroad_script(script, workdir, "7_parasitics.tcl", "extract_parasitics")
    job_id = launch["job_id"]

    def _finalize(exit_code, full_log):
        success = exit_code == 0
        if success:
            _save_stage_checkpoint(workdir, "extract_parasitics", checkpoint,
                                    spef_file=spef_path, parasitics_method=method)
            record_session_files(workdir, spef_file=spef_path)
        return {
            "success": success,
            "checkpoint": checkpoint if success else None,
            "spef_file": spef_path if success else None,
        }

    _STAGE_JOBS[job_id]["finalize"] = _finalize
    return {"job_id": job_id, "status": "running", "stage": "extract_parasitics", "script_used": launch["script_used"]}

def generate_reports(workdir: str) -> dict:
    """
    Final reporting stage: reloads the latest checkpoint (plus the extracted
    SPEF from extract_parasitics, if that stage ran and produced one -- since
    parasitics are not preserved in the .odb itself) and runs report_wns;
    report_tns; report_checks; report_power; report_design_area.

    Returns 'stdout' (truncated for context, same as every other stage here)
    once done -- the combined report text, once check_stage_job reports this
    job's status as 'done'. Unlike get_synthesis_stats in shared/tools.py,
    this does NOT machine-parse WNS/TNS/power/area into structured numeric
    fields -- the exact stdout format of these OpenSTA report commands could
    not be confirmed against a live run in this environment (no working
    `openroad`/`klayout` binaries were available to verify output
    formatting), so quote the numbers directly from this stdout rather than
    re-deriving or guessing them. Requires at least run_routing (ideally
    extract_parasitics too) to have completed first in this workdir.

    Returns immediately with a job_id/status:'running' -- see load_design's
    docstring and check_stage_job for the polling contract every stage tool
    shares.
    """
    state = _load_state(workdir)
    checkpoints = state.get("checkpoints", {})
    predecessor_checkpoint = checkpoints.get("extract_parasitics") or checkpoints.get("run_routing")
    if not predecessor_checkpoint:
        raise ValueError(
            "Cannot proceed: neither run_routing nor extract_parasitics has completed "
            "successfully in this workdir yet. Run at least run_routing before this stage."
        )

    script = _preamble(state["liberty_file"], predecessor_checkpoint, state["sdc_file"])
    spef_file = state.get("spef_file")
    if spef_file and os.path.exists(spef_file):
        script += f"read_spef {spef_file}\n"
    script += (
        "report_wns\n"
        "report_tns\n"
        "report_checks\n"
        "report_power\n"
        "report_design_area\n"
    )
    launch = _launch_openroad_script(script, workdir, "8_reports.tcl", "generate_reports")
    job_id = launch["job_id"]

    def _finalize(exit_code, full_log):
        return {
            "success": exit_code == 0,
            "used_spef": bool(spef_file and os.path.exists(spef_file)),
        }

    _STAGE_JOBS[job_id]["finalize"] = _finalize
    return {"job_id": job_id, "status": "running", "stage": "generate_reports", "script_used": launch["script_used"]}

def get_bound_tools(workdir: str, agent_dir: str = None) -> dict[str, callable]:
    """
    Bind workdir to every tool this agent needs -- the openroad-specific
    pipeline stages above, plus the same generic file/job/observation helpers
    synth_agent uses from shared/tools.py.
    """
    tools = {
        "load_design": functools.partial(load_design, workdir=workdir),
        "run_floorplan": functools.partial(run_floorplan, workdir=workdir),
        "run_power_planning": functools.partial(run_power_planning, workdir=workdir),
        "run_placement": functools.partial(run_placement, workdir=workdir),
        "run_clock_tree": functools.partial(run_clock_tree, workdir=workdir),
        "run_routing": functools.partial(run_routing, workdir=workdir),
        "extract_parasitics": functools.partial(extract_parasitics, workdir=workdir),
        "generate_reports": functools.partial(generate_reports, workdir=workdir),
        "check_stage_job": functools.partial(check_stage_job, workdir=workdir),
        "run_shell_async": functools.partial(run_shell_async, workdir=workdir),
        "check_job": functools.partial(check_job, workdir=workdir),
        "read_file": functools.partial(read_file, workdir=workdir),
        "write_file": functools.partial(write_file, workdir=workdir),
        "list_dir": functools.partial(list_dir, workdir=workdir),
        "list_available_platforms": list_available_platforms,
        "list_platform_libraries": list_platform_libraries,
    }
    if agent_dir:
        tools["read_observations"] = functools.partial(read_observations, agent_dir=agent_dir)
        tools["append_observation"] = functools.partial(append_observation, agent_dir=agent_dir)
    return tools

_STAGE_JOB_RETURN_NOTE = (
    "Returns IMMEDIATELY with {{'job_id', 'status': 'running', 'stage', 'script_used'}} -- "
    "it does NOT block until openroad finishes (this stage can run from seconds to well over "
    "an hour on a real design). Call check_stage_job(job_id) afterward, repeatedly if needed, "
    "until it reports status 'done' or 'failed' -- only then are 'success' and this stage's "
    "real result fields (checkpoint, etc.) available."
)

TOOL_SCHEMAS = [
    {
        "type": "function",
        "function": {
            "name": "load_design",
            "description": (
                "STAGE 1/8. Load a gate-level Verilog netlist (already synthesized/"
                "tech-mapped, e.g. by synth_agent's run_yosys_synthesis) into "
                "OpenROAD: read_lef (tech + cell LEF); read_liberty; read_verilog; "
                "link_design; read_sdc. Establishes the first checkpoint that every "
                "later stage (run_floorplan, run_power_planning, run_placement, "
                "run_clock_tree, run_routing, extract_parasitics, generate_reports) "
                "builds on automatically -- call this exactly once per design before "
                "any other stage tool. Whichever SDC is used (default or a "
                "user-supplied sdc_file) has its 'current_design' line automatically "
                "rewritten to match top_module before it's read (a per-run copy is "
                "written, the source SDC is never modified) -- you do not need to "
                "hand-edit the SDC yourself, and never claim to have done so. "
                + _STAGE_JOB_RETURN_NOTE
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "verilog_file": {
                        "type": "string",
                        "description": "Path to the gate-level Verilog netlist (relative or absolute within workdir)."
                    },
                    "top_module": {
                        "type": "string",
                        "description": "Top-level module name to link."
                    },
                    "sdc_file": {
                        "type": "string",
                        "description": (
                            "Path to the SDC constraints file. Ask the user whether they "
                            "have a specific one before omitting this -- if they don't, "
                            "omit it to use this project's default constraints.sdc. Either "
                            "way its 'current_design' line is auto-rewritten to top_module, "
                            "so it does not need to already match."
                        )
                    },
                    "liberty_file": {
                        "type": "string",
                        "description": (
                            "Absolute path to a .lib liberty file. Omit this to use the "
                            "default sky130hd tt_025C_1v80 corner -- that default already "
                            "points at a real, confirmed-to-exist file, so do NOT pass "
                            "this at all unless the user actually asked for a different "
                            "library/platform/corner. If they did, call "
                            "list_available_platforms then list_platform_libraries first "
                            "to get the REAL path -- never guess, invent, or retype a "
                            "filename from memory (e.g. typo'd corner names like "
                            "'tt_0250' will simply not exist)."
                        )
                    },
                    "tlef_file": {
                        "type": "string",
                        "description": "Absolute path to a .tlef technology LEF file. Same rule as liberty_file: omit for the default, only set via a confirmed list_platform_libraries result."
                    },
                    "lef_file": {
                        "type": "string",
                        "description": "Absolute path to a merged .lef cell LEF file. Same rule as liberty_file: omit for the default, only set via a confirmed list_platform_libraries result."
                    }
                },
                "required": ["verilog_file", "top_module"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "run_floorplan",
            "description": (
                "STAGE 2/8. initialize_floorplan -die_area -core_area -site; "
                "make_tracks; place_pins -hor_layers -ver_layers; repair_tie_fanout "
                "on the tie-off cell's LO/HI pins (prevents a later run_routing "
                "failure: DRT-0305 'not routable by TritonRoute' on the raw tie-low/"
                "tie-high net). Requires load_design to have completed (via "
                "check_stage_job) first in this workdir. " + _STAGE_JOB_RETURN_NOTE
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "die_area": {
                        "type": "string",
                        "description": "\"llx lly urx ury\" in microns, e.g. \"0 0 1000 1000\"."
                    },
                    "core_area": {
                        "type": "string",
                        "description": "\"llx lly urx ury\" in microns, e.g. \"50 50 950 950\"."
                    },
                    "site": {
                        "type": "string",
                        "description": "Placement site name. Defaults to sky130hd's real site, 'unithd'."
                    },
                    "hor_layers": {
                        "type": "string",
                        "description": "Metal layer for horizontal I/O pins. Defaults to 'met3'."
                    },
                    "ver_layers": {
                        "type": "string",
                        "description": "Metal layer for vertical I/O pins. Defaults to 'met2'."
                    },
                    "tie_cell_master": {
                        "type": "string",
                        "description": "Tie-off cell master name. Defaults to sky130hd's real tie cell, 'sky130_fd_sc_hd__conb_1' (HI/LO pins)."
                    },
                    "tie_separation": {
                        "type": "number",
                        "description": "Max distance between a tie cell and its load before repair_tie_fanout clones it closer. Defaults to ORFS's real default, 0."
                    }
                },
                "required": ["die_area", "core_area"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "run_power_planning",
            "description": (
                "STAGE 3/8. tapcell -distance -tapcell_master [-endcap_master] to "
                "insert welltap/endcap cells, then sources a PDN config and runs "
                "pdngen to build the power grid (VDD/VSS stripes + macro grids). "
                "Requires run_floorplan to have completed first in this workdir. "
                + _STAGE_JOB_RETURN_NOTE
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "distance": {
                        "type": "number",
                        "description": "Tap cell spacing distance. Defaults to sky130hd's real value, 14."
                    },
                    "tapcell_master": {
                        "type": "string",
                        "description": "Tap cell master name. Defaults to sky130hd's real cell, 'sky130_fd_sc_hd__tapvpwrvgnd_1'."
                    },
                    "endcap_master": {
                        "type": "string",
                        "description": (
                            "Endcap cell master name. Optional -- the real sky130hd "
                            "production flow omits this flag entirely; only pass it if "
                            "endcap cells are specifically wanted (e.g. 'sky130_fd_sc_hd__decap_3')."
                        )
                    },
                    "pdn_config": {
                        "type": "string",
                        "description": "Path to a PDN config Tcl file (add_global_connection/define_pdn_grid/add_pdn_stripe directives). Omit to use the real sky130hd default."
                    }
                },
                "required": []
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "run_placement",
            "description": (
                "STAGE 4/8. global_placement -density [-pad_left] [-pad_right] "
                "[-timing_driven] [-routability_driven]; detailed_placement "
                "[-max_displacement] TWICE (second pass flag-less, to mop up "
                "anything the first pass left unresolved); check_placement -verbose. "
                "Requires run_power_planning to have completed first in this "
                "workdir. Typically one of the two slowest stages (with "
                "run_routing) -- global_placement can run well past an hour on a "
                "real design. " + _STAGE_JOB_RETURN_NOTE
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "density": {
                        "type": "number",
                        "description": "Target placement density (0-1). Defaults to sky130hd's real value, 0.60."
                    },
                    "pad_left": {
                        "type": "integer",
                        "description": "Extra site-width padding on the left of each cell. Omit for none."
                    },
                    "pad_right": {
                        "type": "integer",
                        "description": "Extra site-width padding on the right of each cell. Omit for none."
                    },
                    "timing_driven": {
                        "type": "boolean",
                        "description": "Enable timing-driven global placement."
                    },
                    "routability_driven": {
                        "type": "boolean",
                        "description": "Enable routability-driven global placement."
                    },
                    "max_displacement": {
                        "type": "number",
                        "description": "Max legalization displacement for the first detailed_placement pass. Omit for the tool default."
                    }
                },
                "required": []
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "run_clock_tree",
            "description": (
                "STAGE 5/8. clock_tree_synthesis -root_buf -buf_list "
                "[-sink_clustering_enable]; set_propagated_clock (on the named "
                "clock, or all clocks if omitted); a follow-up detailed_placement "
                "TWICE (second pass flag-less, same mop-up pattern as run_placement) "
                "+ check_placement to legalize newly inserted clock buffers. "
                "Requires run_placement to have completed first in this workdir. "
                + _STAGE_JOB_RETURN_NOTE
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "clock_name": {
                        "type": "string",
                        "description": "Clock name from the SDC (e.g. 'core_clock'). Omit to apply to all clocks."
                    },
                    "root_buf": {
                        "type": "string",
                        "description": "Root clock buffer cell. Defaults to 'sky130_fd_sc_hd__clkbuf_4'."
                    },
                    "buf_list": {
                        "type": "string",
                        "description": "Clock buffer cell(s) CTS may use. Defaults to 'sky130_fd_sc_hd__clkbuf_4'."
                    },
                    "sink_clustering": {
                        "type": "boolean",
                        "description": "Enable sink clustering (-sink_clustering_enable). Defaults to true."
                    }
                },
                "required": []
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "run_routing",
            "description": (
                "STAGE 6/8. Its own fresh openroad session (read_liberty; read_db "
                "<run_clock_tree's checkpoint>; read_sdc; source setRC.tcl): "
                "set_global_routing_layer_adjustment; set_routing_layers -signal; "
                "global_route [-congestion_iterations] [-allow_congestion]; "
                "detailed_route -output_drc (first pass); repair_antennas (fixes "
                "REAL antenna violations found on actual routed geometry -- there is "
                "no check_antennas call in this stage); detailed_route again, bare "
                "(second pass -- re-legalizes/re-routes whatever repair_antennas "
                "changed; running detailed_route twice with repair_antennas in "
                "between is intentional); write_def routed.def; then, still in the "
                "same session, estimate_parasitics -global_routing -spef_file "
                "design.spef -- so this ONE stage now produces both routed.def AND "
                "design.spef (extract_parasitics is still available separately for "
                "the more accurate real RC extraction). global_route, both "
                "detailed_route passes, repair_antennas, and estimate_parasitics "
                "failures are each caught individually rather than aborting the "
                "whole stage (confirmed live: global_route can hit a real "
                "congestion/capacity failure (GRT-0183 heap underflow), and "
                "detailed_route can fail independently even when everything before "
                "it genuinely succeeded) -- once check_stage_job reports this job "
                "done, ALWAYS read 'global_route_ok', 'detailed_route_ok' (the "
                "second/final pass), 'detailed_route_first_pass_ok', "
                "'repair_antennas_ok', and 'estimate_parasitics_ok' explicitly and "
                "report them; 'success' only reflects global_route_ok AND "
                "detailed_route_ok (repair_antennas_ok/estimate_parasitics_ok are "
                "informational, same as antenna checks were before) -- "
                "'success'/'routed_def' existing does not by itself guarantee "
                "routing actually completed -- write_def/write_db still run even on "
                "a partial failure so SOME artifact is preserved for inspection. "
                "'spef_file' is only set when 'success' is True. Requires "
                "run_clock_tree to have completed first in this workdir. Typically "
                "the single slowest stage on a real design (detailed_route "
                "especially -- well over an hour is normal for larger designs); "
                "check_stage_job returning status:'running' repeatedly here is "
                "completely expected, not a sign of a hang. "
                + _STAGE_JOB_RETURN_NOTE
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "min_layer": {
                        "type": "string",
                        "description": "Minimum signal routing layer. Defaults to sky130hd's real value, 'met1'."
                    },
                    "max_layer": {
                        "type": "string",
                        "description": "Maximum signal routing layer. Defaults to sky130hd's real value, 'met5'."
                    },
                    "layer_adjustment": {
                        "type": "number",
                        "description": "Global routing layer capacity adjustment. Defaults to 0.15."
                    },
                    "congestion_iterations": {
                        "type": "integer",
                        "description": "Global route congestion-driven iterations. Defaults to 50."
                    },
                    "allow_congestion": {
                        "type": "boolean",
                        "description": "Allow global_route to finish even if congested. Defaults to true."
                    }
                },
                "required": []
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "extract_parasitics",
            "description": (
                "STAGE 7/8, OPTIONAL. run_routing already produces a design.spef of "
                "its own (an estimate_parasitics -global_routing pass run right "
                "after routing) -- only call this when the more accurate real RC "
                "extraction is actually wanted. method='extract' (default): "
                "extract_parasitics -ext_model_file [-corner]; write_spef "
                "design.spef -- the real post-route RC extraction, overwrites "
                "run_routing's estimate. method='estimate': the same cheaper "
                "estimate_parasitics -global_routing -spef_file design.spef "
                "run_routing already did -- calling this again is normally "
                "redundant. Requires run_routing to have completed first in this "
                "workdir. " + _STAGE_JOB_RETURN_NOTE
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "method": {
                        "type": "string",
                        "enum": ["extract", "estimate"],
                        "description": "'extract' for real RC extraction + SPEF (default), 'estimate' for a quick placement/routing-based approximation."
                    },
                    "ext_model_file": {
                        "type": "string",
                        "description": "Path to an OpenRCX extraction rules file. Omit to use sky130hd's real rcx_patterns.rules (only used when method='extract')."
                    },
                    "corner": {
                        "type": "string",
                        "description": "Optional process corner name to extract for."
                    }
                },
                "required": []
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "generate_reports",
            "description": (
                "STAGE 8/8. Re-reads the SPEF from extract_parasitics (if it ran "
                "with method='extract') since parasitics are not preserved in the "
                ".odb checkpoint itself, then runs report_wns; report_tns; "
                "report_checks; report_power; report_design_area. Once done, "
                "returns their combined output as text (not machine-parsed into "
                "numeric fields -- quote numbers directly from this output rather "
                "than guessing). Requires at least run_routing (ideally "
                "extract_parasitics too) to have completed first in this workdir. "
                + _STAGE_JOB_RETURN_NOTE
            ),
            "parameters": {"type": "object", "properties": {}}
        }
    },
    {
        "type": "function",
        "function": {
            "name": "check_stage_job",
            "description": (
                "Poll a job_id returned by load_design/run_floorplan/"
                "run_power_planning/run_placement/run_clock_tree/run_routing/"
                "extract_parasitics/generate_reports. Long-polls SERVER-SIDE for "
                "up to max_wait_seconds (default 60, max 300/5min) before "
                "returning, so you don't need to re-invoke this every second for "
                "a long stage -- one call already covers up to 5 minutes of real "
                "wait. While the job is still running, returns status:'running' "
                "plus a 'log_tail' (last 60 lines) so you can see progress. For a "
                "genuinely long stage (placement, and especially routing, can "
                "exceed an hour on a real design) you WILL need to call this "
                "repeatedly -- that is expected, not a failure. Once the job has "
                "actually finished, returns status:'done' or 'failed' plus that "
                "stage's real result fields (success, checkpoint, and any "
                "stage-specific fields like routed_def/global_route_ok/"
                "detailed_route_ok for run_routing or spef_file for "
                "extract_parasitics) -- this is the ONLY place those fields "
                "appear; the original stage tool call only ever returns a job_id. "
                "Calling this again after a job is done just returns the same "
                "cached final result."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "job_id": {
                        "type": "string",
                        "description": "The job_id returned by the stage tool call."
                    },
                    "max_wait_seconds": {
                        "type": "integer",
                        "description": "How long (seconds) this call may block server-side waiting for the job before returning status:'running' if it's not done yet. Default 60, capped at 300. Use a larger value (e.g. 300) for known-slow stages like run_placement/run_routing to reduce the number of calls needed."
                    }
                },
                "required": ["job_id"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "run_shell_async",
            "description": "Run a shell command asynchronously in the specified directory. Returns a job_id.",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "The shell command to run."},
                    "cwd": {"type": "string", "description": "The directory (relative or absolute within workdir) to run the command in."}
                },
                "required": ["command", "cwd"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "check_job",
            "description": "Check the status of an asynchronous job by its job_id. Returns 'log_tail' always, and 'log' (full content) once done/failed.",
            "parameters": {
                "type": "object",
                "properties": {
                    "job_id": {"type": "string", "description": "The job ID returned by run_shell_async."}
                },
                "required": ["job_id"]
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
                "asap7, nangate45, gf180, ...). Call this if you need to confirm "
                "what's really installed -- e.g. if the user asks for a library "
                "other than the sky130hd default, or if you're unsure a path you're "
                "about to pass to load_design actually exists. Never guess or "
                "type a liberty/tlef/lef filename from memory; look it up here (and "
                "with list_platform_libraries) instead. Deterministic directory "
                "listing -- no arguments needed."
            ),
            "parameters": {"type": "object", "properties": {}}
        }
    },
    {
        "type": "function",
        "function": {
            "name": "list_platform_libraries",
            "description": (
                "List the real liberty (.lib), technology LEF (.tlef), and other "
                ".lef files found under OpenROAD-flow-scripts/flow/platforms/"
                "<platform> (get the platform name from list_available_platforms "
                "first). Use this to get exact, confirmed-to-exist paths before "
                "passing liberty_file/tlef_file/lef_file to load_design -- for the "
                "sky130hd default you do not need this at all (load_design's "
                "built-in defaults already point at the real files), only call this "
                "when a DIFFERENT library/platform/corner is actually requested."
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
                "durable lessons from past runs. Call this early when starting a "
                "new task, especially before a stage that has caused issues before."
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
                "cross-session observations log. Use when a command had to be "
                "retried or hit a real error worth remembering."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string", "description": "The observation to record."}
                },
                "required": ["text"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Read the contents of a file within the workdir. Content is capped to avoid blowing up context.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "The path to the file (relative or absolute within workdir)."}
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
                    "path": {"type": "string", "description": "The path to the file (relative or absolute within workdir)."},
                    "content": {"type": "string", "description": "The content to write to the file."}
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
                    "path": {"type": "string", "description": "The path to the directory (relative or absolute within workdir)."}
                },
                "required": ["path"]
            }
        }
    }
]
