import json
from typing import Any

from dhara.generate import Drafts

ANSWER = {
    "abstain": False,
    "short_answer": 'Yes, "in part" [S1].',
    "points": [{"text": "a } tricky ] one, {", "cites": ["S1"]}, {"text": 'quoted \\ "b"', "cites": ["J2", "J3"]}],
    "authorities": [{"id": "J2", "proposition": "not a point"}],
}


def stream(*texts: str) -> list[tuple[str, Any]]:
    got: list[tuple[str, Any]] = []
    drafts = Drafts(lambda kind, item: got.append((kind, item)))
    for text in texts:
        for i in range(1, len(text) + 1):
            drafts.feed(text[:i])
    return got


def test_each_part_is_sent_once_when_complete() -> None:
    want = [("short_answer", ANSWER["short_answer"])] + [("point", p) for p in ANSWER["points"]]
    assert stream(json.dumps(ANSWER)) == want
    assert stream(json.dumps(ANSWER, indent=2)) == want


def test_a_retry_does_not_repeat_what_was_sent() -> None:
    text = json.dumps(ANSWER)
    cut = text[: text.index("quoted")]  # the first try stops inside the second point
    assert [k for k, _ in stream(cut, text)] == ["short_answer", "point", "point"]


def test_nothing_is_sent_for_an_abstention() -> None:
    assert stream(json.dumps({**ANSWER, "abstain": True})) == []
