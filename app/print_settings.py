"""Optional per-request print settings on top of the quality and strength choices.

Every setting is independent. One that is not sent keeps what the strength tier and the material profile say.
"""

from __future__ import annotations

RANGES = {
    "wall_loops": (2, 8),
    "sparse_infill_density": (10, 100),
    "top_shell_layers": (2, 15),
    "bottom_shell_layers": (2, 15),
}
# The one pattern a caller may ask for; without it the material profile's own pattern is used.
INFILL_PATTERNS = ("gyroid",)
# Flexible filaments: less infill, and the profile pattern stays.
FLEXIBLE_MAX_INFILL = 50
# Orca fills solid only with a line pattern, whatever else was chosen.
SOLID_INFILL_PATTERN = "zig-zag"


class PrintSettingError(ValueError):
    pass


def requested_settings(
    material: str,
    wall_loops: int | None = None,
    sparse_infill_density: int | None = None,
    sparse_infill_pattern: str | None = None,
    top_shell_layers: int | None = None,
    bottom_shell_layers: int | None = None,
) -> dict:
    """The settings that were actually sent, checked."""
    sent = {
        "wall_loops": wall_loops,
        "sparse_infill_density": sparse_infill_density,
        "sparse_infill_pattern": sparse_infill_pattern,
        "top_shell_layers": top_shell_layers,
        "bottom_shell_layers": bottom_shell_layers,
    }
    sent = {name: value for name, value in sent.items() if value is not None}
    for name, (low, high) in RANGES.items():
        if name in sent and not low <= sent[name] <= high:
            raise PrintSettingError(f"{name} must be between {low} and {high}")
    pattern = sent.get("sparse_infill_pattern")
    if pattern is not None and pattern not in INFILL_PATTERNS:
        raise PrintSettingError(f"sparse_infill_pattern must be one of: {', '.join(INFILL_PATTERNS)}")
    if material.startswith("tpu"):
        if sent.get("sparse_infill_density", 0) > FLEXIBLE_MAX_INFILL:
            raise PrintSettingError(f"sparse_infill_density must be at most {FLEXIBLE_MAX_INFILL} for flexible materials")
        if pattern is not None:
            raise PrintSettingError("sparse_infill_pattern cannot be chosen for flexible materials")
    return sent


def apply_settings(profile: dict, settings: dict) -> None:
    """Write the requested settings into an Orca process profile."""
    if "wall_loops" in settings:
        profile["wall_loops"] = str(settings["wall_loops"])
    if "sparse_infill_pattern" in settings:
        profile["sparse_infill_pattern"] = settings["sparse_infill_pattern"]
    density = settings.get("sparse_infill_density")
    if density is not None:
        profile["sparse_infill_density"] = f"{density}%"
        if density == 100:
            profile["sparse_infill_pattern"] = SOLID_INFILL_PATTERN
    for side in ("top", "bottom"):
        if f"{side}_shell_layers" in settings:
            profile[f"{side}_shell_layers"] = str(settings[f"{side}_shell_layers"])
            # With a minimum thickness Orca adds layers to reach it; the number asked for is the number printed.
            profile[f"{side}_shell_thickness"] = "0"


def effective_settings(profile: dict) -> dict:
    """What the profile handed to Orca says, for the reply."""
    return {
        "wall_loops": int(profile["wall_loops"]),
        "infill_percent": int(str(profile["sparse_infill_density"]).rstrip("%")),
        "infill_pattern": profile.get("sparse_infill_pattern"),
        "top_shell_layers": int(profile["top_shell_layers"]),
        "bottom_shell_layers": int(profile["bottom_shell_layers"]),
        "top_shell_thickness_mm": float(profile.get("top_shell_thickness") or 0),
        "bottom_shell_thickness_mm": float(profile.get("bottom_shell_thickness") or 0),
    }


def advertised() -> dict:
    """For /health: a caller sends these fields only to a service that lists them."""
    return {
        **{name: {"min": low, "max": high} for name, (low, high) in RANGES.items()},
        "sparse_infill_pattern": list(INFILL_PATTERNS),
        "flexible_max_infill_density": FLEXIBLE_MAX_INFILL,
    }
