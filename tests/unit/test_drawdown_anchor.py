import numpy as np
import pandas as pd
import pytest

from etf_strategy_admission.admission.gates import _mdd
from etf_strategy_admission.admission.redteam.metrics import max_drawdown
from etf_strategy_admission.core import metrics as core_metrics
from etf_strategy_admission.review.metrics import metrics
from etf_strategy_admission.runtime.reporting.daily_report import _nav_svg
from etf_strategy_admission.strategy_dispatch import _shanghai_timestamp


@pytest.mark.parametrize("r", [[-0.1], [-0.1, 0, 0.01], [0.0, -0.1, 0], [0.1, -0.1]])
def test_gates_include_initial_nav(r):
    for fn in (_mdd, max_drawdown):
        assert fn(pd.Series(r)) == pytest.approx(0.1)
    assert metrics(pd.DataFrame({"net_return": r}))["max_drawdown"] == pytest.approx(-0.1)


def test_core_metrics_export_and_nonfinite_fail_closed():
    assert "return_drawdown" in core_metrics.__all__
    # Canary C-21 contract: max_drawdown drops +/-inf from NAV series; return_drawdown fails closed.
    assert core_metrics.max_drawdown(pd.Series([1.0, np.inf, 1.0])) == 0.0
    assert core_metrics.max_drawdown(pd.Series([1.0, -np.inf, 1.0])) == 0.0
    assert core_metrics.return_drawdown(pd.Series([0.01, np.inf])) == 1.0
    assert core_metrics.return_drawdown(pd.Series([0.01, -np.inf])) == 1.0
    assert core_metrics.return_drawdown(pd.Series([-1.0])) == 1.0


@pytest.mark.parametrize("bad", [None, pd.NaT, True, False])
def test_shanghai_timestamp_rejects_invalid_values(bad):
    with pytest.raises(ValueError, match="invalid"):
        _shanghai_timestamp(bad)


def test_nav_svg_filters_nonfinite_values():
    html = _nav_svg(pd.DataFrame({"nav": [1.0, np.inf, 0.9, -np.inf]}))
    assert "nan" not in html.lower()
    assert "inf" not in html.lower()
    assert "<svg" in html
    assert "NAV unavailable" in _nav_svg(pd.DataFrame({"nav": [np.inf, -np.inf]}))

