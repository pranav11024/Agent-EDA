import glob
import json
import os
import shutil
import subprocess
import functools

from shared.tools import (
    PLATFORMS_DIR,
    OPENROAD_FLOW_SCRIPTS_ROOT,
    DEFAULT_LEF,
    DEFAULT_KLAYOUT_BIN,
    SESSION_LOG_FILENAME,
    record_session_files,
    resolve_and_validate_path,
    _truncate_for_llm,
    read_file,
    write_file,
    list_dir,
    read_observations,
    append_observation,
    list_available_platforms,
    list_platform_libraries,
)

DEF2STREAM_PY = os.path.join(OPENROAD_FLOW_SCRIPTS_ROOT, "flow", "util", "def2stream.py")

# klayout batch-mode GDS export (def2stream.py) is a single format-conversion
# pass over an already-completed layout, not an open-ended physical-design
# run -- unlike openroad_agent's stages (which can run over an hour and use
# an async job/poll pattern), this is expected to finish in well under a
# minute even on a large design, so it runs synchronously like synth_agent's
# run_yosys_synthesis does.
DEF2STREAM_TIMEOUT_SECONDS = 1800

def _load_session_log(workdir: str) -> dict:
    """
    Read <workdir>/session_log.json (written by synth_agent/openroad_agent's
    tools as they complete real work -- rtl_file, top_module, liberty_file,
    tlef_file, lef_file, sdc_file, routed_def, spef_file). Returns {} if it
    doesn't exist yet (e.g. this agent is being invoked standalone without a
    prior synth/openroad session in this workdir) rather than raising --
    callers fall back to explicit arguments in that case.
    """
    path = os.path.join(workdir, SESSION_LOG_FILENAME)
    if not os.path.exists(path):
        return {}
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)

def _derive_platform_from_lef(lef_file: str) -> str:
    """
    Recover the platform directory name (e.g. 'sky130hd') from a lef_file
    path recorded under OpenROAD-flow-scripts/flow/platforms/<platform>/...
    -- so the right .lyt/.map/gds files can be found automatically without
    the caller having to separately track "which platform did this session
    actually use". Falls back to 'sky130hd' if lef_file isn't under
    PLATFORMS_DIR at all (e.g. a fully custom path).
    """
    try:
        rel = os.path.relpath(os.path.realpath(lef_file), os.path.realpath(PLATFORMS_DIR))
    except ValueError:
        return "sky130hd"
    first_component = rel.split(os.sep)[0]
    if first_component in ("..", ".") or first_component.startswith(".."):
        return "sky130hd"
    return first_component

def _find_one(platform_dir: str, exact_name: str, pattern: str, label: str) -> str:
    exact = os.path.join(platform_dir, exact_name)
    if os.path.exists(exact):
        return exact
    matches = sorted(glob.glob(os.path.join(platform_dir, pattern)))
    if matches:
        return matches[0]
    raise FileNotFoundError(
        f"Could not find a {label} file under platform dir '{platform_dir}' "
        f"(looked for '{exact_name}' and pattern '{pattern}')."
    )

