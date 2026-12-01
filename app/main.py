"""AGPL HTTP wrapper for a pinned OrcaSlicer CLI build."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import Annotated
from urllib.parse import urlparse

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import RedirectResponse

from .api_guard import ApiGuard, GuardLimits, bounded_setting
from .fdm_geometry_stability import source_is_rod_like
from .native_supervisor import NativeError, NativeSupervisor
from .printers import AUTO, PrinterConfigError, PrinterRegistry, RoutingDecision, RoutingError, load_registry, route_printer
from .print_settings import PrintSettingError, advertised, apply_settings, effective_settings, requested_settings
from .project_builder import (
    build_project_command,
    inspect_project_3mf,
    inspect_stl,
    printed_rotations,
    repair_project_plate_layout,
    sha256_file,
    verify_project_command,
)


QUALITY = {
    "draft": {"label": "Draft", "layer_height": "0.28"},
    "balanced": {"label": "Balanced", "layer_height": "0.20"},
    "fine": {"label": "Fine", "layer_height": "0.12"},
}
STRENGTH = {
    "prototype": {"label": "Prototype", "wall_loops": "2"},
    "functional": {"label": "Functional", "wall_loops": "3"},
    "load_bearing": {"label": "Load bearing", "wall_loops": "5"},
}

ORCA_VERSION = os.getenv("ORCA_VERSION", "2.5.1")
ORCA_BIN = Path(os.getenv("ORCA_BIN", "/opt/orca/squashfs-root/AppRun"))
PROFILE_ROOT = Path(os.getenv("PROFILE_ROOT", "/app/profiles"))
SOURCE_CODE_URL = os.getenv("SOURCE_CODE_URL", "")
# Bounded settings fail startup on invalid or widened values (upload ceiling, STL complexity, native deadline).
MAX_UPLOAD_BYTES = bounded_setting("MAX_UPLOAD_BYTES", 50 * 1024 * 1024, 84, 50 * 1024 * 1024, integer=True)
MAX_STL_TRIANGLES = bounded_setting("MAX_STL_TRIANGLES", 1_000_000, 1, 1_000_000, integer=True)
MAX_STL_LINE_BYTES = 4096
SLICE_TIMEOUT_SECONDS = bounded_setting("SLICE_TIMEOUT_SECONDS", 180, 1, 180, integer=True)
MAX_PREVIEW_MOVES = int(os.getenv("MAX_PREVIEW_MOVES", "30000"))
MAX_PROJECT_QUANTITY = int(os.getenv("MAX_PROJECT_QUANTITY", "50"))
MAX_PROJECT_BYTES = int(os.getenv("MAX_PROJECT_BYTES", str(80 * 1024 * 1024)))
ORCA_RESOURCE_ROOT = Path(os.getenv("ORCA_RESOURCE_ROOT", "/opt/orca/squashfs-root/resources/profiles"))
ENABLE_EXPERIMENTAL_PROJECT_API = os.getenv("ENABLE_EXPERIMENTAL_PROJECT_API", "0").strip().lower() in {"1", "true", "yes"}
# One server-to-server bearer token protects every /v1/* route and the detailed
# /health. The ApiGuard ASGI layer checks it before any body byte is received; the
# Workpiece website sends it as WORKPIECE_FDM_SLICER_TOKEN.
WORKPIECE_PROJECT_API_TOKEN = os.getenv("WORKPIECE_PROJECT_API_TOKEN", "").strip()
# Native workload reservation wait (the ApiGuard admission queue in front of it is
# bounded separately by FDM_ADMISSION_TIMEOUT_SECONDS). PROJECT_QUEUE_TIMEOUT_SECONDS
# is the older name of the same value and is still honoured.
QUEUE_TIMEOUT_SECONDS = max(1, int(os.getenv("QUEUE_TIMEOUT_SECONDS", os.getenv("PROJECT_QUEUE_TIMEOUT_SECONDS", "30"))))
PROJECT_QUEUE_TIMEOUT_SECONDS = QUEUE_TIMEOUT_SECONDS
SERVICE_COMMIT_SHA = os.getenv("SOURCE_COMMIT_SHA", "").strip()
PREVIEW_MODES = ("moves", "none")
# Linux native workload containment: one OrcaSlicer process at a time, verified
# PID identities, pidfd signalling, descendant reaping, fail-closed poisoning.
NATIVE = NativeSupervisor()
GUARD: dict[str, ApiGuard] = {}

def _material(label: str, process: str, filament: str) -> dict:
    return {"label": label, "process": PROFILE_ROOT / "process" / f"{process}.json", "filament": PROFILE_ROOT / "filament" / f"{filament}.json"}


# Material key -> profiles. The newer materials share a family's process profile and add their own filament profile;
# profiles/filament-sources.json records each key's catalogue name, OrcaSlicer source files and every changed value.
MATERIALS = {
    "pla": _material("PLA", "pla", "pla"),
    "petg": _material("PETG", "petg", "petg"),
    "pctg": _material("PCTG", "pctg", "pctg"),
    "abs": _material("ABS", "abs", "abs"),
    "tpu": _material("TPU", "tpu", "tpu"),
    "asa": _material("ASA", "abs", "asa"),
    "pc": _material("PC", "abs", "pc"),
    "abs-cf": _material("ABS-CF", "abs", "abs-cf"),
    "asa-cf": _material("ASA-CF", "abs", "asa-cf"),
    "pa-cf": _material("PA-CF", "abs", "pa-cf"),
    "petg-cf": _material("PETG-CF", "petg", "petg-cf"),
    "tpu-58d": _material("TPU 58D", "tpu", "tpu-58d"),
    "tpu-85a": _material("TPU 85A", "tpu", "tpu-85a"),
}
PROFILE_FILES = {"machine": PROFILE_ROOT / "machine.json"}
for material_key, material_profile in MATERIALS.items():
    PROFILE_FILES[f"{material_key}_process"] = material_profile["process"]
    PROFILE_FILES[f"{material_key}_filament"] = material_profile["filament"]

# Disabled Ender 3: these are the loose vendor JSON files OrcaSlicer 2.4.2 shipped
# under resources/profiles. OrcaSlicer 2.5.0 and 2.5.1 ship vendor presets only as binary
# <Vendor>.opc caches, so these paths do not exist in the pinned image,
# ender_generic_profiles_ready() reports false and the printer cannot be enabled
# until the owner commits a calibrated Ender 3 profile set (printers.json note).
ENDER_GENERIC_ROOT = ORCA_RESOURCE_ROOT / "Creality"
ENDER_GENERIC_MACHINE = ENDER_GENERIC_ROOT / "machine" / "Creality Ender-3 0.4 nozzle.json"
ENDER_GENERIC_PROCESS = ENDER_GENERIC_ROOT / "process" / "0.20mm Standard @Creality Ender3 0.4.json"
ENDER_GENERIC_FILAMENTS = {
    "pla": ENDER_GENERIC_ROOT / "filament" / "Creality Generic PLA.json",
    "petg": ENDER_GENERIC_ROOT / "filament" / "Creality Generic PETG.json",
    "abs": ENDER_GENERIC_ROOT / "filament" / "Creality Generic ABS.json",
    "tpu": ENDER_GENERIC_ROOT / "filament" / "Creality Generic TPU.json",
}
ENDER_GENERIC_FILAMENT_COMMON = ORCA_RESOURCE_ROOT / "Creality" / "filament" / "fdm_filament_common.json"
ENDER_GENERIC_FILAMENT_BASES = {
    "pla": ENDER_GENERIC_ROOT / "filament" / "fdm_filament_pla.json",
    "petg": ENDER_GENERIC_ROOT / "filament" / "fdm_filament_pet.json",
    "abs": ENDER_GENERIC_ROOT / "filament" / "fdm_filament_abs.json",
    "tpu": ENDER_GENERIC_ROOT / "filament" / "fdm_filament_tpu.json",
}
REPOSITORY_PROFILE_ROOT = Path(__file__).resolve().parents[1] / "profiles"


def resolve_printers_file() -> Path:
    configured = os.getenv("PRINTERS_FILE", "").strip()
    if configured:
        return Path(configured)
    deployed = PROFILE_ROOT / "printers.json"
    if deployed.is_file():
        return deployed
    return REPOSITORY_PROFILE_ROOT / "printers.json"


def load_printers(path: Path | None = None) -> PrinterRegistry:
    registry = load_registry(path or resolve_printers_file())
    for printer in registry.printers.values():
        unknown = sorted(set(printer.materials) - set(MATERIALS))
        if unknown:
            raise PrinterConfigError(f"printers.{printer.key}.materials names unknown materials: {', '.join(unknown)}.")
        if printer.profile_source == "orca_bundled_creality_generic":
            unsupported = sorted(set(printer.materials) - set(ENDER_GENERIC_FILAMENTS))
            if unsupported:
                raise PrinterConfigError(f"printers.{printer.key}.materials has no bundled Creality filament for: {', '.join(unsupported)}.")
    return registry


# The configured printer list. The RatRig is enabled; the Ender 3 is present but
# disabled and uncalibrated. load_printers() raises at import time for an enabled
# printer without a calibrated profile, so the service refuses to start rather than
# quote from an unmeasured profile.
PRINTERS = load_printers()
PROJECT_PRINTERS = PRINTERS.legacy_table()

@asynccontextmanager
async def lifespan(_app):
    try:
        yield
    finally:
        await NATIVE.shutdown()


@contextmanager
def native_job(prefix):
    job = Path(tempfile.mkdtemp(prefix=prefix))
    try:
        yield str(job)
    finally:
        # Unverified native containment retains the private output for diagnosis.
        if not NATIVE.poisoned:
            try:
                shutil.rmtree(job)
            except OSError as error:
                NATIVE._poisoned = True
                raise api_error(503, "NATIVE_CLEANUP_FAILED", "Native job cleanup failed.") from error


async def disconnect_guard(request, operation):
    """Run a native operation; if the client disconnects first, contain the worker and stop."""
    async def disconnected():
        while True:
            message = await request.receive()
            if message["type"] == "http.disconnect":
                return
    work = asyncio.create_task(operation)
    watch = asyncio.create_task(disconnected()) if request is not None else None
    try:
        if watch is None:
            return await work
        done, _ = await asyncio.wait((work, watch), return_when=asyncio.FIRST_COMPLETED)
        if watch in done and not work.done():
            work.cancel()
            await asyncio.gather(work, return_exceptions=True)
            if NATIVE.poisoned:
                raise api_error(503, "NATIVE_CONTAINMENT_FAILED", "Native termination could not be confirmed.")
            raise api_error(499, "REQUEST_CANCELLED", "Native request cancelled.")
        return await work
    finally:
        if watch is not None:
            watch.cancel()
        if not work.done():
            work.cancel()
        cleanup = asyncio.gather(work, *([watch] if watch is not None else []), return_exceptions=True)
        while not cleanup.done():
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                continue
        await cleanup


app = FastAPI(
    lifespan=lifespan,
    title="Open Slicer Service",
    version="0.4.0",
    license_info={"name": "GNU AGPL-3.0-or-later", "url": "https://www.gnu.org/licenses/agpl-3.0.html"},
)

origins = [item.strip() for item in os.getenv("ALLOWED_ORIGINS", "http://localhost:3000").split(",") if item.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=False,
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type", "Authorization"],
)

# The single authentication and admission point (see app/api_guard.py). It reads the
# token at request time so a rotated value needs no code change, refuses admission
# while native containment is poisoned, and registers itself for /health.
app.add_middleware(
    ApiGuard,
    token_getter=lambda: WORKPIECE_PROJECT_API_TOKEN,
    limits=GuardLimits.from_environment(MAX_UPLOAD_BYTES),
    unavailable_getter=lambda: NATIVE.poisoned,
    on_create=lambda guard: GUARD.__setitem__("instance", guard),
)


def api_error(status_code: int, code: str, detail: str, *, headers: dict[str, str] | None = None, **extra) -> HTTPException:
    """Every refusal carries a stable machine-readable ``code`` beside its human text."""
    return HTTPException(status_code=status_code, detail={"code": code, "detail": detail, **extra}, headers=headers)


def routing_error(exc: RoutingError) -> HTTPException:
    return api_error(422, exc.code, exc.detail)


def source_url_is_public() -> bool:
    parsed = urlparse(SOURCE_CODE_URL)
    return parsed.scheme == "https" and parsed.netloc != "" and "YOUR-NAME" not in SOURCE_CODE_URL


def profiles_ready() -> bool:
    return all(path.is_file() and path.stat().st_size > 20 for path in PROFILE_FILES.values())


def ender_generic_profiles_ready() -> bool:
    paths = [
        ENDER_GENERIC_MACHINE,
        ENDER_GENERIC_PROCESS,
        ENDER_GENERIC_FILAMENT_COMMON,
        *ENDER_GENERIC_FILAMENT_BASES.values(),
        *ENDER_GENERIC_FILAMENTS.values(),
    ]
    return all(path.is_file() and path.stat().st_size > 20 for path in paths)


def native_error(exc: NativeError) -> HTTPException:
    """Supervisor refusals: a deadline is 504 SLICE_TIMEOUT; everything else is 503 with the native code."""
    if exc.code == "NATIVE_TIMEOUT":
        return api_error(504, "SLICE_TIMEOUT", str(exc), native_code=exc.code)
    return api_error(503, exc.code, str(exc), native_code=exc.code)


def queue_status() -> dict:
    """Admission state for /health: the ApiGuard queue in front, the native slot behind it."""
    guard = GUARD.get("instance")
    return {
        "busy": bool(guard.lock.locked()) if guard else False,
        "waiting": guard.pending if guard else 0,
        "admitted": guard.admitted if guard else 0,
        "max_pending": guard.limits.pending if guard else None,
        "timeout_seconds": guard.limits.queue_seconds if guard else None,
        "concurrency": 1,
        "native_busy": NATIVE._slot.locked(),
        "native_queue_timeout_seconds": QUEUE_TIMEOUT_SECONDS,
    }


async def project_access():
    """The ApiGuard has already authenticated and admitted the request. Hold the native
    reservation across export, inspection and verification."""
    if not ENABLE_EXPERIMENTAL_PROJECT_API:
        raise api_error(404, "PROJECT_DISABLED", "The project builder is not enabled.")
    try:
        async with NATIVE.reservation(QUEUE_TIMEOUT_SECONDS):
            yield
    except NativeError as error:
        raise native_error(error) from error


@app.get("/")
def root() -> dict:
    return {
        "service": "Open Slicer Service",
        "engine": f"OrcaSlicer {ORCA_VERSION}",
        "license": "AGPL-3.0-or-later",
        "source": SOURCE_CODE_URL or None,
        "docs": "/docs",
        "printer": "RatRig V-Core 3 300 / 0.4 mm nozzle",
        "materials": {key: profile["label"] for key, profile in MATERIALS.items()},
    }


@app.get("/healthz")
def healthz() -> dict:
    """Public minimal readiness (no token): the only unauthenticated signal besides / and /source."""
    if NATIVE.poisoned or not WORKPIECE_PROJECT_API_TOKEN or not ORCA_BIN.is_file() or not profiles_ready() or not source_url_is_public():
        raise api_error(503, "SERVICE_NOT_READY", "The slicer service is not ready.")
    return {"ok": True}


@app.get("/health")
def health() -> dict:
    """Detailed health. Requires the service bearer token (enforced by the ApiGuard), which is
    what the Workpiece readiness check sends; it expects `slice_authenticated` here."""
    if NATIVE.poisoned:
        raise api_error(503, "NATIVE_CONTAINMENT_FAILED", "Native containment requires operator reconciliation.")
    engine_ready = ORCA_BIN.is_file()
    profile_state = profiles_ready()
    source_ready = source_url_is_public()
    return {
        "ok": engine_ready and profile_state and source_ready and not NATIVE.poisoned,
        "engine": f"OrcaSlicer {ORCA_VERSION}",
        "engine_ready": engine_ready,
        "profiles_ready": profile_state,
        "source_ready": source_ready,
        "profile_files": {name: path.is_file() for name, path in PROFILE_FILES.items()},
        "service_commit": SERVICE_COMMIT_SHA or None,
        # The website readiness check (server/readiness/manufacturing-services.mjs)
        # requires this exact top-level key.
        "slice_authenticated": bool(WORKPIECE_PROJECT_API_TOKEN),
        "slice_api": {"authenticated": bool(WORKPIECE_PROJECT_API_TOKEN)},
        "queue": queue_status(),
        "print_settings": advertised(),
        "printers": PRINTERS.public()["printers"],
        "routing": PRINTERS.public()["routing"],
        "project_3mf": {
            "experimental": True,
            "enabled": ENABLE_EXPERIMENTAL_PROJECT_API,
            "authenticated": bool(WORKPIECE_PROJECT_API_TOKEN),
            "concurrency": 1,
            "concurrency_scope": "single service process; deploy one replica until a distributed queue exists",
            "queue_timeout_seconds": QUEUE_TIMEOUT_SECONDS,
            "ender_generic_profiles_ready": ender_generic_profiles_ready(),
            "printers": {key: {"label": value["label"], "envelope_mm": value["envelope_mm"], "temporary_generic": value["temporary_generic"], "enabled": value["enabled"], "calibrated": value["calibrated"]} for key, value in PROJECT_PRINTERS.items()},
        },
    }


@app.get("/v1/printers")
def list_printers() -> dict:
    """The configured printer list without file paths. Internal: the website validates
    the ``printer.key`` a slice or project reports against it; customers never see it."""
    return PRINTERS.public()


@app.get("/source", response_class=RedirectResponse)
def source() -> RedirectResponse:
    if not source_url_is_public():
        raise HTTPException(status_code=503, detail="SOURCE_CODE_URL is not configured to the public corresponding source.")
    return RedirectResponse(SOURCE_CODE_URL, status_code=307)


def machine_nozzle_diameter_mm(machine_path: Path) -> float:
    """The first nozzle diameter of a machine profile (OrcaSlicer stores it as a list of strings)."""
    try:
        machine = json.loads(machine_path.read_text(encoding="utf-8"))
        values = machine.get("nozzle_diameter")
        if isinstance(values, str):
            values = [values]
        nozzle = float(values[0])
    except (OSError, json.JSONDecodeError, TypeError, IndexError, ValueError) as exc:
        raise RuntimeError(f"{machine_path} has no usable nozzle_diameter") from exc
    if not math.isfinite(nozzle) or nozzle <= 0:
        raise RuntimeError(f"{machine_path} has an invalid nozzle_diameter")
    return nozzle


def absolute_first_layer_line_width(profile: dict, nozzle_diameter_mm: float) -> str | None:
    """OrcaSlicer's CLI arranger (get_real_skirt_dist, 2.4.2 and 2.5.0) reads
    ``initial_layer_line_width`` with opt_float, which returns the bare number of a
    percentage value: the RatRig profiles' ``110%`` becomes 110 mm per skirt loop, the
    arrange bed shrinks by skirt_distance + loops * 110 = 222 mm per side, and any part
    longer than about 144 mm is "not fully inside the print volume" (exit -50) even
    though it fits the 300 mm bed. The same physical width written in millimetres
    (110% of a 0.4 mm nozzle is 0.44 mm) makes the arranger measure the real skirt
    clearance. Returns None when the profile already states an absolute width."""
    raw = str(profile.get("initial_layer_line_width") or "").strip()
    if not raw or raw in {"0", "0%"}:
        raw = str(profile.get("line_width") or "").strip()
    if not raw.endswith("%"):
        return None
    try:
        percent = float(raw[:-1])
    except ValueError as exc:
        raise RuntimeError(f"Invalid initial_layer_line_width percentage: {raw!r}") from exc
    if not math.isfinite(percent) or percent <= 0:
        raise RuntimeError(f"Invalid initial_layer_line_width percentage: {raw!r}")
    return f"{percent / 100.0 * nozzle_diameter_mm:.4g}"


def build_process_profile(
    base_path: Path,
    quality: str,
    strength: str,
    destination: Path,
    material_label: str = "",
    automatic_supports: bool = False,
    project_reopen_safe: bool = False,
    single_colour_project: bool = False,
    nozzle_diameter_mm: float | None = None,
    settings: dict | None = None,
) -> dict:
    try:
        profile = json.loads(base_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Invalid process profile: {exc}") from exc
    if profile.get("type") != "process":
        raise RuntimeError(f"{base_path} must have type=process")
    material_prefix = f"{material_label} / " if material_label else ""
    profile.update(
        {
            "name": f"Open Slicer {material_prefix}{QUALITY[quality]['label']} / {STRENGTH[strength]['label']}",
            "from": "user",
            "instantiation": "true",
            "layer_height": QUALITY[quality]["layer_height"],
            "wall_loops": STRENGTH[strength]["wall_loops"],
            "sparse_infill_density": "20%",
        }
    )
    apply_settings(profile, settings or {})
    if nozzle_diameter_mm is not None:
        absolute = absolute_first_layer_line_width(profile, nozzle_diameter_mm)
        if absolute is not None:
            profile["initial_layer_line_width"] = absolute
    if automatic_supports:
        support_type = str(profile.get("support_type") or "tree(auto)").replace("(manual)", "(auto)")
        if "(auto)" not in support_type:
            support_type = "tree(auto)"
        profile.update(
            {
                "enable_support": "1",
                "support_type": support_type,
                "support_on_build_plate_only": "0",
            }
        )
    if single_colour_project:
        # Workpiece CP2b currently accepts a single-colour STL/material job.
        # A prime/wipe tower has no purpose here and can push generated G-code
        # outside the printable area on a 300 mm RatRig bed.
        profile["enable_prime_tower"] = "0"
    if project_reopen_safe:
        # OrcaSlicer (seen with 2.4.2, kept for 2.5.0) validates reopened project
        # 3MFs more strictly than the initial export. With relative extrusion on
        # Marlin it requires an exact uppercase G92 E0 in before_layer_change_gcode
        # or layer_change_gcode. Use the latter and preserve any existing script.
        layer_change_gcode = str(profile.get("layer_change_gcode") or "")
        if "G92 E0" not in layer_change_gcode:
            profile["layer_change_gcode"] = (layer_change_gcode.rstrip() + "\nG92 E0").lstrip()
    destination.write_text(json.dumps(profile, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return profile


async def save_upload(upload: UploadFile, destination: Path) -> int:
    size = 0
    with destination.open("wb") as output:
        while chunk := await upload.read(1024 * 1024):
            size += len(chunk)
            if size > MAX_UPLOAD_BYTES:
                raise api_error(413, "UPLOAD_TOO_LARGE", f"STL exceeds the {MAX_UPLOAD_BYTES} byte upload limit.")
            output.write(chunk)
    if size < 84:
        raise api_error(400, "UPLOAD_EMPTY", "The uploaded STL is empty or incomplete.")
    return size


def build_ender_generic_machine(destination: Path) -> dict:
    try:
        profile = json.loads(ENDER_GENERIC_MACHINE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Invalid bundled Ender 3 machine profile: {exc}") from exc
    if profile.get("type") != "machine":
        raise RuntimeError("The bundled Ender 3 profile must have type=machine")
    # Temporary Workpiece envelope requested for the two Ender 3-class machines.
    # Replace this override with the real printer profiles before production authority.
    # Make this a real user preset that inherits the official Orca Ender-3
    # system preset. Orca's CLI compares a user machine's inherits value to the
    # process compatible_printers list; inheriting fdm_creality_common directly
    # incorrectly makes the stock Ender process look incompatible.
    profile.update(
        {
            "name": "Workpiece Ender 3 235 temporary",
            "from": "user",
            "inherits": "Creality Ender-3 0.4 nozzle",
            "instantiation": "true",
            "printer_settings_id": "Workpiece Ender 3 235 temporary",
            "printable_area": ["0x0", "235x0", "235x235", "0x235"],
            "printable_height": "235",
            "printer_notes": "Workpiece temporary generic Ender 3 profile; replace with measured production profile.",
        }
    )
    destination.write_text(json.dumps(profile, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return profile


def build_ender_generic_filament(material: str, destination: Path) -> dict:
    if material not in ENDER_GENERIC_FILAMENTS:
        raise api_error(422, "MATERIAL_UNSUPPORTED", f"The temporary Ender 3 profile does not support {material.upper()}.")
    paths = [
        ENDER_GENERIC_FILAMENT_COMMON,
        ENDER_GENERIC_FILAMENT_BASES[material],
        ENDER_GENERIC_FILAMENTS[material],
    ]
    merged: dict = {}
    try:
        for source in paths:
            merged.update(json.loads(source.read_text(encoding="utf-8")))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Invalid bundled Ender 3 filament profile chain: {exc}") from exc
    if merged.get("type") != "filament":
        raise RuntimeError("The resolved Ender 3 filament profile must have type=filament")
    merged.pop("inherits", None)
    merged["from"] = "user"
    merged["instantiation"] = "true"
    merged["filament_settings_id"] = [str(merged.get("name") or f"Workpiece {material.upper()}")]
    destination.write_text(json.dumps(merged, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return merged


def printer_profile_sources(printer: str, material: str, job: Path) -> tuple[Path, Path, Path]:
    """Machine profile path, process base profile path and filament profile path for one printer."""
    record = PROJECT_PRINTERS.get(printer)
    if record is None:
        raise api_error(422, "PRINTER_UNKNOWN", f"Unknown printer: {printer}")
    if record["profile_source"] == "workpiece_profiles":
        if not profiles_ready():
            missing = [name for name, path in PROFILE_FILES.items() if not path.is_file()]
            raise api_error(503, "PROFILES_MISSING", f"Validated RatRig profiles are not installed: {', '.join(missing)}")
        material_profile = MATERIALS[material]
        return PROFILE_FILES["machine"], material_profile["process"], material_profile["filament"]
    if material not in ENDER_GENERIC_FILAMENTS:
        raise api_error(422, "MATERIAL_UNSUPPORTED", f"The temporary Ender 3 profile does not yet support {material.upper()}.")
    required = (
        ENDER_GENERIC_MACHINE,
        ENDER_GENERIC_PROCESS,
        ENDER_GENERIC_FILAMENT_COMMON,
        ENDER_GENERIC_FILAMENT_BASES[material],
        ENDER_GENERIC_FILAMENTS[material],
    )
    if any(not path.is_file() or path.stat().st_size <= 20 for path in required):
        raise api_error(503, "PROFILES_MISSING", "The pinned OrcaSlicer Ender 3 generic profiles are not available.")
    machine_path = job / "ender3-machine.json"
    build_ender_generic_machine(machine_path)
    filament_path = job / "ender3-filament.json"
    build_ender_generic_filament(material, filament_path)
    return machine_path, ENDER_GENERIC_PROCESS, filament_path


def checked_settings(material: str, **values) -> dict:
    try:
        return requested_settings(material, **values)
    except PrintSettingError as exc:
        raise api_error(422, "INVALID_PARAMETER", str(exc)) from exc


def project_profile_paths(printer: str, material: str, job: Path, quality: str, strength: str, settings: dict | None = None) -> tuple[Path, Path, Path]:
    machine_path, process_base, filament_path = printer_profile_sources(printer, material, job)

    process_path = job / "project-process.json"
    material_label = MATERIALS[material]["label"] if material in MATERIALS else material.upper()
    build_process_profile(
        process_base,
        quality,
        strength,
        process_path,
        str(material_label),
        automatic_supports=True,
        project_reopen_safe=True,
        single_colour_project=True,
        nozzle_diameter_mm=machine_nozzle_diameter_mm(machine_path),
        settings=settings,
    )
    return machine_path, process_path, filament_path


def route(requested: str, material: str, dimensions_mm: list[float]) -> RoutingDecision:
    """The one routing rule for quotes and projects; refusals carry a code."""
    try:
        return route_printer(PRINTERS, requested, material, dimensions_mm)
    except RoutingError as exc:
        raise routing_error(exc) from exc


def choose_project_printer(requested: str, material: str, dimensions_mm: list[float]) -> str:
    """Compatibility wrapper returning only the selected printer key."""
    return route(requested, material, dimensions_mm).printer.key


def printer_payload(decision: RoutingDecision) -> dict:
    printer = decision.printer
    return {
        "key": printer.key,
        "label": printer.label,
        "envelope_mm": list(printer.envelope_mm),
        "temporary_generic": printer.temporary_generic,
        "enabled": printer.enabled,
        "calibrated": printer.calibrated,
        "selection": decision.selection,
        "candidates": list(decision.candidates),
    }


def isolated_orca_env(job: Path) -> dict[str, str]:
    xdg_root = job / "xdg"
    xdg_config, xdg_cache, xdg_data = xdg_root / "config", xdg_root / "cache", xdg_root / "data"
    for directory in (xdg_config, xdg_cache, xdg_data):
        directory.mkdir(parents=True, exist_ok=True)
    return {
        **os.environ,
        "XDG_CONFIG_HOME": str(xdg_config),
        "XDG_CACHE_HOME": str(xdg_cache),
        "XDG_DATA_HOME": str(xdg_data),
    }


def run_orca(command: list[str], *, cwd: Path, timeout: int, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    try:
        completed = subprocess.run(
            command,
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            env=env,
        )
    except subprocess.TimeoutExpired as exc:
        raise api_error(504, "SLICE_TIMEOUT", f"OrcaSlicer exceeded {timeout} seconds.") from exc
    if completed.returncode != 0:
        if env.get("ORCA_DEBUG_LOGS") == "1":
            print("ORCA DEBUG command:", " ".join(command), flush=True)
            print("ORCA DEBUG stdout:", (completed.stdout or "")[-10000:], flush=True)
            print("ORCA DEBUG stderr:", (completed.stderr or "")[-10000:], flush=True)
            if "--outputdir" in command:
                try:
                    output_dir = Path(command[command.index("--outputdir") + 1])
                    result_file = output_dir / "result.json"
                    if result_file.is_file():
                        print("ORCA DEBUG result.json:", result_file.read_text(encoding="utf-8", errors="ignore")[-8000:], flush=True)
                except Exception as debug_exc:
                    print("ORCA DEBUG output inspection failed:", repr(debug_exc), flush=True)
        raise api_error(422, "SLICE_FAILED", "OrcaSlicer could not build or verify the requested project.")
    return completed


# OrcaSlicer CLI_NO_SUITABLE_OBJECTS: the plate is empty or no object is fully inside
# the print volume (result.json return_code -50; the process exit status is -50 & 0xFF).
ORCA_NO_SUITABLE_OBJECTS = -50


def orca_found_no_suitable_objects(completed: subprocess.CompletedProcess[str], engine_result: dict | None) -> bool:
    """True when OrcaSlicer's only complaint is that its arranger left nothing on the plate."""
    if completed.returncode == 0:
        return False
    if isinstance(engine_result, dict) and "return_code" in engine_result:
        return engine_result.get("return_code") == ORCA_NO_SUITABLE_OBJECTS
    return completed.returncode == (ORCA_NO_SUITABLE_OBJECTS & 0xFF)


