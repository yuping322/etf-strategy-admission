import pandas as pd
import pytest

from etf_strategy_admission.admission.gates import _mdd
from etf_strategy_admission.admission.redteam.metrics import max_drawdown
from etf_strategy_admission.review.metrics import metrics


@pytest.mark.parametrize("r", [[-0.1], [-0.1, 0, 0.01], [0.0, -0.1, 0], [0.1, -0.1]])
def test_gates_include_initial_nav(r):
    for fn in (_mdd, max_drawdown):
        assert fn(pd.Series(r)) == pytest.approx(0.1)
    assert metrics(pd.DataFrame({"net_return": r}))["max_drawdown"] == pytest.approx(-0.1)
