from covershift.cover import split_cover


def test_two_halves_cover_the_shift():
    assert split_cover((14, 18), [(1, 14, 16), (2, 16, 18)]) == [(1, 14, 16), (2, 16, 18)]


def test_picks_the_fewest_people():
    plan = split_cover((14, 18), [(1, 14, 15), (2, 14, 17), (3, 15, 16), (4, 16, 18)])
    assert [p[0] for p in plan] == [2, 4]


def test_gap_means_no_plan():
    assert split_cover((14, 18), [(1, 14, 15), (2, 16, 18)]) is None
