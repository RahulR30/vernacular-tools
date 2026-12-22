"""values_equal: robust structural equality used by the equivalence checker."""
import pytest

pytest.importorskip("matplotlib")
pytest.importorskip("pandas")
pytest.importorskip("networkx")
pytest.importorskip("numpy")

import matplotlib

matplotlib.use("Agg")
import matplotlib.colors as mcolors  # noqa: E402
import networkx as nx  # noqa: E402
import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402
import pytest  # noqa: E402

from vernacular.gate.equiv import values_equal  # noqa: E402


def eq(a, b, **kw):
    return values_equal(a, b, **kw)[0]


@pytest.mark.parametrize("a,b", [
    (1, 1.0), (0.1 + 0.2, 0.3), (np.float32(0.5), 0.5), (np.int64(3), 3),
    (float("nan"), np.nan), ([1, 2], (1, 2)), (np.array([1.0, 2.0]), [1, 2]),
    (np.array([1.0, np.nan]), [1.0, float("nan")]),
    ({"a": [1, 2]}, {"a": np.array([1, 2])}),
    ("red", "#ff0000"), ("#FF0000", (1.0, 0.0, 0.0)), ((1, 0, 0), "r"),
    ([(0.0, 0.0, 1.0), (1, 1, 1)], ["blue", "white"]),
    (pd.Series([1.0, 2.0], index=[5, 6]), [1.0, 2.0]),
    (pd.Series([1.0, 2.0], index=[5, 6], name="a"), pd.Series([1.0, 2.0], name="b")),
    (pd.DataFrame({"x": [1, 2]}, index=[3, 4]), pd.DataFrame({"x": [1.0, 2.0]})),
    ({1, 2}, frozenset({2, 1})), (None, None), (True, np.bool_(True)),
    (mcolors.ListedColormap(["red", "blue"]), mcolors.ListedColormap([(1, 0, 0), (0, 0, 1)])),
    (nx.path_graph(3), nx.Graph([(1, 2), (0, 1)])),
    (pd.Series(["a", None], dtype=object).to_numpy(), ["a", None]),
])
def test_equal(a, b):
    assert eq(a, b), values_equal(a, b)


@pytest.mark.parametrize("a,b", [
    (1, 1.01), ([1, 2], [1, 2, 3]), (np.array([1.0, 2.0]), np.array([[1.0, 2.0]])),
    ("red", "blue"), ("abc", "abd"), ((1.0, 0.0, 0.0), "blue"),
    ({"a": 1}, {"a": 1, "b": 2}), (None, 0), ([], None), (True, False),
    (pd.DataFrame({"x": [1, 2]}), pd.DataFrame({"y": [1, 2]})),
    (nx.path_graph(3), nx.DiGraph(nx.path_graph(3))), (nx.path_graph(3), nx.complete_graph(3)),
    (np.array([1.0, np.nan]), [1.0, 2.0]),
    # mixed object list must not be coerced to str by np.asarray
    (pd.Series([2.0, None, "z"], dtype=object).to_numpy(), [2.0, "z"]),
    (np.array(["1.0", "z"]), [1.0, "z"]),
])
def test_not_equal(a, b):
    ok, why = values_equal(a, b)
    assert not ok and why


def test_index_respected_when_asked():
    a = pd.Series([1.0, 2.0], index=[5, 6])
    b = pd.Series([1.0, 2.0])
    assert eq(a, b)
    assert not eq(a, b, ignore_index=False)


def test_tolerance():
    assert eq(1.0, 1.0 + 1e-9)
    assert not eq(1.0, 1.001)
    assert eq(1.0, 1.001, rtol=1e-2)


def test_reason_points_at_location():
    ok, why = values_equal({"k": [1, 2, 3]}, {"k": [1, 2, 4]})
    assert not ok and "['k']" in why and "[2]" in why
