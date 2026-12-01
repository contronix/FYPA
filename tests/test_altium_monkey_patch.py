"""Off-grid harness matching fix for altium_monkey 2026.8.1."""
from types import SimpleNamespace as NS

import pytest

from fypa.altium import _altium_monkey_patch as P

if not P.APPLIED:
    pytest.skip("patch only applies to altium_monkey "
                f"{P.PATCHED_VERSION}", allow_module_level=True)


def _pt(x, xf, y, yf):
    return NS(x=x, x_frac=xf, y=y, y_frac=yf)


# A connector on a metric grid: the harness line runs at
# y = 850.39370 - 11.81128 = 838.58242, where the signal harness ends; the
# integer maths of upstream gives 839 and misses it.
_CONNECTOR = NS(
    location=_pt(856, 29895, 850, 39370), xsize=35,
    primary_connection_position=11,
    _record={"XSize_Frac": "43307", "PrimaryConnectionPosition_Frac": "81128"},
)
_HARNESS = NS(unique_id="SH1", points=[_pt(856, 29895, 838, 58242),
                                       _pt(826, 77140, 838, 58242)])


def test_off_grid_connector_finds_its_signal_harness_and_port():
    from altium_monkey import altium_netlist_multi_sheet_support as S

    info = S.find_harness_bundle_info(
        _CONNECTOR, [_HARNESS], {(827, 839): "RAIL_A"})
    assert info == {"port_name": "RAIL_A", "signal_harness_ids": ["SH1"]}


def test_off_grid_port_end_is_keyed_on_full_precision():
    from altium_monkey import altium_netlist_multi_sheet_support as S

    # Port at x = 70.86609, width 82.67717: its end is 153.54326, which
    # upstream keys as 152.
    port = NS(name="RAIL_B", location=(70, 1074), width=82,
              record=NS(location=_pt(70, 86609, 1074, 80282),
                        _record={"Width_Frac": "67717"}))
    sch = NS(get_ports=lambda: [port], get_sheet_symbols=list)
    assert S._build_port_location_map(sch)[(154, 1075)] == "RAIL_B"


def test_on_grid_geometry_still_matches():
    info = P.find_harness_bundle_info(
        NS(location=_pt(100, 0, 200, 0), xsize=40,
           primary_connection_position=10, _record={}),
        [NS(unique_id="SH", points=[_pt(100, 0, 190, 0), _pt(60, 0, 190, 0)])],
        {(60, 190): "P"})
    assert info["port_name"] == "P"
