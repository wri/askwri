from worker.parsing import quality

LAYER = "Table 2. Emissions 2019 2020 2021: 4.5 3.9 2.1 per cent, 1,250 t"


def test_full_transcription_scores_one():
    assert quality.score(LAYER, LAYER) == 1.0


def test_dropped_numbers_lower_the_score():
    s = quality.score("Table 2. Emissions 2019 2020 2021", LAYER)
    assert s is not None and s < 0.6


def test_comma_and_point_are_the_same_number_and_superscripts_fold():
    assert quality.score("1.250 t ⁴ 1 2 3 9", "1,250 t 4 1 2 3 9") == 1.0


def test_html_markup_numbers_do_not_count():
    out = '<table><tr><td colspan="2">4.5</td><td rowspan="3">3.9</td></tr></table> 2.1 2019 2020'
    assert quality.score(out, "4.5 3.9 2.1 2019 2020") == 1.0


def test_numbers_inside_html_attributes_do_not_count():
    layer = "4.5 3.9 2.1 2019 2020"
    out = '<table><tr><td colspan="2020">4.5 3.9 2.1 2019</td></tr></table>'
    assert quality.score(out, layer) == 0.8


def test_too_few_reference_numbers_is_not_scored():
    assert quality.score("anything", "only 1 2 3 4 numbers") is None


def test_damaged_layer_is_not_scored():
    damaged = "1 2 3 4 5 6 " + "�" * 5
    assert quality.score("1 2 3 4 5 6", damaged) is None
