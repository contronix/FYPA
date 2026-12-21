"""The solve progress dialog fills its bar by the adaptive-gain rounds, not
by counting stages - so it never sticks while round after round runs."""
from __future__ import annotations

import pytest


@pytest.fixture(scope="module")
def qapp():
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    yield QApplication.instance() or QApplication([])


def test_bar_follows_rounds_and_time_left(qapp, monkeypatch):
    from PySide6.QtCore import QObject, Signal
    from PySide6.QtWidgets import QProgressDialog

    from fypa.viewer import solve_worker as W

    class FakeWorker(QObject):
        stage_changed = Signal(str)
        substage_changed = Signal(str)
        solve_rounds = Signal(int, int, str)

    now = [0.0]
    monkeypatch.setattr(W.time, "monotonic", lambda: now[0])
    dlg = QProgressDialog("x\ny", "Cancel", 0, 0)
    dlg.show()
    dlg.setFixedWidth(900)
    w = FakeWorker()
    up = W._SolveProgressUpdater(dlg, w)
    seen = []

    def step(t, fn, *a):
        now[0] = t
        fn(*a)
        up._render()
        seen.append(dlg.value())

    step(1, w.stage_changed.emit, "Loading…")
    step(2, w.solve_rounds.emit, 0, 1, "")
    step(2, w.stage_changed.emit, "Meshing + solving…")
    step(60, w.solve_rounds.emit, 1, 2, "max gain change 5 %")
    step(80, w.solve_rounds.emit, 2, 4, "max gain change 0.5 %")
    # Halfway through round 3: 20 s per round, 2 rounds left from t=80.
    now[0] = 90
    up._render()
    seen.append(dlg.value())
    assert "Round 3 of ~4" in dlg.labelText()
    assert "~30s left" in dlg.labelText()
    step(100, w.solve_rounds.emit, 3, 3, "converged")
    assert "Solved in 3 rounds" in dlg.labelText()
    step(101, w.stage_changed.emit, "Packaging solution…")
    assert seen == sorted(seen)
    assert seen[-1] > W._SolveProgressUpdater._SOLVE_END
    # Round 3 was half done: bar sits between rounds 2 and 3 of the solve.
    lo = W._SolveProgressUpdater._PRE_END
    span = W._SolveProgressUpdater._SOLVE_END - lo
    assert lo + span * 78 / 118 <= seen[5] <= lo + span * 98 / 118
    up.stop()
    dlg.close()