def _orca_failed(command: list[str], completed: subprocess.CompletedProcess[str], env: dict[str, str]) -> HTTPException:
    if env.get("ORCA_DEBUG_LOGS") == "1":
        print("ORCA DEBUG command:", " ".join(command), flush=True)
        print("ORCA DEBUG stdout:", (completed.stdout or "")[-10000:], flush=True)
        print("ORCA DEBUG stderr:", (completed.stderr or "")[-10000:], flush=True)
    return api_error(422, "SLICE_FAILED", "OrcaSlicer could not build or verify the requested project.")


async def run_native(command: list[str], *, cwd: Path, timeout: int, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    """Run OrcaSlicer under the native supervisor (the live /v1/slice and /v1/project path)."""
    try:
        completed = await NATIVE.run(command, cwd=cwd, timeout=timeout, env=env)
    except NativeError as exc:
        raise native_error(exc) from exc
    if completed.returncode != 0:
        raise _orca_failed(command, completed, env)
    return completed


def find_outputs(directory: Path) -> list[Path]:
    return sorted(directory.rglob("*.gcode"), key=lambda item: item.name)


def parse_duration_seconds(value: str) -> int | None:
    match = re.search(r"(?:(\d+)d\s*)?(?:(\d+)h\s*)?(?:(\d+)m\s*)?(?:(\d+)s)?", value.strip(), re.I)
    if not match or not any(match.groups()):
        return None
    days, hours, minutes, seconds = (int(item or 0) for item in match.groups())
    return days * 86400 + hours * 3600 + minutes * 60 + seconds


def parse_gcode_summary(path: Path) -> dict:
    summary = {"print_time_seconds": None, "filament_grams": None, "layer_count": None}
    time_patterns = (
        re.compile(r"estimated printing time.*?=\s*(.+)$", re.I),
        re.compile(r"(?:model|total) printing time\s*:?\s*(.+)$", re.I),
    )
    filament_pattern = re.compile(r"(?:total )?filament used \[g\]\s*=\s*([\d.]+)", re.I)
    layer_pattern = re.compile(r"(?:total layer number|total_layer_count)\s*[:=]\s*(\d+)", re.I)
    with path.open("r", encoding="utf-8", errors="ignore") as handle:
        for line in handle:
            for pattern in time_patterns:
                if match := pattern.search(line):
                    parsed = parse_duration_seconds(match.group(1))
                    if parsed is not None:
                        summary["print_time_seconds"] = parsed
            if match := filament_pattern.search(line):
                summary["filament_grams"] = float(match.group(1))
            if match := layer_pattern.search(line):
                summary["layer_count"] = int(match.group(1))
    return summary


def _iter_extrusion_segments(path: Path):
    """Yield (x, y, nx, ny, nz, feature, extruded_mm) for every extruding XY move."""
    x = y = z = e = 0.0
    xyz_absolute = True
    e_absolute = True
    feature = "Unclassified"
    feature_re = re.compile(r";\s*(?:FEATURE|TYPE)\s*:\s*(.+)", re.I)
    axis_re = re.compile(r"([XYZE])([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)")
    with path.open("r", encoding="utf-8", errors="ignore") as handle:
        for line in handle:
            if match := feature_re.search(line):
                feature = match.group(1).strip()
            code = line.split(";", 1)[0].strip()
            if code == "G90":
                xyz_absolute = True
                continue
            if code == "G91":
                xyz_absolute = False
                continue
            if code == "M82":
                e_absolute = True
                continue
            if code == "M83":
                e_absolute = False
                continue
            if code.startswith("G92"):
                values = {axis: float(value) for axis, value in axis_re.findall(code)}
                x, y, z, e = values.get("X", x), values.get("Y", y), values.get("Z", z), values.get("E", e)
                continue
            if not (code.startswith("G0 ") or code.startswith("G1 ")):
                continue
            values = {axis: float(value) for axis, value in axis_re.findall(code)}
            nx = values.get("X", x) if xyz_absolute else x + values.get("X", 0.0)
            ny = values.get("Y", y) if xyz_absolute else y + values.get("Y", 0.0)
            nz = values.get("Z", z) if xyz_absolute else z + values.get("Z", 0.0)
            ne = values.get("E", e) if e_absolute else e + values.get("E", 0.0)
            if ne > e + 1e-7 and (nx != x or ny != y):
                yield (x, y, nx, ny, nz, feature, ne - e)
            x, y, z, e = nx, ny, nz, ne


def _iter_extrusions(path: Path):
    for x, y, nx, ny, nz, feature, _extruded in _iter_extrusion_segments(path):
        yield (x, y, nx, ny, nz, feature)


SUPPORT_FEATURE_RE = re.compile(r"support", re.IGNORECASE)


def analyse_extrusions(path: Path) -> dict:
    """One pass over the G-code: move count and extruded filament length per Orca feature role."""
    count = 0
    by_feature: dict[str, float] = {}
    for _x, _y, _nx, _ny, _nz, feature, extruded in _iter_extrusion_segments(path):
        count += 1
        by_feature[feature] = by_feature.get(feature, 0.0) + extruded
    total = sum(by_feature.values())
    support = sum(value for feature, value in by_feature.items() if SUPPORT_FEATURE_RE.search(feature))
    return {
        "total_extrusion_moves": count,
        "extruded_mm_by_feature": {feature: round(value, 3) for feature, value in sorted(by_feature.items())},
        "total_extruded_mm": round(total, 3),
        "support_extruded_mm": round(support, 3),
        "support_fraction": (support / total) if total > 0 else 0.0,
    }


def support_summary(analysis: dict, filament_grams: float | None) -> dict:
    """Support material from exact extrusion roles, not from whether supports were enabled."""
    fraction = float(analysis["support_fraction"])
    used = analysis["support_extruded_mm"] > 0
    grams = round(float(filament_grams) * fraction, 3) if filament_grams is not None else None
    return {"supports_used": used, "support_grams": grams, "support_fraction": round(fraction, 6)}


def empty_toolpath(total_extrusion_moves: int) -> dict:
    return {"features": [], "moves": [], "bounds": None, "total_extrusion_moves": total_extrusion_moves, "sample_stride": 0}


def sample_toolpath(path: Path, limit: int) -> dict:
    count = sum(1 for _ in _iter_extrusions(path))
    stride = max(1, math.ceil(count / max(1, limit)))
    features: list[str] = []
    feature_ids: dict[str, int] = {}
    moves: list[list[float | int]] = []
    min_x = min_y = min_z = math.inf
    max_x = max_y = max_z = -math.inf
    for index, (x1, y1, x2, y2, z, feature) in enumerate(_iter_extrusions(path)):
        min_x, min_y, min_z = min(min_x, x1, x2), min(min_y, y1, y2), min(min_z, z)
        max_x, max_y, max_z = max(max_x, x1, x2), max(max_y, y1, y2), max(max_z, z)
        if index % stride:
            continue
        feature_id = feature_ids.get(feature)
        if feature_id is None:
            feature_id = len(features)
            feature_ids[feature] = feature_id
            features.append(feature)
        moves.append([round(x1, 3), round(y1, 3), round(x2, 3), round(y2, 3), round(z, 3), feature_id])
    bounds = None if count == 0 else {"min": [min_x, min_y, min_z], "max": [max_x, max_y, max_z]}
    return {"features": features, "moves": moves, "bounds": bounds, "total_extrusion_moves": count, "sample_stride": stride}


def find_output(directory: Path) -> Path:
    candidates = sorted(directory.rglob("*.gcode"), key=lambda item: item.stat().st_size, reverse=True)
    if not candidates:
        raise RuntimeError("OrcaSlicer completed without producing a .gcode file.")
    return candidates[0]


@app.post("/v1/project", response_model=None)
async def build_project(
    _project_access: Annotated[None, Depends(project_access)],
    request: Request,
    file: Annotated[UploadFile, File(description="Single-colour STL")],
    material: Annotated[str, Form()] = "pla",
    quality: Annotated[str, Form()] = "balanced",
    strength: Annotated[str, Form()] = "functional",
    quantity: Annotated[int, Form()] = 1,
    printer: Annotated[str, Form()] = "auto",
    verify: Annotated[bool, Form()] = True,
    response_mode: Annotated[str, Form()] = "json",
    wall_loops: Annotated[int | None, Form()] = None,
    sparse_infill_density: Annotated[int | None, Form()] = None,
    sparse_infill_pattern: Annotated[str | None, Form()] = None,
    top_shell_layers: Annotated[int | None, Form()] = None,
    bottom_shell_layers: Annotated[int | None, Form()] = None,
) -> dict | Response:
    if material not in MATERIALS:
        raise api_error(422, "INVALID_PARAMETER", f"material must be one of: {', '.join(MATERIALS)}")
    if quality not in QUALITY:
        raise api_error(422, "INVALID_PARAMETER", f"quality must be one of: {', '.join(QUALITY)}")
    if strength not in STRENGTH:
        raise api_error(422, "INVALID_PARAMETER", f"strength must be one of: {', '.join(STRENGTH)}")
    settings = checked_settings(material, wall_loops=wall_loops, sparse_infill_density=sparse_infill_density, sparse_infill_pattern=sparse_infill_pattern, top_shell_layers=top_shell_layers, bottom_shell_layers=bottom_shell_layers)
    if quantity < 1 or quantity > MAX_PROJECT_QUANTITY:
        raise api_error(422, "INVALID_PARAMETER", f"quantity must be between 1 and {MAX_PROJECT_QUANTITY}")
    if response_mode not in {"json", "binary"}:
        raise api_error(422, "INVALID_PARAMETER", "response_mode must be json or binary")
    filename = file.filename or "upload.stl"
    if Path(filename).suffix.lower() != ".stl":
        raise api_error(415, "UNSUPPORTED_MEDIA", "The experimental project builder accepts STL files only.")
    if not ORCA_BIN.is_file():
        raise api_error(503, "ENGINE_MISSING", "The pinned OrcaSlicer binary is not available.")

    with native_job(prefix="open-project-") as temporary:
        job = Path(temporary)
        input_path = job / "source-original.stl"
        upload_size = await save_upload(file, input_path)
        try:
            inspection = inspect_stl(input_path, max_triangles=MAX_STL_TRIANGLES, max_line_bytes=MAX_STL_LINE_BYTES)
        except ValueError as exc:
            raise api_error(400, "SOURCE_INVALID", str(exc)) from exc

        decision = route(printer, material, inspection["dimensions_mm"])
        selected_printer = decision.printer.key
        printer_record = PROJECT_PRINTERS[selected_printer]
        machine_path, process_path, filament_path = project_profile_paths(selected_printer, material, job, quality, strength, settings)
        project_path = job / "workpiece-production.3mf"
        env = isolated_orca_env(job)

        instance_paths = [input_path]
        for index in range(2, quantity + 1):
            instance_path = job / f"source-instance-{index:03d}.stl"
            try:
                os.link(input_path, instance_path)
            except OSError:
                # Hardlinks are normally available in the job temp directory.
                # Fall back to the same immutable path rather than copying a
                # potentially large STL N times.
                instance_path = input_path
            instance_paths.append(instance_path)
        export_command = build_project_command(
            orca_bin=ORCA_BIN,
            machine_profile=machine_path,
            process_profile=process_path,
            filament_profile=filament_path,
            sources=instance_paths,
            project_path=project_path,
            # Keep Orca's 3D auto-orientation. For RatRig, deterministic
            # post-export layout repair fixes the CLI placement defect seen with
            # 2.4.2 while preserving Orca's selected orientation matrix.
            auto_orient=True,
            # Do not let the RatRig arranger add arbitrary Z rotations. The
            # 2.4.2 CLI produced wasteful 45-degree placement for long
            # rectangular parts here. Controlled +/-45-degree rescue now
            # happens after export only when geometry/bed fit requires it.
            # The flag is always explicit because 2.5.0 flipped its default.
            allow_arrange_rotations=bool(printer_record["arrange_rotations"]),
        )
        await disconnect_guard(request, run_native(export_command, cwd=job, timeout=SLICE_TIMEOUT_SECONDS, env=env))
        if not project_path.is_file():
            candidates = sorted(job.rglob("*.3mf"), key=lambda item: item.stat().st_size, reverse=True)
            if not candidates:
                raise api_error(422, "SLICE_FAILED", "OrcaSlicer completed without exporting an editable project 3MF.")
            project_path = candidates[0]

        layout_repair = None
        if printer_record["layout_repair"]:
            try:
                layout_repair = repair_project_plate_layout(
                    project_path,
                    envelope_mm=printer_record["envelope_mm"],
                )
            except ValueError as exc:
                raise api_error(422, "SLICE_FAILED", str(exc)) from exc

        project_bytes = project_path.stat().st_size
        if project_bytes <= 0 or project_bytes > MAX_PROJECT_BYTES:
            raise api_error(422, "PROJECT_TOO_LARGE", "The generated project 3MF is outside the supported size limit.")
        try:
            project_inspection = inspect_project_3mf(project_path)
        except ValueError as exc:
            raise api_error(422, "PROJECT_INVALID", str(exc)) from exc
        if project_inspection["instance_count"] != quantity:
            raise api_error(
                422,
                "PROJECT_INVALID",
                f"Orca project quantity verification failed: expected {quantity}, found {project_inspection['instance_count']}.",
            )
        if not project_inspection["embedded"]["project_settings"]:
            raise api_error(422, "PROJECT_INVALID", "The exported 3MF did not embed project settings.")

        if os.getenv("ORCA_DEBUG_LOGS") == "1":
            print("ORCA DEBUG project inspection:", json.dumps(project_inspection, separators=(",", ":")), flush=True)

        verification = {
            "performed": False,
            "reopened_in_fresh_orca_process": False,
            "plate_count": None,
            "plates": [],
            "total_print_time_seconds": None,
            "total_filament_grams": None,
        }
        if verify:
            verification_dir = job / "verify"
            verification_dir.mkdir()
            verify_command = verify_project_command(orca_bin=ORCA_BIN, project_path=project_path, output_dir=verification_dir)
            await disconnect_guard(request, run_native(verify_command, cwd=job, timeout=SLICE_TIMEOUT_SECONDS, env=env))
            gcode_files = find_outputs(verification_dir)
            if not gcode_files:
                raise api_error(422, "SLICE_FAILED", "The exported project could not be reopened and sliced by a fresh Orca process.")

            plates = []
            total_time = 0
            total_filament = 0.0
            for index, gcode in enumerate(gcode_files, start=1):
                summary = parse_gcode_summary(gcode)
                if not summary["print_time_seconds"] or not summary["filament_grams"] or not summary["layer_count"]:
                    if os.getenv("ORCA_DEBUG_LOGS") == "1":
                        interesting = []
                        with gcode.open("r", encoding="utf-8", errors="ignore") as handle:
                            for line in handle:
                                lower = line.lower()
                                if any(token in lower for token in ("filament", "printing time", "estimated time", "layer")):
                                    interesting.append(line.rstrip())
                                    if len(interesting) >= 80:
                                        break
                        print("ORCA DEBUG incomplete summary:", summary, flush=True)
                        print("ORCA DEBUG summary lines:\n" + "\n".join(interesting), flush=True)
                    raise api_error(422, "SLICE_FAILED", "Fresh-project verification produced incomplete slice statistics.")
                total_time += int(summary["print_time_seconds"])
                total_filament += float(summary["filament_grams"])
                plates.append(
                    {
                        "index": index,
                        "filename": gcode.name,
                        "summary": summary,
                        "gcode_sha256": sha256_file(gcode),
                    }
                )
            verification = {
                "performed": True,
                "reopened_in_fresh_orca_process": True,
                "plate_count": len(plates),
                "plates": plates,
                "total_print_time_seconds": total_time,
                "total_filament_grams": round(total_filament, 3),
            }

        # Read after the layout repair, so it is the orientation actually in the exported file.
        rotations = printed_rotations(project_path, input_path)

        geometry_messages = []
        if layout_repair:
            geometry_messages.extend(layout_repair.get("warnings") or [])
            geometry_messages.extend(layout_repair.get("notices") or [])
        project_warnings = [
            *geometry_messages,
            "Experimental CP2b: the editable project 3MF must be manually opened in OrcaSlicer desktop before production use.",
        ]
        if printer_record["temporary_generic"]:
            project_warnings.append(
                "The Ender 3 profile is a temporary Orca-derived generic profile with a Workpiece 235 x 235 x 235 mm envelope override; replace it with measured machine profiles."
            )
        project_warnings.append(
            "Automatic orientation, arrangement and supports require acceptance testing with representative Workpiece models before manufacturing authority."
        )
        payload = {
            "experimental": True,
            "engine": {
                "name": "OrcaSlicer",
                "version": ORCA_VERSION,
                "source": SOURCE_CODE_URL or None,
                "service_commit": SERVICE_COMMIT_SHA or None,
            },
            "source": {
                "filename": Path(filename).name,
                "upload_bytes": upload_size,
                "sha256": sha256_file(input_path),
                "inspection": inspection,
            },
            "printer": printer_payload(decision),
            "request": {
                "material": material,
                "quality": quality,
                "strength": strength,
                "quantity": quantity,
                "supports": "automatic",
                "orientation": "orca_auto_plus_controlled_stability_rescue" if printer_record["layout_repair"] else "orca_auto",
                "arrangement": "orca_auto",
                "verification_requested": verify,
                "response_mode": response_mode,
                **settings,
            },
            "profiles": {
                "machine": {
                    "identity": f"{selected_printer}:machine",
                    "sha256": sha256_file(machine_path),
                },
                "process": {
                    "identity": f"{selected_printer}:{material}:{quality}:{strength}:process",
                    "sha256": sha256_file(process_path),
                },
                "filament": {
                    "identity": f"{selected_printer}:{material}:filament",
                    "sha256": sha256_file(filament_path),
                },
            },
            "project": {
                "filename": "workpiece-production.3mf",
                "media_type": "model/3mf",
                "bytes": project_bytes,
                "sha256": sha256_file(project_path),
                "inspection": project_inspection,
                "layout_repair": layout_repair,
                "printed_rotations": rotations,
            },
            "verification": verification,
            "warnings": project_warnings,
        }
        if settings:
            # Only for a caller that chose settings: the reply to the others keeps its shape.
            payload["effective_process"] = effective_settings(json.loads(process_path.read_text(encoding="utf-8")))
        if response_mode == "binary":
            compact_inspection = {
                "instance_count": project_inspection["instance_count"],
                "plate_count": len(project_inspection.get("plates") or []),
                "embedded": project_inspection["embedded"],
            }
            compact_metadata = {
                "schema_version": 1,
                "engine": payload["engine"],
                "source": {
                    "filename": payload["source"]["filename"],
                    "sha256": payload["source"]["sha256"],
                    "inspection": payload["source"]["inspection"],
                },
                "printer": payload["printer"],
                "request": payload["request"],
                **({"effective_process": payload["effective_process"]} if settings else {}),
                "profiles": payload["profiles"],
                "project": {
                    "filename": payload["project"]["filename"],
                    "media_type": payload["project"]["media_type"],
                    "bytes": payload["project"]["bytes"],
                    "sha256": payload["project"]["sha256"],
                    "inspection": compact_inspection,
                    "printed_rotations": rotations,
                    "layout_repair": {
                        "applied": layout_repair is not None,
                        "plate_count": layout_repair.get("plate_count") if layout_repair else None,
                        "stability": layout_repair.get("stability") if layout_repair else None,
                    },
                },
                "verification": payload["verification"],
                "warnings": payload["warnings"],
            }
            encoded_metadata = base64.urlsafe_b64encode(
                json.dumps(compact_metadata, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
            ).decode("ascii")
            return Response(
                content=project_path.read_bytes(),
                media_type="model/3mf",
                headers={
                    "Content-Disposition": 'attachment; filename="workpiece-production.3mf"',
                    "X-Workpiece-Project-SHA256": payload["project"]["sha256"],
                    "X-Workpiece-Project-Metadata": encoded_metadata,
                },
            )
        payload["project"]["base64"] = base64.b64encode(project_path.read_bytes()).decode("ascii")
        return payload


def slice_warnings(inspection: dict, decision: RoutingDecision, summary: dict, support: dict, stderr: str, arranged_with_rotation: bool = False) -> list[dict]:
    """Cheap, factual notes for the quote reader. Each names something a human should look at."""
    warnings: list[dict] = []
    if support["supports_used"]:
        warnings.append({"code": "supports_used", "detail": f"Automatic supports add about {support['support_grams']} g of filament."})
    if arranged_with_rotation:
        warnings.append({"code": "arranged_with_rotation", "detail": "The part only fits the bed rotated; OrcaSlicer's arranger turned it for this quote and the delivered project applies a controlled 45-degree orientation."})
    dims = sorted(float(value) for value in inspection["dimensions_mm"])
    envelope = sorted(decision.printer.envelope_mm)
    if any(value > 0.9 * limit for value, limit in zip(dims, envelope, strict=True)):
        warnings.append({"code": "near_envelope_limit", "detail": f"The part uses more than 90% of the {decision.printer.key} build volume in at least one axis; placement margin is small."})
    if int(inspection.get("triangle_count") or 0) > 500_000:
        warnings.append({"code": "high_triangle_count", "detail": f"{inspection['triangle_count']} triangles; slicing is slow and the preview is heavily sampled."})
    if summary["print_time_seconds"] is None or summary["filament_grams"] is None or summary["layer_count"] is None:
        warnings.append({"code": "incomplete_summary", "detail": "OrcaSlicer did not report one of print time, filament mass or layer count."})
    notes = [line.strip() for line in (stderr or "").splitlines() if re.search(r"warn", line, re.I)]
    for note in notes[:5]:
        warnings.append({"code": "orca_notice", "detail": note[:200]})
    return warnings


@app.post("/v1/slice")
async def slice_model(
    request: Request,
    file: Annotated[UploadFile, File(description="Single-colour STL")],
    material: Annotated[str, Form()] = "pla",
    quality: Annotated[str, Form()] = "balanced",
    strength: Annotated[str, Form()] = "functional",
    preoriented: Annotated[bool, Form()] = False,
    printer: Annotated[str, Form()] = AUTO,
    preview: Annotated[str, Form()] = "moves",
    wall_loops: Annotated[int | None, Form()] = None,
    sparse_infill_density: Annotated[int | None, Form()] = None,
    sparse_infill_pattern: Annotated[str | None, Form()] = None,
    top_shell_layers: Annotated[int | None, Form()] = None,
    bottom_shell_layers: Annotated[int | None, Form()] = None,
) -> dict:
    """Per-part quote slice. Routes through the same printer rule as /v1/project.
    Authentication and admission happened in the ApiGuard before the body was read."""
    if material not in MATERIALS:
        raise api_error(422, "INVALID_PARAMETER", f"material must be one of: {', '.join(MATERIALS)}")
    if quality not in QUALITY:
        raise api_error(422, "INVALID_PARAMETER", f"quality must be one of: {', '.join(QUALITY)}")
    if strength not in STRENGTH:
        raise api_error(422, "INVALID_PARAMETER", f"strength must be one of: {', '.join(STRENGTH)}")
    settings = checked_settings(material, wall_loops=wall_loops, sparse_infill_density=sparse_infill_density, sparse_infill_pattern=sparse_infill_pattern, top_shell_layers=top_shell_layers, bottom_shell_layers=bottom_shell_layers)
    if preview not in PREVIEW_MODES:
        raise api_error(422, "INVALID_PARAMETER", f"preview must be one of: {', '.join(PREVIEW_MODES)}")
    filename = file.filename or "upload.stl"
    if Path(filename).suffix.lower() != ".stl":
        raise api_error(415, "UNSUPPORTED_MEDIA", "The slicer accepts STL files only.")
    if not ORCA_BIN.is_file():
        raise api_error(503, "ENGINE_MISSING", "The pinned OrcaSlicer binary is not available.")

    material_profile = MATERIALS[material]
    with native_job(prefix="open-slice-") as temporary:
        job = Path(temporary)
        input_path = job / "input.stl"
        output_dir = job / "output"
        output_dir.mkdir()
        upload_size = await save_upload(file, input_path)
        try:
            inspection = inspect_stl(input_path, max_triangles=MAX_STL_TRIANGLES, max_line_bytes=MAX_STL_LINE_BYTES)
        except ValueError as exc:
            raise api_error(400, "SOURCE_INVALID", str(exc)) from exc

        decision = route(printer, material, inspection["dimensions_mm"])
        selected_printer = decision.printer.key
        machine_path, process_base, filament_path = printer_profile_sources(selected_printer, material, job)
        process_path = job / "process.json"
        # Same automatic tree supports as the project path, so the quoted supports
        # are the supports the delivered project will print.
        effective = build_process_profile(
            process_base,
            quality,
            strength,
            process_path,
            str(material_profile["label"]),
            automatic_supports=True,
            nozzle_diameter_mm=machine_nozzle_diameter_mm(machine_path),
            settings=settings,
        )
        env = isolated_orca_env(job)
        # OrcaSlicer 2.5.0 turned the CLI arranger's --allow-rotations default off
        # (2.4.2 had it on). Pass it explicitly from the printer's arrange policy so
        # the quote arranges the way the delivered project does.
        allow_rotations = bool(PROJECT_PRINTERS[selected_printer]["arrange_rotations"])

        def slice_command(rotations: bool) -> list[str]:
            command = [
                "xvfb-run", "-a", str(ORCA_BIN),
                "--slice", "0",
                "--arrange", "1",
                "--allow-rotations=1" if rotations else "--allow-rotations=0",
            ]
            if not preoriented:
                command.extend(["--orient", "1"])
            command.extend([
                "--ensure-on-bed",
                "--allow-newer-file",
                "--load-settings", f"{machine_path};{process_path}",
                "--load-filaments", str(filament_path),
                "--outputdir", str(output_dir),
                str(input_path),
            ])
            return command

        def read_engine_result() -> dict | None:
            result_path = output_dir / "result.json"
            if not result_path.is_file():
                return None
            try:
                return json.loads(result_path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                return None

        arranged_with_rotation = False
        try:
            async with NATIVE.reservation(QUEUE_TIMEOUT_SECONDS):
                completed = await disconnect_guard(request, NATIVE.run(slice_command(allow_rotations), cwd=job, timeout=SLICE_TIMEOUT_SECONDS, env=env))
                engine_result = read_engine_result()
                if not allow_rotations and orca_found_no_suitable_objects(completed, engine_result) and source_is_rod_like(inspection["dimensions_mm"]):
                    # The routing rule accepted this part, so it fits the envelope, but
                    # Orca's arranger keeps the skirt distance plus a 12 mm tree-support
                    # allowance per side and could not place it axis-aligned: a rod that
                    # only fits the square bed diagonally, or a tall pin Orca's
                    # auto-orientation laid down. The project path rescues exactly this
                    # case, and only for rod-like parts, with a controlled 45-degree
                    # rotation after export; the quote gets one retry that lets the
                    # arranger rotate the same parts, so both paths accept the same
                    # shapes. A broad part that does not fit axis-aligned stays refused
                    # here as it is refused by the project's layout repair.
                    arranged_with_rotation = True
                    shutil.rmtree(output_dir)
                    output_dir.mkdir()
                    completed = await disconnect_guard(request, NATIVE.run(slice_command(True), cwd=job, timeout=SLICE_TIMEOUT_SECONDS, env=env))
                    engine_result = read_engine_result()
        except NativeError as exc:
            raise native_error(exc) from exc

        if completed.returncode != 0:
            diagnostic = (completed.stderr or completed.stdout or "OrcaSlicer failed")[-2000:]
            raise api_error(422, "SLICE_FAILED", "OrcaSlicer could not slice this model.", engine_result=engine_result, diagnostic=diagnostic)
        try:
            gcode = find_output(output_dir)
        except RuntimeError as exc:
            diagnostic = (completed.stderr or completed.stdout or str(exc))[-2000:]
            raise api_error(422, "SLICE_FAILED", str(exc), engine_result=engine_result, diagnostic=diagnostic) from exc

        summary = parse_gcode_summary(gcode)
        analysis = analyse_extrusions(gcode)
        support = support_summary(analysis, summary["filament_grams"])
        summary.update(
            {
                "support_grams": support["support_grams"],
                "supports_used": support["supports_used"],
                "bounding_box_mm": [round(float(value), 3) for value in inspection["dimensions_mm"]],
                "triangle_count": inspection.get("triangle_count"),
            }
        )
        toolpath = sample_toolpath(gcode, MAX_PREVIEW_MOVES) if preview == "moves" else empty_toolpath(analysis["total_extrusion_moves"])
        return {
            "engine": {
                "name": "OrcaSlicer",
                "version": ORCA_VERSION,
                "license": "AGPL-3.0",
                "source": SOURCE_CODE_URL or None,
                "service_commit": SERVICE_COMMIT_SHA or None,
            },
            "request": {
                "filename": Path(filename).name,
                "upload_bytes": upload_size,
                "material": material,
                "quality": quality,
                "strength": strength,
                "preoriented": preoriented,
                "printer": printer,
                "preview": preview,
                **settings,
            },
            "source": {"sha256": sha256_file(input_path), "inspection": inspection},
            "printer": printer_payload(decision),
            "effective_process": {
                "material": material_profile["label"],
                "layer_height_mm": float(effective["layer_height"]),
                **effective_settings(effective),
                "supports": "automatic",
                "support_type": effective.get("support_type"),
                "printer": selected_printer,
                "temporary_generic_machine_profile": bool(decision.printer.temporary_generic),
            },
            "profiles": {
                "machine": {"identity": f"{selected_printer}:machine", "sha256": sha256_file(machine_path)},
                "process": {"identity": f"{selected_printer}:{material}:{quality}:{strength}:process", "sha256": sha256_file(process_path)},
                "filament": {"identity": f"{selected_printer}:{material}:filament", "sha256": sha256_file(filament_path)},
            },
            "summary": summary,
            "extrusion": {
                "total_extrusion_moves": analysis["total_extrusion_moves"],
                "extruded_mm_by_feature": analysis["extruded_mm_by_feature"],
                "support_fraction": support["support_fraction"],
            },
            "toolpath": toolpath,
            "gcode_sha256": hashlib.sha256(gcode.read_bytes()).hexdigest(),
            "warnings": slice_warnings(inspection, decision, summary, support, completed.stderr, arranged_with_rotation),
            "notes": [
                "Sampled preview moves are for visualisation; validate production G-code in OrcaSlicer desktop.",
                "The quote slices one STL with one material profile per request; printer choice is internal to the workshop.",
            ],
        }
