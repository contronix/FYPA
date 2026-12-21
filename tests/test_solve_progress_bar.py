"""The load / solve progress bar must not read 100% while work is running.

It counts stages, against a forecast from ``_SolveWorker._expected_stage_count``.
A load-only Altium import used to be forecast at 2 stages and reach them with
"Loading project from disk…", so the bar sat full through the whole extract.
"""
from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("PySide6")


@pytest.fixture(scope="module")
def qapp():
    from PySide6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


def _updater(qapp):
    from PySide6.QtCore import QObject, Signal
    from PySide6.QtWidgets import QProgressDialog

    from fypa.viewer.solve_worker import _SolveProgressUpdater

    class _FakeWorker(QObject):
        stage_changed = Signal(str)
        substage_changed = Signal(str)
        total_stages = Signal(int)

    dlg = QProgressDialog("", "Cancel", 0, 0)
    worker = _FakeWorker()
    upd = _SolveProgressUpdater(dlg, worker)
    return dlg, worker, upd


def test_bar_counts_finished_stages(qapp):
    dlg, worker, upd = _updater(qapp)
    worker.total_stages.emit(3)
    worker.stage_changed.emit("one")
    assert dlg.value() == 0
    worker.stage_changed.emit("two")
    worker.stage_changed.emit("three")
    assert dlg.value() == 2 and dlg.maximum() == 3
    upd.stop()


def test_overrun_never_fills_the_bar(qapp):
    dlg, worker, upd = _updater(qapp)
    worker.total_stages.emit(2)
    for i in range(6):
        worker.stage_changed.emit(f"stage {i}")
        assert dlg.value() < dlg.maximum()
    upd.stop()


def _worker(**kw):
    from fypa.altium.loader import SolveSettings
    from fypa.viewer.solve_worker import _SolveWorker
    return _SolveWorker(Path("nowhere/t.PrjPcb"), SolveSettings(), **kw)


def test_load_only_forecast_covers_extract_and_copper(qapp):
    # Cached import, cache miss: Checking design-info cache, Loading project
    # from disk, Opening design, then the copper (check, changed nets, build).
    assert _worker(load_only=True)._expected_stage_count() == 6
    # Clean: Loading project from disk, Opening design, Building copper.
    assert _worker(load_only=True,
                   use_design_cache=False)._expected_stage_count() == 3


def test_forecast_counts_a_restored_setup(qapp):
    w = _worker(load_only=True, restore_setup=True)
    base = w._expected_stage_count()
    w._saved_setup = object()
    assert w._expected_stage_count() == base + 1


def test_real_worker_uses_stages_only_for_loads(qapp):
    from PySide6.QtWidgets import QProgressDialog

    from fypa.viewer.solve_worker import _SolveProgressUpdater

    for loading in (True, False):
        worker = _worker(load_only=loading)
        dlg = QProgressDialog("", "Cancel", 0, 0)
        updater = _SolveProgressUpdater(dlg, worker)
        try:
            worker.total_stages.emit(6)
            assert dlg.maximum() == (6 if loading else updater._SCALE)
            worker.stage_changed.emit("Loading design")
            worker.stage_changed.emit("Preparing copper")
            if loading:
                assert dlg.value() == 1
            else:
                worker.solve_rounds.emit(1, 2, "")
                assert updater._PRE_END < dlg.value() < updater._SOLVE_END
        finally:
            updater.stop()
