"""Online marking and the data consumed by the exported browser exercise."""

import json
import re
import unicodedata
from html.parser import HTMLParser

import pytest

from app.exporters.html_exporter import export_html
from app.models import QuestionType
from app.web.routes_practice import _score_submission


class Controls(HTMLParser):
    def __init__(self):
        super().__init__()
        self.checks = []
        self.options = []

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if tag == "input" and values.get("type") == "checkbox":
            self.checks.append(values["value"])
        if tag == "option":
            self.options.append(values["value"])


def exercise(package):
    groups = package.question_groups
    for number, group in enumerate(groups, 1):
        group.questions = group.questions[:1]
        group.questions[0].number = number
        group.questions[0].acceptable_answers = []
    groups[0].type = QuestionType.TRUE_FALSE_NOT_GIVEN
    groups[0].questions[0].answer = "TRUE"
    groups[1].type = QuestionType.MULTIPLE_CHOICE
    groups[1].instructions = "Choose TWO letters."
    groups[1].options = ["A. East, coast", "B. Central", "C. West"]
    groups[1].questions[0].answer = "C; A"
    groups[2].type = QuestionType.MATCHING_INFORMATION
    groups[2].options = []
    groups[2].questions[0].answer = package.passage.paragraphs[0].label
    return package


@pytest.mark.parametrize("answer, score", [
    (["A. East, coast", "C. West"], 1),
    (["Ｃ", "a"], 1),
    (["A", "A", "C"], 0),
    (["A", "B"], 0),
    (["C"], 0),
    ([], 0),
    ("", 0),
])
def test_multiple_labels_are_resolved_before_marking(valid_package, answer, score):
    _, count = _score_submission(exercise(valid_package), {"2": answer})
    assert count == score


def test_offline_has_usable_choices_and_same_marking_sets(valid_package, tmp_path):
    package = exercise(valid_package)
    markup = export_html(package, tmp_path / "exercise.html").read_text("utf8")
    controls = Controls()
    controls.feed(markup)
    assert controls.checks == package.question_groups[1].options
    assert controls.options[1:] == [p.label for p in package.passage.paragraphs]
    key = json.loads(re.search(r'id="answer-key">(.*?)</script>', markup).group(1))
    assert sorted(key["2"]["sets"][0]) == ["a", "c"]
    assert key["2"]["aliases"]["a. east, coast"] == "a"


@pytest.mark.parametrize("expected, submitted, score", [
    ("Straße", "STRASSE", 1),
    ("Σίσυφος", "ΣΊΣΥΦΟΣ", 1),
    ("ΟΣ", "ος", 1),
    ("Café", "CAFE\u0301", 1),
    ("İ", "i\u0307", 1),
    ("Ꭰ", "ꭰ", 1),
    ("City Rail", "\u0085City\x1cRail\u0085", 1),
    ("City Rail", "\ufeffCity Rail", 0),
    ("City Rail", "\u00a0Ｃｉｔｙ\u2009Rail ", 1),
    ("Unit", "Unit\ufeff", 0),
    ("Coast", "Coast!", 0),
    ("Word", "", 0),
])
def test_offline_casefold_data_matches_web_marking(valid_package, tmp_path, expected, submitted, score):
    package = exercise(valid_package)
    group = package.question_groups[0]
    group.type = QuestionType.SENTENCE_COMPLETION
    group.options = []
    group.questions[0].answer = expected
    _, count = _score_submission(package, {"1": submitted})
    assert count == score
    markup = export_html(package, tmp_path / "exercise.html").read_text("utf8")
    folds = json.loads(re.search(r'id="casefold-overrides">(.*?)</script>', markup).group(1))
    key = json.loads(re.search(r'id="answer-key">(.*?)</script>', markup).group(1))
    text = " ".join(unicodedata.normalize("NFKC", submitted).split())
    folded = "".join(folds.get(ch, ch.lower()) for ch in text)
    assert folded == text.casefold()
    assert ([folded] in key["1"]["sets"]) == bool(score)
