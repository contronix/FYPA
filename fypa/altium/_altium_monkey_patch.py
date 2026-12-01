"""Temporary fix for altium_monkey 2026.8.1: harness geometry ignores ``_Frac``.

On a sheet drawn off the 10-mil grid (e.g. metric), harness connectors, ports
and signal harnesses carry fractional coordinates (``Location.Y_Frac``,
``XSize_Frac``, ``PrimaryConnectionPosition_Frac``, ``Width_Frac``).
``find_harness_bundle_info`` compares integers only, so a connector loses
its signal harness and port. Its entries then keep bare names (``VDD``), and
the compiler merges every same-named entry on the sheet: independent rails
become one net, and SINKs on them short the regulators together.

This module swaps in a full-precision ``find_harness_bundle_info`` and widens
``_build_port_location_map`` with full-precision port ends. It does nothing
on any other altium_monkey version.

shortcut: monkeypatch of private altium_monkey functions until upstream fixes
the issue; drop this module (and its import in extract.py) once a fixed
release is pinned.
"""
from __future__ import annotations

import logging
from collections.abc import Iterable
from importlib.metadata import PackageNotFoundError, version

log = logging.getLogger(__name__)

PATCHED_VERSION = "2026.8.1"
_FRAC_SCALE = 100000
# Modules that import the two functions by name and so need the new binding.
_TARGET_MODULES = (
    "altium_monkey.altium_netlist_multi_sheet_support",
    "altium_monkey.altium_netlist_multi_sheet",
    "altium_monkey.altium_design_compiler",
    "altium_monkey.altium_compiled_design_netlist",
)


def _frac(obj: object, attr: str) -> float:
    return int(getattr(obj, attr, 0) or 0) / _FRAC_SCALE


def _raw_coord(obj: object, field: str, whole: int) -> float:
    """``whole`` plus its ``<field>_Frac`` part from the raw record."""
    # get_ports() hands out info wrappers whose parsed record sits on ``.record``.
    record = (getattr(obj, "_record", None)
              or getattr(getattr(obj, "record", None), "_record", None) or {})
    try:
        frac = int(record.get(f"{field}_Frac", 0) or 0)
    except (TypeError, ValueError):
        frac = 0
    return int(whole or 0) + frac / _FRAC_SCALE


def _point_key(x: float, y: float) -> tuple[int, int]:
    return (round(x), round(y))


def _wrap_port_location_map(original):
    def _build_port_location_map(schdoc):
        port_location_map = original(schdoc)
        for port in schdoc.get_ports():
            # The info wrapper's location is a plain tuple; the fractional
            # parts live on the parsed record's location.
            precise = getattr(getattr(port, "record", None), "location", None)
            if not port.name or precise is None or isinstance(precise, tuple):
                continue
            fx = int(precise.x) + _frac(precise, "x_frac")
            fy = int(precise.y) + _frac(precise, "y_frac")
            port_location_map.setdefault(_point_key(fx, fy), port.name)
            width = getattr(port, "width", 0) or 0
            if width:
                fw = _raw_coord(port, "Width", width)
                port_location_map.setdefault(_point_key(fx + fw, fy), port.name)
        return port_location_map
    return _build_port_location_map


def find_harness_bundle_info(connector, signal_harnesses, port_location_map):
    """Upstream ``find_harness_bundle_info`` on full-precision coordinates."""
    result: dict[str, object] = {"port_name": "", "signal_harness_ids": []}
    if not signal_harnesses or not isinstance(signal_harnesses, Iterable):
        return result
    loc = getattr(connector, "location", None)
    if loc is None:
        return result
    harness_y = int(loc.y) + _frac(loc, "y_frac") - _raw_coord(
        connector, "PrimaryConnectionPosition",
        getattr(connector, "primary_connection_position", 0))
    x_left = int(loc.x) + _frac(loc, "x_frac")
    x_right = x_left + _raw_coord(connector, "XSize",
                                  getattr(connector, "xsize", 0))
    signal_harness_ids: list[str] = []
    for signal_harness in signal_harnesses:
        points = getattr(signal_harness, "points", None)
        if not points or len(points) < 2:
            continue
        precise = [(p, p.x + _frac(p, "x_frac"), p.y + _frac(p, "y_frac"))
                   for p in points]
        if not any(abs(py - harness_y) < 0.5
                   and (abs(px - x_left) < 0.5 or abs(px - x_right) < 0.5)
                   for _p, px, py in precise):
            continue
        sh_id = str(getattr(signal_harness, "unique_id", "") or "").strip()
        if sh_id and sh_id not in signal_harness_ids:
            signal_harness_ids.append(sh_id)
        for p, px, py in precise:
            port_name = (port_location_map.get((p.x, p.y))
                         or port_location_map.get(_point_key(px, py)))
            if port_name:
                result["port_name"] = port_name
                result["signal_harness_ids"] = signal_harness_ids
                return result
    result["signal_harness_ids"] = signal_harness_ids
    return result


def apply() -> bool:
    """Install the fix on altium_monkey ``PATCHED_VERSION``; True if applied."""
    import importlib

    try:
        installed = version("altium-monkey")
    except PackageNotFoundError:
        return False
    if installed != PATCHED_VERSION:
        log.warning(
            "altium_monkey %s: harness _Frac patch written for %s is not "
            "applied; check whether upstream fixed off-grid harness matching "
            "and remove fypa/altium/_altium_monkey_patch.py.",
            installed, PATCHED_VERSION)
        return False
    support = importlib.import_module(_TARGET_MODULES[0])
    if getattr(support, "_fypa_frac_patch", False):
        return True
    port_map = _wrap_port_location_map(getattr(support, "_build_port_location_map"))
    for name in _TARGET_MODULES:
        mod = importlib.import_module(name)
        if hasattr(mod, "_build_port_location_map"):
            setattr(mod, "_build_port_location_map", port_map)
        if hasattr(mod, "find_harness_bundle_info"):
            setattr(mod, "find_harness_bundle_info", find_harness_bundle_info)
    setattr(support, "_fypa_frac_patch", True)
    return True


APPLIED = apply()
