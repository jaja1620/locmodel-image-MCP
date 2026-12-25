"""Engine mode switching for LocModel 3.9+ (``img_gen`` <-> ``vid_gen``).

Why this module exists
----------------------
LocModel 3.9 has **no** model-loading endpoint. ``POST /sdcpp/v1/models/load``
and ``POST /sdcpp/v1/models/switch`` both answer 404, and the sd-server binary
carries no such route either. The loaded model -- and therefore the engine
*mode* the HTTP API runs in -- is fixed by the command line sd-server was
started with. The only supported way to change it is to restart sd-server with
a different ``--diffusion-model`` / component set.

This module does exactly that, and nothing else, under three hard rules:

1. **plan first.** ``action="plan"`` is the default and only reads state. It
   returns the exact command line that would be executed, plus the evidence
   for every component it picked.
2. **explicit confirmation.** ``action="auto"`` refuses to run without
   ``confirm=true``. Whatever is queued or sampling right now is interrupted.
3. **reversible.** The original command line is written to disk before the
   kill; if the new process never becomes ready, the old one is started again
   with the old model.

``action="manual"`` never touches a process: it returns the GUI path
(模型 → 加载视频模型) for users who would rather click it themselves.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

import locmodel_image as core
import locmodel_workflow as workflow

VERSION = "5.0.0"

MODES = ("img_gen", "vid_gen")

#: recipe slot id -> sd-server command line flag.
#: Only flags that are literally present in the sd-server binary are listed;
#: anything else has to be reported as a gap instead of being invented.
SLOT_FLAGS = {
    "diffusion_model": "--diffusion-model",
    "high_noise_diffusion_model": "--high-noise-diffusion-model",
    "uncond_diffusion_model": "--uncond-diffusion-model",
    "llm": "--llm",
    "t5xxl": "--t5xxl",
    "vae": "--vae",
    "tae": "--tae",
    "audio_vae": "--audio-vae",
    "audio_encoder": "--audio-encoder",
    "embeddings_connectors": "--embeddings-connectors",
}

#: model/component flags we own. Every occurrence is rebuilt from the resolved
#: component table, so an image model's VAE can never leak into a video model.
MANAGED_FLAGS = set(SLOT_FLAGS.values()) | {"--clip-vision"}

#: recipe family -> file name fragments for the pieces the recipe does not
#: bundle (the engine takes a single file per slot, never a directory).
VAE_HINTS = {
    "wan22": ("wan2.2_vae", "wan22_vae"),
    "wan21": ("wan_2.1_vae", "wan2.1_vae", "wan21_vae"),
    "ltx": ("video_vae", "ltxvae"),
    "minimax": ("minimax_h3_video_vae", "minimax_video_vae"),
    "hunyuan": ("hunyuan_video_vae", "hunyuanvideo_vae"),
}
AUDIO_VAE_HINTS = {"ltx": ("audio_vae",), "minimax": ("minimax_h3_audio_vae",)}
CONNECTOR_HINTS = {"ltx": ("embeddings_connectors",)}
TEXT_ENCODER_HINTS = {
    "t5xxl": ("umt5", "t5xxl"),
    "llm": ("qwen3-4b-instruct", "qwen3-4b", "qwen3vl-8b"),
}

_READY_TIMEOUT = 180.0


# --- process discovery ------------------------------------------------------
def _ps_processes() -> list[dict]:
    """Every process LocModel could have started, with its full command line.

    One PowerShell call for the whole list: ``Get-CimInstance`` is ~8 s on a
    managed machine, and the discovery path already pays that once, so paying
    it per process name would be pure waste.
    """
    if os.name != "nt":
        return []
    script = ("Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | "
              "Where-Object { $_.Name -match 'sd-server|LocModel' } | "
              "Select-Object ProcessId,ParentProcessId,Name,ExecutablePath,CommandLine | "
              "ConvertTo-Json -Compress -Depth 3")
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True, text=True, timeout=25,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).stdout or ""
    except Exception as exc:  # noqa: BLE001 - discovery must never raise
        core.LOG.debug("process listing failed: %s", exc)
        return []
    text = out.strip()
    if not text:
        return []
    try:
        data = json.loads(text)
    except Exception:
        return []
    if isinstance(data, dict):
        data = [data]
    return [p for p in data if isinstance(p, dict)]


def _allowed_exe_roots(cfg: dict) -> list[str]:
    roots = []
    configured = core.cfg_get(cfg, "engine.exe_roots", None)
    if isinstance(configured, str):
        configured = [configured]
    for item in list(configured or []):
        if item:
            roots.append(str(item).rstrip("\\/").lower())
    # the shipped layout: <LocalAppData>\LocModelData\engines\sd\<build>\sd-server.exe
    local = os.environ.get("LOCALAPPDATA") or ""
    if local:
        roots.append(os.path.join(local, "LocModelData", "engines").rstrip("\\/").lower())
    return roots


def find_engine(cfg: dict) -> dict:
    """The engine process we are allowed to restart, or a reason why not."""
    names = [str(n).lower() for n in core.cfg_get(cfg, "engine.process_names", ["sd-server"])]
    roots = _allowed_exe_roots(cfg)
    procs = _ps_processes()
    candidates = []
    for proc in procs:
        name = str(proc.get("Name") or "").lower()
        exe = str(proc.get("ExecutablePath") or "").lower()
        cmd = str(proc.get("CommandLine") or "")
        if not any(n in name for n in names):
            continue
        if exe and roots and not any(exe.startswith(root) for root in roots):
            continue  # some other sd-server build outside LocModel's tree
        candidates.append({"pid": int(proc.get("ProcessId") or 0),
                           "ppid": int(proc.get("ParentProcessId") or 0),
                           "name": proc.get("Name") or "",
                           "exe": proc.get("ExecutablePath") or "",
                           "cmdline": cmd})
    if not candidates:
        # fall back to the command-line scan the discovery path already caches
        for line in core._process_cmdlines(cfg, force=True).splitlines():
            line = line.strip()
            if not line or not any(n in line.lower() for n in names):
                continue
            candidates.append({"pid": 0, "ppid": 0, "name": "sd-server.exe",
                               "exe": "", "cmdline": line})
    if not candidates:
        return {"ok": False, "reason": "no engine process found: LocModel is not running, "
                                       "or its sd-server has already stopped"}
    # v5.0: LocModel sometimes leaves a second sd-server behind (its parent is
    # already gone), and both bind port 8790. Treating that as "ambiguous" made
    # every switch impossible until the user rebooted the GUI; an orphan cannot
    # be the engine the GUI is driving, so ignore it and say so.
    live = {int(p.get("ProcessId") or 0) for p in procs}
    for cand in candidates:
        cand["orphan"] = bool(cand["ppid"]) and cand["ppid"] not in live
    orphans = [c for c in candidates if c["orphan"]]
    managed = [c for c in candidates if not c["orphan"]]
    warnings = [f"ignoring orphan engine pid={c['pid']} "
                f"(parent pid {c['ppid']} no longer exists)" for c in orphans]
    if len(managed) > 1:
        return {"ok": False,
                "reason": "more than one engine process is running and both look managed: "
                          "decide which one LocModel owns (end the other with "
                          "Stop-Process -Id <pid>) before switching",
                "candidates": candidates}
    if not managed:
        return {"ok": False,
                "reason": "the only engine process left is an orphan (its parent is gone): "
                          "restart LocModel so it owns a fresh engine, then switch",
                "candidates": candidates}
    proc = managed[0]
    if not proc["pid"]:
        return {"ok": False, "reason": "cannot read the engine PID (command line only)",
                "candidates": candidates}
    out = {"ok": True, "process": proc}
    if warnings:
        out["warnings"] = warnings
    return out


# --- command line handling --------------------------------------------------
_TOKEN_RE = re.compile(r'"([^"]*)"|(\S+)')


def split_cmd(cmdline: str) -> list[str]:
    out = []
    for quoted, bare in _TOKEN_RE.findall(cmdline or ""):
        out.append(quoted if quoted else bare)
    return out


def join_cmd(tokens: list[str]) -> str:
    parts = []
    for tok in tokens:
        parts.append(f'"{tok}"' if (" " in tok and not tok.startswith('"')) else tok)
    return " ".join(parts)


def _flag_of(token: str) -> str:
    """Flag name of a token. Long flags fold to lower case, short ones do not:
    LocModel spells width as -W and height as -H, and lower-casing turned those
    into -w / -h (which mean something else entirely)."""
    head = token.split("=", 1)[0].strip()
    return head.lower() if head.startswith("--") else head


def rewrite_cmd(tokens: list[str], components: dict) -> tuple[list[str], dict]:
    """Rebuild the engine command line around a resolved component table.

    Managed flags are removed from their old position and re-emitted from
    ``components``; everything else (``--listen-port``, ``--model-dir``,
    ``--backend``, ``--lora-model-dir`` ...) is kept verbatim so the restarted
    engine answers on the same port with the same runtime tuning.
    """
    kept: list[str] = []
    removed: list[str] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        flag = _flag_of(tok)
        if flag in MANAGED_FLAGS:
            removed.append(flag)
            i += 1 if "=" in tok else 2  # skip the value that follows
            continue
        kept.append(tok)
        i += 1

    # insert the component flags right after the executable, where the model
    # flags sit in LocModel's own layout (order does not matter to the engine,
    # but a readable command line does)
    head = kept[:1]
    tail = kept[1:]
    emitted: list[str] = []
    for slot, path in components.items():
        flag = SLOT_FLAGS.get(slot)
        if not flag or not path:
            continue
        emitted += [flag, str(path)]
    return head + emitted + tail, {"removed": sorted(set(removed)),
                                   "kept": len(tail)}


def _value_of(tokens: list[str], aliases: tuple) -> str | None:
    for i, tok in enumerate(tokens):
        if _flag_of(tok) in aliases:
            if "=" in tok:
                return tok.split("=", 1)[1]
            if i + 1 < len(tokens):
                return tokens[i + 1]
    return None


def _set_flag(tokens: list[str], aliases: tuple, value) -> list[str]:
    """Replace the value of an existing flag (any alias), or append the pair."""
    out: list[str] = []
    hit = False
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if _flag_of(tok) in aliases:
            if "=" in tok:
                out.append(f"{_flag_of(tok)}={value}")
                i += 1
            else:
                out += [tok, str(value)]
                i += 2
            hit = True
            continue
        out.append(tok)
        i += 1
    if not hit:
        out += [aliases[0], str(value)]
    return out


# --- component resolution ---------------------------------------------------
def _index_model_dir(model_dir: Path) -> list[Path]:
    out: list[Path] = []
    if not model_dir.is_dir():
        return out
    for path in model_dir.rglob("*"):
        if path.is_file() and path.suffix.lower() in (
                ".gguf", ".safetensors", ".ckpt", ".bin", ".pt", ".pth"):
            out.append(path)
    return out


def _pick(files: list[Path], hints: tuple, exclude: tuple = ()) -> Path | None:
    """First file whose name contains one of the hints (case folded)."""
    for hint in hints:
        for path in files:
            low = path.name.lower()
            if hint in low and not any(x in low for x in exclude):
                return path
    return None


def _family(recipe_id: str) -> str:
    low = (recipe_id or "").lower().replace("-", "").replace("_", "")
    for key in ("wan22", "wan21", "ltx", "minimax", "hunyuan", "lingbot"):
        if key in low:
            return key
    return ""


#: Directory / file name fragments that mark a video backbone. The engine has no
#: ``kind=video`` filter (both /recipes and /model-files ignore it), so the only
#: reliable signal on disk is the family name.
VIDEO_HINTS = ("wan2.1", "wan2.2", "wan21", "wan22", "ltx", "minimax", "hunyuan",
               "cogvideo", "mochi", "ti2v", "i2v", "t2v", "svd", "h3")
#: Files that live next to a video backbone but are never the backbone itself.
_AUX_HINTS = ("vae", "audio", "text_encoder", "te_", "mmproj", "clip", "t5", "ae.",
              "connector", "lora", "adapter", "processor")


def video_models(model_dir: Path) -> list[Path]:
    """Video backbones under ``model_dir``.

    ``common/`` holds shared encoders and VAEs, and the A14B checkpoints ship as
    a high-noise/low-noise pair that needs two slots -- neither is something a
    single-model switch can load, so both are left out.
    """
    out: list[Path] = []
    for path in _index_model_dir(model_dir):
        rel = f"{path.parent.name}/{path.name}".lower()
        if path.parent.name.lower() in ("common", "loras"):
            continue
        if not any(h in rel for h in VIDEO_HINTS):
            continue
        low = path.name.lower()
        if any(a in low for a in _AUX_HINTS) or "highnoise" in low or "lownoise" in low:
            continue
        out.append(path)
    # the same weights often sit in two folders (e.g. "wan2.1-t2v-1.3b" and
    # "...-1.3b完整"): one entry per file name + size is enough to choose from
    seen = set()
    unique: list[Path] = []
    for path in sorted(out):
        try:
            key = (path.name.lower(), path.stat().st_size)
        except OSError:
            key = (path.name.lower(), 0)
        if key in seen:
            continue
        seen.add(key)
        unique.append(path)
    return unique


def resolve_components(model_path: Path, recipe: dict | None,
                       model_dir: Path, overrides: dict | None = None) -> dict:
    """Map the recipe's slots onto concrete files on this machine.

    Returns ``{"slots": {...}, "gaps": [...], "evidence": {...}}``. A slot that
    cannot be filled is a gap, never a guess: a wrong VAE surfaces as a black
    video ten minutes later, which is far worse than refusing to switch.
    """
    slots: dict = {"diffusion_model": str(model_path)}
    evidence = {"diffusion_model": f"requested model: {model_path.name}"}
    gaps: list[str] = []

    files = _index_model_dir(model_dir)
    recipe = recipe or {}
    family = _family(str(recipe.get("id") or model_path.parent.name))
    wanted = []
    for slot in recipe.get("slots") or []:
        if isinstance(slot, dict) and slot.get("id"):
            wanted.append({"id": slot["id"], "required": bool(slot.get("required")),
                           "category": slot.get("category")})
    req_any = [list(x) for x in (recipe.get("required_any") or []) if isinstance(x, (list, tuple))]

    if overrides:
        for key, val in overrides.items():
            key = str(key).strip().lower()
            if key in SLOT_FLAGS and val:
                slots[key] = str(val)
                evidence[key] = "user override"

    # --- VAE ---------------------------------------------------------------
    if "vae" not in slots:
        if family in VAE_HINTS:
            hit = _pick(files, VAE_HINTS[family])
            if hit:
                slots["vae"] = str(hit)
                evidence["vae"] = f"{family} match: {hit.name}"
        if "vae" not in slots:
            gaps.append(f"vae (no file matching {family or 'this recipe'} in {model_dir})")

    # --- audio vae / connectors (LTX-style audio+video recipes) ------------
    if family in AUDIO_VAE_HINTS and "audio_vae" not in slots:
        hit = _pick(files, AUDIO_VAE_HINTS[family])
        if hit:
            slots["audio_vae"] = str(hit)
            evidence["audio_vae"] = f"name match: {hit.name}"
    if family in CONNECTOR_HINTS and "embeddings_connectors" not in slots:
        hit = _pick(files, CONNECTOR_HINTS[family])
        if hit:
            slots["embeddings_connectors"] = str(hit)
            evidence["embeddings_connectors"] = f"name match: {hit.name}"

    # --- text encoders ----------------------------------------------------
    for slot in ("t5xxl", "llm"):
        if slot in slots:
            continue
        if not any(w["id"] == slot for w in wanted):
            continue
        hit = _pick(files, TEXT_ENCODER_HINTS[slot])
        if hit:
            slots[slot] = str(hit)
            evidence[slot] = f"name match: {hit.name}"
        else:
            gaps.append(f"{slot} (recipe requires it, nothing matching on this machine)")

    # --- slots we have no flag for ----------------------------------------
    for want in wanted:
        slot = want["id"]
        if slot in SLOT_FLAGS or slot in slots:
            continue
        if want["required"]:
            gaps.append(f"{slot} (required by the recipe, but sd-server has no flag we "
                        f"can verify for it -- start it from the LocModel GUI instead)")

    # ``required_any`` groups: at least one member has to be present
    for group in req_any:
        if not any(slot in slots for slot in group):
            gaps.append("one of " + "/".join(group) + " (recipe needs any one of them)")

    return {"slots": slots, "gaps": gaps, "evidence": evidence,
            "family": family, "recipe_id": (recipe or {}).get("id")}


# --- state ------------------------------------------------------------------
def _state_path() -> Path:
    return Path(core.active_config_path()).parent / "switch_state.json"


def _write_state(payload: dict) -> None:
    try:
        _state_path().write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                                 encoding="utf-8")
    except Exception as exc:  # noqa: BLE001 - never block a switch on bookkeeping
        core.LOG.debug("cannot write switch state: %s", exc)


def last_state() -> dict:
    try:
        return json.loads(_state_path().read_text(encoding="utf-8"))
    except Exception:
        return {}


# --- live engine facts ------------------------------------------------------
def engine_snapshot(cfg: dict) -> dict:
    base, port, src = core.base_url(cfg=cfg)
    caps = {}
    try:
        code, obj = core.http_json(base + "/sdcpp/v1/capabilities", timeout=20)
        if code == 200 and isinstance(obj, dict):
            caps = obj
    except Exception as exc:  # noqa: BLE001
        core.LOG.debug("capabilities probe failed: %s", exc)
    model = caps.get("model") if isinstance(caps.get("model"), dict) else {}
    return {
        "base": base,
        "port": port,
        "discovered_by": src,
        "current_mode": caps.get("current_mode"),
        "supported_modes": caps.get("supported_modes") or [],
        "model_name": model.get("name"),
        "model_path": model.get("path"),
        "reachable": bool(caps),
    }


def recipes_by_id(cfg: dict) -> list[dict]:
    try:
        code, obj = core.http_json(core.base_url(cfg=cfg)[0] + "/sdcpp/v1/recipes", timeout=25)
        if code == 200 and isinstance(obj, dict):
            return [r for r in (obj.get("recipes") or []) if isinstance(r, dict)]
    except Exception as exc:  # noqa: BLE001
        core.LOG.debug("recipes probe failed: %s", exc)
    return []


def _recipe_for(model_path: Path, recipes: list[dict]) -> tuple[dict | None, str]:
    return workflow.match_recipe(model_path.name, recipes)


# --- the three actions ------------------------------------------------------
def _impact(tokens: list[str], mode: str, width, height, steps) -> list[str]:
    """What the caller is about to lose, plus the inherited settings that bite."""
    out = [
        "the running sd-server is terminated: anything sampling or queued right now is lost",
        f"the engine is restarted outside the LocModel GUI; reopen its {mode} tab if the panel "
        "looks stale",
    ]
    size_w = width if width is not None else _value_of(tokens, ("-W", "--width"))
    size_h = height if height is not None else _value_of(tokens, ("-H", "--height"))
    if width is None and height is None and size_w and size_h:
        out.append(f"frame size is inherited from the current command line ({size_w}x{size_h}); "
                   "video models usually want something smaller -- pass width= and height=")
    step_val = steps if steps is not None else _value_of(tokens, ("--steps",))
    if steps is None and step_val:
        out.append(f"--steps is inherited ({step_val}); pass steps= to change it")
    return out


def plan(cfg: dict | None = None, mode: str = "vid_gen", model: str | None = None,
         components: dict | None = None, steps: int | None = None,
         extra_args: list[str] | None = None, model_dir: str | None = None,
         width: int | None = None, height: int | None = None) -> dict:
    cfg = cfg or core.load_config()
    mode = (mode or "").strip()
    if mode not in MODES:
        return {"ok": False, "error": f"mode must be one of {MODES}", "stage": "validate"}

    snap = engine_snapshot(cfg)
    if not snap["reachable"]:
        return {"ok": False, "error": "the engine is not answering; start LocModel first",
                "stage": "snapshot", "engine": snap}

    proc = find_engine(cfg)
    if not proc.get("ok"):
        return {"ok": False, "error": proc.get("reason"), "stage": "process",
                "candidates": proc.get("candidates") or [], "engine": snap}
    process = proc["process"]

    tokens = split_cmd(process["cmdline"])
    if not tokens:
        return {"ok": False, "error": "cannot read the engine command line", "stage": "cmdline"}

    # which model are we switching *to*?
    mdir = model_dir
    if not mdir:
        for i, tok in enumerate(tokens):
            if _flag_of(tok) in ("--model-dir", "-m") and i + 1 < len(tokens):
                mdir = tokens[i + 1]
                break
    target = (model or "").strip()
    current_path = snap.get("model_path") or ""
    if not target:
        if mode == snap.get("current_mode"):
            return {"ok": False, "stage": "validate",
                    "error": f"the engine is already in {mode}",
                    "hint": "pass model= to load a different model in the same mode"}
        if mode == "vid_gen":
            # v5.0: inheriting the loaded image model into vid_gen only produces
            # "current model does not support vid_gen" at submit time, so offer
            # the video backbones on this machine instead of guessing one.
            cands = video_models(Path(mdir)) if mdir else []
            if len(cands) == 1:
                target = str(cands[0])
            else:
                return {"ok": False, "stage": "validate",
                        "error": "no model= given for vid_gen and the loaded model is an "
                                 "image model, so it cannot serve vid_gen",
                        "candidates": [str(p) for p in cands],
                        "hint": (f"pass model= with one of the {len(cands)} video backbones "
                                 f"under {mdir}") if cands
                                else "no video backbone found under the model dir; "
                                     "install one in LocModel first"}
        else:
            target = current_path
            if not target:
                return {"ok": False, "stage": "validate",
                        "error": "no model= given and the engine does not report its model file"}
    target_path = Path(target)
    if not target_path.is_absolute():
        # a bare file name: resolve against the engine --model-dir
        if not mdir:
            return {"ok": False, "stage": "validate",
                    "error": f"cannot resolve model {target!r} without --model-dir",
                    "hint": "pass an absolute path"}
        hits = [p for p in Path(mdir).rglob(target_path.name)]
        if not hits:
            return {"ok": False, "stage": "validate",
                    "error": f"no file named {target_path.name} under {mdir}"}
        target_path = hits[0]
    if not target_path.is_file():
        return {"ok": False, "stage": "validate",
                "error": f"model file does not exist: {target_path}"}
    if mode == "vid_gen":
        rel = f"{target_path.parent.name}/{target_path.name}".lower()
        if not any(h in rel for h in VIDEO_HINTS) or \
                any(a in target_path.name.lower() for a in _AUX_HINTS):
            cands = video_models(Path(mdir)) if mdir else []
            return {"ok": False, "stage": "validate",
                    "error": f"{target_path.name} does not look like a video backbone, so "
                             "the engine would answer vid_gen with 'current model does not "
                             "support vid_gen'",
                    "candidates": [str(p) for p in cands],
                    "hint": "pass model= with a video backbone"}

    recipes = recipes_by_id(cfg)
    recipe, level = _recipe_for(target_path, recipes)
    resolved = resolve_components(target_path, recipe, target_path.parent.parent,
                                  overrides=components)

    cmd_tokens, cmd_meta = rewrite_cmd(tokens, resolved["slots"])

    # overrides replace the value of the matching flag pair; the old command
    # line is the default, which is how a 1024x1024 image setting would leak
    # into a video model unless the caller says otherwise
    if steps is not None:
        if not 1 <= int(steps) <= 100:
            return {"ok": False, "stage": "validate",
                    "error": "steps must be within the engine's own 1..100"}
        cmd_tokens = _set_flag(cmd_tokens, ("--steps",), int(steps))
    for label, value, aliases in (("width", width, ("-W", "--width")),
                                  ("height", height, ("-H", "--height"))):
        if value is None:
            continue
        ival = int(value)
        if ival <= 0 or ival % 8:
            return {"ok": False, "stage": "validate",
                    "error": f"{label}={ival} is not a positive multiple of 8"}
        cmd_tokens = _set_flag(cmd_tokens, aliases, ival)

    if extra_args:
        cmd_tokens += [str(a) for a in extra_args]

    return {
        "ok": True,
        "stage": "plan",
        "action": "plan",
        "engine": snap,
        "process": {"pid": process["pid"], "name": process["name"], "exe": process["exe"]},
        "target": {
            "mode": mode,
            "model": str(target_path),
            "recipe_id": resolved["recipe_id"],
            "recipe_match": level,
            "components": resolved["slots"],
            "evidence": resolved["evidence"],
            "gaps": resolved["gaps"],
        },
        "command": {
            "current": join_cmd(tokens),
            "next": join_cmd(cmd_tokens),
            "tokens": cmd_tokens,
            **cmd_meta,
        },
        "impact": _impact(tokens, mode, width, height, steps),
        "safe": not resolved["gaps"],
        "needs_confirm": True,
    }


def manual_guide(mode: str = "vid_gen") -> dict:
    return {
        "ok": True,
        "action": "manual",
        "mode": mode,
        "steps": [
            "LocModel 主界面 → 左侧「模型」→ 选择视频模型（如 Wan2.2-TI2V-5B / LTX-2.3）",
            "点「加载模型」，等状态栏出现模型名（大模型 1-3 分钟）",
            "回到「视频」选项卡 → 生成视频；此时引擎的 current_mode 变成 vid_gen",
            "切回画图：模型 → 选回图像模型（如 z-image-turbo）→ 加载",
            "加载完在对话里说一句「引擎已就绪」，我重新探测当前模式与可用参数",
        ],
        "note": "手动加载不会中断正在生成的任务，MCP 也不需要重启；"
                "切换后建议重新调用 engine_capabilities / params，让参数表跟着新模式刷新。",
    }


def _wait_ready(cfg: dict, want_mode: str, want_model: Path, timeout: float) -> dict:
    deadline = time.monotonic() + max(10.0, timeout)
    last = {}
    while time.monotonic() < deadline:
        time.sleep(2.0)
        snap = engine_snapshot(cfg)
        last = snap
        if not snap["reachable"]:
            continue
        same_mode = snap.get("current_mode") == want_mode
        cur = Path(str(snap.get("model_path") or "")).name.lower()
        same_model = cur == want_model.name.lower() or not cur
        if same_mode and same_model:
            return {"ready": True, "engine": snap, "waited_s": round(
                max(0.0, timeout - (deadline - time.monotonic())), 1)}
    return {"ready": False, "engine": last}


def _start(cmd_tokens: list[str], cwd: str | None) -> dict:
    flags = 0
    if os.name == "nt":
        flags = (getattr(subprocess, "DETACHED_PROCESS", 0)
                 | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
    try:
        proc = subprocess.Popen(cmd_tokens, cwd=cwd or None, close_fds=True,
                                creationflags=flags,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                stdin=subprocess.DEVNULL)
        return {"ok": True, "pid": proc.pid}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


def _kill(pid: int) -> dict:
    try:
        res = subprocess.run(["taskkill", "/F", "/PID", str(pid)],
                             capture_output=True, text=True, timeout=25)
        return {"ok": res.returncode == 0, "rc": res.returncode,
                "out": (res.stdout or res.stderr or "").strip()[:400]}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


def execute(cfg: dict | None = None, mode: str = "vid_gen", model: str | None = None,
            confirm: bool = False, components: dict | None = None,
            steps: int | None = None, extra_args: list[str] | None = None,
            timeout_s: int = 180, allow_gaps: bool = False,
            width: int | None = None, height: int | None = None) -> dict:
    """Kill and restart the engine. Only reachable with ``confirm=true``."""
    if not confirm:
        return {"ok": False, "stage": "confirm", "error":
                "action='auto' restarts the engine and interrupts any running job. "
                "Run it once with action='plan', check the command line, then repeat "
                "with action='auto' and confirm=true."}
    plan_res = plan(cfg, mode=mode, model=model, components=components,
                    steps=steps, extra_args=extra_args, width=width, height=height)
    if not plan_res.get("ok"):
        return plan_res
    if plan_res["engine"]["current_mode"] == mode and not model:
        return {"ok": False, "stage": "validate", "error": f"already in {mode}"}
    if plan_res["target"]["gaps"] and not allow_gaps:
        return {"ok": False, "stage": "components", "error":
                "unresolved components: " + "; ".join(plan_res["target"]["gaps"]),
                "hint": "pass components={slot: path} explicitly, or use action='manual'",
                "plan": plan_res}

    cfg = cfg or core.load_config()
    old_tokens = split_cmd(plan_res["command"]["current"])
    old_state = {
        "saved_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "pid": plan_res["process"]["pid"],
        "exe": plan_res["process"]["exe"],
        "tokens": old_tokens,
        "model": plan_res["engine"].get("model_path"),
        "mode": plan_res["engine"].get("current_mode"),
    }
    _write_state({**old_state, "pending": {"mode": mode,
                                           "model": plan_res["target"]["model"],
                                           "tokens": plan_res["command"]["tokens"]}})

    killed = _kill(plan_res["process"]["pid"])
    if not killed.get("ok"):
        return {"ok": False, "stage": "kill", "error": "cannot stop the running engine",
                "detail": killed, "plan": plan_res}

    # give the port back before binding it again
    for _ in range(20):
        time.sleep(0.5)
        try:
            if not core.probe(plan_res["engine"]["base"], cfg):
                break
        except Exception:  # noqa: BLE001
            break

    started = _start(plan_res["command"]["tokens"] or old_tokens,
                     cwd=str(Path(plan_res["process"]["exe"]).parent) if plan_res["process"]["exe"] else None)
    if not started.get("ok"):
        rollback = _start(old_tokens, cwd=None)
        return {"ok": False, "stage": "start", "error": "the new engine process did not start",
                "detail": started, "rollback": rollback, "plan": plan_res}

    waited = _wait_ready(cfg, mode, Path(plan_res["target"]["model"]), float(timeout_s))
    if not waited.get("ready"):
        _kill(started["pid"])
        rollback = _start(old_tokens, cwd=None)
        back = _wait_ready(cfg, plan_res["engine"].get("current_mode") or "img_gen",
                           Path(str(plan_res["engine"].get("model_path") or "x.gguf")), 90)
        return {"ok": False, "stage": "verify",
                "error": f"the engine never reported mode={mode} within {timeout_s}s",
                "engine_now": waited.get("engine"),
                "rollback": {"started": rollback, "ready": back.get("ready"),
                             "model": (back.get("engine") or {}).get("model_name")},
                "plan": plan_res}

    after = waited["engine"]
    _write_state({**old_state, "applied": {"mode": after.get("current_mode"),
                                           "model": after.get("model_path"),
                                           "at": time.strftime("%Y-%m-%dT%H:%M:%S")}})

    # refresh the module-level contract so the next /params call describes the
    # model that is actually loaded now
    adopted = {}
    try:
        code, caps = core.http_json(after["base"] + "/sdcpp/v1/capabilities", timeout=20)
        if code == 200 and isinstance(caps, dict):
            adopted = workflow.adopt_capabilities(caps)
            core.recipe_probe(after["base"], cfg, caps, refresh=True)
    except Exception as exc:  # noqa: BLE001
        core.LOG.debug("post-switch refresh failed: %s", exc)

    return {
        "ok": True,
        "stage": "done",
        "action": "auto",
        "before": {"mode": plan_res["engine"]["current_mode"],
                   "model": plan_res["engine"].get("model_path"),
                   "pid": plan_res["process"]["pid"]},
        "after": {"mode": after.get("current_mode"),
                  "model": after.get("model_path"),
                  "model_name": after.get("model_name"),
                  "pid": started.get("pid"),
                  "supported_modes": after.get("supported_modes")},
        "target": plan_res["target"],
        "command": plan_res["command"]["next"],
        "rollback_command": join_cmd(old_tokens),
        "waited_s": waited.get("waited_s"),
        "adopted": adopted,
    }

# --- read-only: capabilities / model files / refresh ------------------------
CAPABILITIES_PATH = "/sdcpp/v1/capabilities"
MODEL_FILES_PATH = "/sdcpp/v1/model-files"
REFRESH_PATH = "/sdcpp/v1/models/refresh"


def _basename(path: str) -> str:
    return str(path or "").replace("\\", "/").rsplit("/", 1)[-1]


def _model_dir_of(cfg: dict | None = None) -> Path | None:
    """The ``--model-dir`` the running engine was started with, or None."""
    proc = find_engine(cfg or {})
    if not proc.get("ok"):
        return None
    tokens = split_cmd(proc["process"]["cmdline"])
    for i, tok in enumerate(tokens):
        if _flag_of(tok) in ("--model-dir", "-m") and i + 1 < len(tokens):
            return Path(tokens[i + 1])
    return None


def engine_capabilities(cfg: dict | None = None, raw: bool = True) -> dict:
    """Read /capabilities verbatim -- the only authority on modes and limits.

    Nothing is inferred here: whatever the engine says is what the answer says,
    so a wrong claim about vid_gen support can be traced back to this payload.
    """
    cfg = cfg or core.load_config()
    base, _port, src = core.base_url(cfg=cfg)
    out = {"endpoint": CAPABILITIES_PATH, "engine_base": base, "discovered_by": src,
           "reachable": False}
    try:
        code, obj = core.http_json(base + CAPABILITIES_PATH, timeout=25)
    except Exception as exc:  # noqa: BLE001
        out["error"] = f"{type(exc).__name__}: {exc}"
        return out
    out["http_status"] = code
    out["reachable"] = code == 200
    if code != 200 or not isinstance(obj, dict):
        out["error"] = f"the engine answered {code}; expected a capabilities object"
        return out
    caps = obj.get("capabilities") if isinstance(obj.get("capabilities"), dict) else obj
    out["current_mode"] = caps.get("current_mode")
    out["supported_modes"] = list(caps.get("supported_modes") or [])
    out["generation_model_selection"] = caps.get("generation_model_selection")
    out["version"] = caps.get("version") or caps.get("engine_version")
    out["limits"] = caps.get("limits")
    out["features"] = caps.get("features")
    if raw:
        out["raw"] = obj
    return out


def list_model_files(cfg: dict | None = None, kind: str = "all") -> dict:
    """Read /model-files and split it into image / video backbones.

    The engine has no ``kind`` field on this endpoint, so the split is by
    keyword on the file name and is reported as such -- no silent guessing.
    """
    cfg = cfg or core.load_config()
    kind = (kind or "all").strip().lower()
    if kind not in ("all", "image", "video"):
        raise ValueError(f"kind={kind!r} is not one of video / image / all")
    base, _port, src = core.base_url(cfg=cfg)
    out = {"endpoint": MODEL_FILES_PATH, "engine_base": base, "discovered_by": src,
           "reachable": False, "kind": kind, "video": [], "image": [], "aux": [],
           "errors": [], "note": ""}
    try:
        code, obj = core.http_json(base + MODEL_FILES_PATH, timeout=25)
    except Exception as exc:  # noqa: BLE001
        out["error"] = f"{type(exc).__name__}: {exc}"
        return out
    out["http_status"] = code
    out["reachable"] = code == 200
    if code != 200:
        out["error"] = f"the engine answered {code}"
        return out
    files = []
    if isinstance(obj, dict):
        out["errors"] = obj.get("errors") or []
        raw_files = obj.get("files") or obj.get("items") or []
        for item in raw_files:
            if isinstance(item, str):
                files.append({"name": item, "path": item})
            elif isinstance(item, dict):
                files.append({"name": item.get("name") or _basename(item.get("path") or ""),
                              "path": item.get("path") or item.get("name") or "",
                              "size": item.get("size"),
                              "family": item.get("family") or item.get("arch")})
    elif isinstance(obj, list):
        files = [{"name": x, "path": x} for x in obj if isinstance(x, str)]
    mdir = _model_dir_of(cfg)
    video_names = {p.name.lower() for p in video_models(mdir)} if mdir else set()
    if not mdir:
        out["note"] = ("the engine command line carries no --model-dir, so video backbones "
                       "are classified by recipe family only")
    for item in files:
        low = (item.get("name") or "").lower()
        if any(low.endswith(ext) for ext in (".safetensors", ".gguf", ".ckpt", ".pt", ".bin")) \
                and low in video_names:
            item["kind"] = "video"
            out["video"].append(item)
        elif any(h in low for h in _AUX_HINTS):
            item["kind"] = "aux"
            out["aux"].append(item)
        else:
            item["kind"] = "image"
            out["image"].append(item)
    if not files:
        out["note"] = (out.get("note") + "; " if out.get("note") else "") + \
                      ("the engine lists no weight files; it usually only sees the folder "
                       "given as --model-dir, so weights outside it are loaded via the GUI")
        # 3.9 answers this endpoint with files=[] even when --model-dir is full of
        # weights, so a read-only scan of that folder is what actually answers
        # "which model= can I pass". Labelled as local so it is never mistaken
        # for the engine's own answer.
        local_files = _index_model_dir(mdir) if mdir else []
        weights = [p for p in local_files
                   if p.suffix.lower() in (".gguf", ".safetensors", ".ckpt", ".pt")][:200]
        for path in weights:
            low = path.name.lower()
            item = {"name": path.name, "path": str(path),
                    "size": path.stat().st_size if path.is_file() else None}
            if low in video_names:
                item["kind"] = "video"
                out["video"].append(item)
            elif any(h in low for h in _AUX_HINTS) or any(
                    h in path.parent.name.lower() for h in ("common", "loras")):
                item["kind"] = "aux"
                out["aux"].append(item)
            else:
                item["kind"] = "image"
                out["image"].append(item)
        if weights:
            out["source"] = f"local scan of --model-dir {mdir} (the engine reported none)"
            out["scanned"] = len(weights)
    if kind == "video":
        out["files"] = out["video"]
    elif kind == "image":
        out["files"] = out["image"]
    else:
        out["files"] = out["video"] + out["image"] + out["aux"]
    return out


def refresh_models(cfg: dict | None = None, wait_s: float = 5.0) -> dict:
    """Ask the engine to rescan its model directory. Idempotent, no job, no reload."""
    cfg = cfg or core.load_config()
    base, _port, src = core.base_url(cfg=cfg)
    out = {"endpoint": REFRESH_PATH, "engine_base": base, "discovered_by": src,
           "requested": False, "note": ""}
    try:
        code, obj = core.http_json(base + REFRESH_PATH, method="POST",
                                   payload={}, timeout=max(10.0, float(wait_s) + 10.0))
    except Exception as exc:  # noqa: BLE001
        out["error"] = f"{type(exc).__name__}: {exc}"
        return out
    out["http_status"] = code
    out["requested"] = code in (200, 202)
    if isinstance(obj, dict):
        out["engine_answer"] = {k: v for k, v in obj.items() if k != "files"}
        if obj.get("files") is not None:
            out["file_count"] = len(obj.get("files") or [])
    if not out["requested"]:
        out["note"] = f"the engine answered {code}; nothing was rescanned"
    else:
        out["note"] = ("the engine rescanned its model directory; the loaded model is "
                       "unchanged -- switch_mode is what actually changes it")
    return out


# --- read-only: DGL scripts -------------------------------------------------
DGL_SCRIPTS_PATH = "/sdcpp/v1/dgl/scripts"


def list_dgl_scripts(cfg: dict | None = None) -> dict:
    """List the engine's DGL scripts. Read-only: nothing is compiled or queued.

    LocModel 3.9 answers this endpoint with an empty list unless a ``--dgl-dir``
    was passed at start-up, so the local scan below is what usually explains
    *why* it is empty. Script execution (``POST /sdcpp/v1/dgl/jobs``) stays out
    of v5.0 on purpose -- it runs arbitrary code inside the engine process.
    """
    cfg = cfg or core.load_config()
    base, _port, src = core.base_url(cfg=cfg)
    out = {"endpoint": DGL_SCRIPTS_PATH, "engine_base": base,
           "discovered_by": src, "reachable": False, "scripts": [],
           "local_dirs": [], "note": ""}
    try:
        code, obj = core.http_json(base + DGL_SCRIPTS_PATH, timeout=25)
        out["reachable"] = code == 200
        out["http_status"] = code
        if code == 200:
            if isinstance(obj, dict):
                out["scripts"] = obj.get("scripts") or obj.get("items") or []
            elif isinstance(obj, list):
                out["scripts"] = obj
    except Exception as exc:  # noqa: BLE001
        out["http_status"] = None
        out["error"] = f"{type(exc).__name__}: {exc}"

    # where would the engine look?
    dirs: list[str] = []
    proc = find_engine(cfg)
    if proc.get("ok"):
        tokens = split_cmd(proc["process"]["cmdline"])
        for i, tok in enumerate(tokens):
            if _flag_of(tok) == "--dgl-dir" and i + 1 < len(tokens):
                dirs.append(tokens[i + 1])
    local = os.environ.get("LOCALAPPDATA") or ""
    if local:
        for guess in (os.path.join(local, "LocModelData", "dgl"),
                      os.path.join(local, "LocModel", "dgl")):
            if os.path.isdir(guess):
                dirs.append(guess)
    for d in dirs:
        files = []
        try:
            files = sorted(x.name for x in Path(d).glob("*.py"))[:50]
        except Exception:  # noqa: BLE001
            pass
        out["local_dirs"].append({"path": d, "exists": os.path.isdir(d), "scripts": files})
    if not dirs:
        out["local_dirs"].append({"path": None, "exists": False, "scripts": [],
                                  "why": "the engine was started without --dgl-dir"})
    if not out["scripts"]:
        out["note"] = ("the engine reports no DGL scripts; pass --dgl-dir at LocModel "
                       "start-up to expose a script folder (execution lands in v5.1)")
    return out


# --- read-only: the load_model compatibility shim ---------------------------
def explain_load_model(cfg: dict | None = None, model: str = "",
                       probe: bool = False) -> dict:
    """What ``load_model`` can honestly do on this engine.

    LocModel 3.9 serves neither ``/sdcpp/v1/models/load`` nor
    ``/sdcpp/v1/models/switch`` (both 404, and neither string exists in the
    sd-server binary). The tool keeps its name and signature -- existing callers
    must not break -- but it now answers with the switch paths that do work
    instead of firing four doomed HTTP requests.
    """
    cfg = cfg or core.load_config()
    model = (model or "").strip()
    snap = engine_snapshot(cfg) if cfg else {}
    current = snap.get("model_path") or snap.get("model_name") or ""
    if model and current and Path(str(current)).name.lower() == Path(model).name.lower():
        return {"ok": True, "already_loaded": True, "model": model,
                "mode": snap.get("current_mode"),
                "message": f"{Path(model).name} is already the loaded model"}

    if probe:
        base = snap.get("base") or core.base_url(cfg=cfg)[0]
        try:
            code, obj = core.http_json(base + "/sdcpp/v1/models/load", timeout=20,
                                       payload={"model": model}, method="POST")
            if code in (200, 202):
                return {"ok": True, "probed": True, "http_status": code,
                        "engine_said": obj, "message": "this engine does accept "
                        "models/load; re-run with the classic load_model path"}
        except Exception as exc:  # noqa: BLE001
            snap["probe_error"] = f"{type(exc).__name__}: {exc}"

    return {
        "ok": False,
        "supported": False,
        "model_wanted": model,
        "current_model": current,
        "current_mode": snap.get("current_mode"),
        "reason": "LocModel 3.9 exposes no model-loading endpoint: "
                  "POST /sdcpp/v1/models/load and /sdcpp/v1/models/switch both "
                  "return 404, and the sd-server binary contains neither route",
        "instead": [
            "switch_mode(action='plan', mode='vid_gen', model=...) then "
            "switch_mode(action='auto', confirm=true) -- the MCP restarts the engine "
            "on the new model (interrupts running jobs)",
            "switch_mode(action='manual') -- returns the GUI click path and touches nothing",
        ],
        "gui_path": "LocModel → 模型 → 选择模型 → 加载模型",
        "probe_hint": "set engine.allow_load_probe=true in the config to keep trying the "
                      "old protocol against a different engine build",
    }