def generate_gds(workdir: str, design_name: str = None, in_def: str = None,
                  platform: str = None, tech_file: str = None, layer_map: str = None,
                  in_files: str = None, seal_file: str = "", allow_empty: str = "",
                  open_viewer: bool = True) -> dict:
    """
    Export a final GDS from a routed DEF via KLayout's def2stream.py, then
    open the result in the KLayout GUI viewer. This is the one real tool this
    agent has -- everything it needs (which design, which routed.def, which
    standard-cell library/platform) is recovered automatically from this
    workdir's session_log.json (written by synth_agent/openroad_agent as they
    complete real work in the SAME shared session workdir), so normally NO
    arguments beyond nothing at all are required if openroad_agent's
    run_routing has already completed here.

    Steps, in order:
      1. Resolve design_name (top_module), in_def (routed.def), and the
         lef_file this session actually used for place-and-route, from
         session_log.json -- unless explicitly overridden by the arguments
         below.
      2. Derive platform (e.g. 'sky130hd') from that lef_file's real path
         under OpenROAD-flow-scripts/flow/platforms/, then resolve tech_file
         (<platform>.lyt), layer_map (<platform>.map), and in_files (the
         platform's standard-cell GDS files under <platform>/gds/) from that
         platform's real directory -- unless explicitly overridden.
      3. Copy the session's merged LEF file into WHICHEVER DIRECTORY in_def
         ITSELF actually lives in (not necessarily workdir/out/ -- in_def can
         point anywhere, e.g. a file copied in by the master agent), renamed
         to 'merged.lef', before running klayout with that same directory as
         its cwd -- the platform's .lyt technology file hardcodes that exact
         relative filename as the LEF to read alongside the DEF, resolved
         relative to in_def's own directory, so it must land there or the DEF
         read fails.
      4. Run: klayout -zz -r <def2stream.py> -rd tech_file=<tech_file>
         -rd layer_map=<layer_map> -rd in_def=<in_def>
         -rd design_name=<design_name> -rd in_files="<in_files>"
         -rd seal_file="<seal_file>" -rd out_file=<workdir>/out/chip.gds
         -rd allow_empty="<allow_empty>"
      5. If that succeeds (chip.gds actually written), launch
         `klayout chip.gds` to open it in KLayout's GUI viewer -- this is
         NOT waited on (it's an interactive GUI window, not a batch job; the
         tool call returns as soon as it's launched, it does not block until
         the viewer window is closed).

    design_name defaults to session_log.json's top_module. in_def defaults to
    session_log.json's routed_def, falling back to workdir/out/routed.def if
    that file exists but wasn't recorded. seal_file/allow_empty default to ""
    (no seal ring, no cells allowed to render empty) -- the real ORFS
    defaults for a normal (non-hardened, non-IP-integration) run. Only pass
    platform/tech_file/layer_map/in_files/seal_file/allow_empty explicitly if
    the user specifically asks for something other than the platform this
    session's place-and-route actually used.

    Raises a clear error (not a fabricated success) if design_name or in_def
    cannot be resolved either way -- this means openroad_agent's run_routing
    hasn't completed in this workdir yet, and GDS export needs a real routed
    DEF to convert.
    """
    workdir = os.path.abspath(workdir)
    session_log = _load_session_log(workdir)
    out_dir = os.path.join(workdir, "out")
    os.makedirs(out_dir, exist_ok=True)

    design_name = design_name or session_log.get("top_module")
    if not design_name:
        raise ValueError(
            "Cannot resolve design_name: no top_module recorded in this workdir's "
            "session_log.json, and none was passed explicitly. Either run "
            "openroad_agent's pipeline in this same workdir first, or pass "
            "design_name explicitly."
        )

    in_def = in_def or session_log.get("routed_def")
    # Resolve a relative in_def against workdir BEFORE checking existence --
    # os.path.exists on a bare relative string like 'routed.def' checks
    # against THIS PROCESS's own cwd, which is not necessarily workdir (e.g.
    # when this tool is imported/called from a script or REPL launched
    # elsewhere) -- confirmed live this can silently pass the existence check
    # against an unrelated file that happens to share the same relative name
    # in the wrong directory, while resolve_and_validate_path (called only
    # afterward) then produces a completely different, correct path. Resolving
    # first means the existence check and the value actually used are always
    # the same path.
    if in_def and not os.path.isabs(in_def):
        in_def = resolve_and_validate_path(in_def, workdir)
    if not in_def or not os.path.exists(in_def):
        fallback = os.path.join(out_dir, "routed.def")
        if os.path.exists(fallback):
            in_def = fallback
    if not in_def or not os.path.exists(in_def):
        raise ValueError(
            "Cannot resolve in_def: no routed_def recorded in this workdir's "
            "session_log.json (and no out/routed.def file present either). "
            "openroad_agent's run_routing stage must complete successfully in "
            "this workdir before GDS export, or pass in_def explicitly."
        )

    session_lef = session_log.get("lef_file") or DEFAULT_LEF
    session_lef = os.path.expanduser(session_lef)
    if not os.path.exists(session_lef):
        raise FileNotFoundError(f"Session LEF file not found: '{session_lef}'")

    resolved_platform = platform or _derive_platform_from_lef(session_lef)
    platform_dir = os.path.join(PLATFORMS_DIR, resolved_platform)
    if not os.path.isdir(platform_dir):
        available = list_available_platforms()
        raise FileNotFoundError(
            f"Platform '{resolved_platform}' not found under {PLATFORMS_DIR}. "
            f"Available platforms: {', '.join(available) if available else '(none found)'}"
        )

    tech_file = tech_file or _find_one(
        platform_dir, f"{resolved_platform}.lyt", "*.lyt", "KLayout technology (.lyt)"
    )
    layer_map = layer_map or _find_one(
        platform_dir, f"{resolved_platform}.map", "*.map", "KLayout layer map (.map)"
    )

    if in_files:
        stdcell_gds_files = in_files
    else:
        gds_dir = os.path.join(platform_dir, "gds")
        found = sorted(glob.glob(os.path.join(gds_dir, "*.gds")))
        if not found:
            raise FileNotFoundError(f"No .gds files found under '{gds_dir}'.")
        stdcell_gds_files = " ".join(found)

    if not os.path.exists(DEF2STREAM_PY):
        raise FileNotFoundError(f"def2stream.py not found at '{DEF2STREAM_PY}'.")

    # Copy the session's merged LEF alongside in_def itself, renamed to the
    # fixed filename 'merged.lef' -- the platform's .lyt technology file
    # hardcodes <lef-files>merged.lef</lef-files>, and KLayout resolves that
    # relative path against the DIRECTORY CONTAINING in_def, NOT the klayout
    # process's cwd (confirmed live: cwd was workdir/out/ with in_def pointing
    # at a DEF copied into workdir's ROOT instead -- e.g. by master_agent's
    # file_paths copy step, which always drops referenced files at workdir
    # root, not workdir/out/ -- and klayout still looked for merged.lef next
    # to in_def, not in cwd, failing with "Unable to open file:
    # <workdir-root>/merged.lef"). So the copy destination MUST be computed
    # from in_def's own real directory, never assumed to be out_dir.
    def_dir = os.path.dirname(os.path.realpath(in_def))
    lef_copy_dest = os.path.join(def_dir, "merged.lef")

    # Any OTHER .lef file left sitting in that same directory (e.g. a stray
    # copy from an earlier/interrupted run, or something a user dropped in
    # manually) MUST be removed first -- confirmed live that klayout's strict
    # LEFDEF reader raises "Duplicate MACRO name: ..." if a second .lef file
    # with overlapping cell definitions is present alongside merged.lef, even
    # though only 'merged.lef' is ever named in the .lyt config. This is not a
    # version/compatibility issue, it's genuinely duplicate cell data on disk
    # -- so in_def's directory must contain exactly one .lef file (merged.lef)
    # before klayout runs.
    for stray in glob.glob(os.path.join(def_dir, "*.lef")):
        if os.path.realpath(stray) != os.path.realpath(lef_copy_dest):
            os.remove(stray)
    if os.path.realpath(session_lef) != os.path.realpath(lef_copy_dest):
        shutil.copy2(session_lef, lef_copy_dest)

    out_file = os.path.join(out_dir, "chip.gds")

    command = [
        DEFAULT_KLAYOUT_BIN, "-zz", "-r", DEF2STREAM_PY,
        "-rd", f"tech_file={tech_file}",
        "-rd", f"layer_map={layer_map}",
        "-rd", f"in_def={in_def}",
        "-rd", f"design_name={design_name}",
        "-rd", f"in_files={stdcell_gds_files}",
        "-rd", f"seal_file={seal_file}",
        "-rd", f"out_file={out_file}",
        "-rd", f"allow_empty={allow_empty}",
    ]

    try:
        proc = subprocess.run(
            command, cwd=def_dir, capture_output=True, text=True,
            timeout=DEF2STREAM_TIMEOUT_SECONDS,
        )
    except FileNotFoundError:
        raise FileNotFoundError(
            f"'{DEFAULT_KLAYOUT_BIN}' could not be executed -- is KLayout installed "
            f"and is this the right binary path (set KLAYOUT_BIN to override)?"
        )

    combined_output = (proc.stdout or "") + (proc.stderr or "")
    success = proc.returncode == 0 and os.path.exists(out_file)

    viewer_launched = False
    if success and open_viewer:
        try:
            subprocess.Popen(
                [DEFAULT_KLAYOUT_BIN, out_file],
                cwd=out_dir, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            viewer_launched = True
        except FileNotFoundError:
            viewer_launched = False

    if success:
        record_session_files(workdir, gds_file=out_file)

    return {
        "success": success,
        "returncode": proc.returncode,
        "chip_gds": out_file if success else None,
        "command_used": " ".join(command),
        "stdout": _truncate_for_llm(combined_output),
        "lef_copied_to": lef_copy_dest,
        "viewer_launched": viewer_launched,
        "design_name": design_name,
        "in_def": in_def,
        "platform": resolved_platform,
        "tech_file": tech_file,
        "layer_map": layer_map,
        "in_files": stdcell_gds_files,
    }

def get_bound_tools(workdir: str, agent_dir: str = None) -> dict[str, callable]:
    """
    Bind workdir to every tool this agent needs -- generate_gds plus the same
    generic file/observation helpers the other agents share from
    shared/tools.py.
    """
    tools = {
        "generate_gds": functools.partial(generate_gds, workdir=workdir),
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
            "name": "generate_gds",
            "description": (
                "Export a final GDS layout from a routed DEF using KLayout's def2stream.py, "
                "then open it in the KLayout GUI viewer. Recovers design_name/in_def/the "
                "platform's tech_file, layer_map, and standard-cell GDS files automatically "
                "from this workdir's session_log.json (written by openroad_agent's "
                "run_routing) -- normally call this with NO arguments at all once "
                "place-and-route has completed in this same session. Copies the session's "
                "merged LEF alongside the DEF/GDS output before running klayout. Use for: "
                "generating a GDS/stream file, exporting a final tapeout-ready layout, "
                "or viewing a routed design in KLayout."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "design_name": {
                        "type": "string",
                        "description": "Top module / design name. Omit to use the top_module recorded for this session."
                    },
                    "in_def": {
                        "type": "string",
                        "description": "Path to the routed DEF file. Omit to use the routed_def recorded for this session (or workdir/out/routed.def)."
                    },
                    "platform": {
                        "type": "string",
                        "description": "Platform name (e.g. 'sky130hd'). Omit to derive it from the session's recorded LEF file path -- only pass this if the user wants a specific different platform confirmed via list_available_platforms."
                    },
                    "tech_file": {
                        "type": "string",
                        "description": "Absolute path to the platform's KLayout technology (.lyt) file. Omit for the platform default."
                    },
                    "layer_map": {
                        "type": "string",
                        "description": "Absolute path to the platform's KLayout layer map (.map) file. Omit for the platform default."
                    },
                    "in_files": {
                        "type": "string",
                        "description": "Space-separated list of standard-cell (and any additional macro) GDS files to merge in. Omit to use all .gds files found under the platform's gds/ directory."
                    },
                    "seal_file": {
                        "type": "string",
                        "description": "Path to a seal-ring GDS file, or empty string for none (default)."
                    },
                    "allow_empty": {
                        "type": "string",
                        "description": "Regex of cell names allowed to render as empty, or empty string (default) to allow none."
                    },
                    "open_viewer": {
                        "type": "boolean",
                        "description": "Whether to launch 'klayout chip.gds' as a GUI viewer after a successful export (default true). This is NOT waited on -- the tool returns immediately after launching it."
                    }
                },
                "required": []
            }
        }
    }
]
