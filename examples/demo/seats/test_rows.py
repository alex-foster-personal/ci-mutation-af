from rows import gate_row_open


def test_both_edges_are_open():
    assert gate_row_open(1, 10)
    assert gate_row_open(10, 10)


def test_outside_is_closed():
    assert not gate_row_open(0, 10)
    assert not gate_row_open(11, 10)
