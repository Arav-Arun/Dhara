"""The pipeline's own rules on a four-judgment corpus built here, so they run without the real data."""

import threading
from collections.abc import Iterator
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from dhara import api, db, index, judgments, library, llm, mapping, rerank
from dhara.agent import Pipeline, Trace
from dhara.config import settings
from dhara.retrieve import Hit, Index, Query
from dhara.verify import check

PROVISIONS = [
    ("BNS:102", "BNS", "102", 10_200_000, "Culpable homicide by causing death of another", "Whoever causes death."),
    ("BNS:103", "BNS", "103", 10_300_000, "Punishment for murder", "Whoever commits murder shall be punished."),
    ("BNS:303", "BNS", "303", 30_300_000, "Theft", "Whoever takes movable property dishonestly."),
    ("IPC:302", "IPC", "302", 30_200_000, "Punishment for murder", "Whoever commits murder shall be punished."),
    ("IPC:377", "IPC", "377", 37_700_000, "Unnatural offences", "Whoever voluntarily has intercourse."),
]
JUDGMENTS = {
    "J1": "The appellant committed murder with a knife and was convicted under Section 302 IPC.",
    "J2": "The dying declaration proved the murder and the sentence under Section 302 IPC stands.",
    "J3": "Dishonest taking of movable property from the shop is theft.",
    "J4": "Anticipatory bail was refused by the High Court in the cheating case.",
}


@pytest.fixture
def corpus(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Index]:
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(db, "_local", threading.local())
    monkeypatch.setattr(api, "_state", {})
    monkeypatch.setattr(api, "_hits", {})
    con = db.connect()
    con.executescript(mapping.SCHEMA + judgments.SCHEMA)
    con.executemany(
        "INSERT INTO acts VALUES (?, ?, '', ?, ?, NULL, '')",
        [("BNS", "Bharatiya Nyaya Sanhita", "2024-07-01", None), ("IPC", "Penal Code", "1862-01-01", "2024-06-30")],
    )
    for pid, act, number, key, heading, text in PROVISIONS:
        con.execute(
            "INSERT INTO provisions VALUES (?,?,?,?,?,'I','Chapter','',?,'in_force','','[]',NULL,1)",
            (pid, act, number, key, heading, text),
        )
        con.execute(
            "INSERT INTO provision_parts VALUES (?,?,0,'body','',?,'in_force','[]','[]','[]')", (f"{pid}:b", pid, text)
        )
    con.executemany(
        "INSERT INTO section_map VALUES (?,?,?,0,'',1,1,NULL,'[]')",
        [("BNS:103", "IPC:302", "equivalent"), (None, "IPC:377", "omitted")],
    )
    for jid, text in JUDGMENTS.items():
        con.execute(
            "INSERT INTO judgments VALUES (?,?,'2015-01-01','[2015] 1 S.C.R. 1','Supreme Court',2,0,'','x','')",
            (jid, f"{jid} VERSUS STATE"),
        )
        con.executemany(
            "INSERT INTO judgment_chunks VALUES (?,?,?,?,NULL,NULL,?)",
            [(f"{jid}#0", jid, 0, "headnote", text), (f"{jid}#1", jid, 1, "judgment", f"We agree. {text}")],
        )
        if "302" in text:
            con.executemany(
                "INSERT INTO citations VALUES (?,?,'IPC','302','','IPC:302',1,'Section 302 IPC')",
                [(jid, f"{jid}#0"), (jid, f"{jid}#1")],
            )
    index.build_units(con)
    index.build_bm25(con)
    yield Index()


@pytest.fixture
def client(corpus: Index, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    api._state["pipeline"] = Pipeline(corpus)
    return TestClient(api.app)


def test_a_new_number_finds_judgments_citing_only_the_old_one(corpus: Index) -> None:
    hits = corpus.search(Query("murder under BNS 103"))
    assert {corpus.ref[h.ord] for h in hits if "cited" in h.by} == {"J1", "J2"}


def test_a_named_section_and_the_law_in_force_on_the_date(corpus: Index) -> None:
    def refs(day: date) -> set[str]:
        return {corpus.ref[h.ord] for h in corpus.search(Query("BNS 103", kind="statute", as_of=day))}

    assert "BNS:103" in refs(date(2025, 1, 1)) and not any(r.startswith("IPC") for r in refs(date(2025, 1, 1)))
    assert "IPC:302" in refs(date(2020, 1, 1)) and not any(r.startswith("BNS") for r in refs(date(2020, 1, 1)))


def test_verifier_drops_a_section_the_new_code_left_out(corpus: Index) -> None:
    def problems(text: str, day: date = date(2026, 1, 1)) -> list[str]:
        return [why for _, why in check({"points": [{"text": text, "cites": ["S1"]}]}, {"S1"}, corpus.con, day).dropped]

    assert problems("BNS 103 (old IPC 302) punishes murder.") == []
    assert problems("IPC 377 punishes this.") == ["IPC:377 was not in force on 2026-01-01"]
    assert problems("IPC 377 punishes this.", date(2010, 1, 1)) == []
    assert problems("BNS 600 punishes this.") == ["BNS:600 does not exist"]


def test_both_follow_up_searches_reach_the_answer(corpus: Index, monkeypatch: pytest.MonkeyPatch) -> None:
    plan = {"searches": [{"query": "first", "kind": "judgment"}, {"query": "second", "kind": "judgment"}]}
    monkeypatch.setattr(llm, "json_call", lambda *a, **k: plan)
    monkeypatch.setattr(rerank, "texts", lambda ix, hits: ["" for _ in hits])
    found = {"first": range(100, 110), "second": range(200, 210)}
    skipped: dict[str, set[int]] = {}

    def first_pass(text: str, *_: Any, skip: set[int], **__: Any) -> list[Hit]:
        skipped[text] = skip
        return [Hit(o, 0.0) for o in found[text]]

    p = Pipeline(corpus)
    monkeypatch.setattr(p, "first_pass", first_pass)
    _, pool = p._follow_up("q", [], [Hit(o, 0.0) for o in range(12)], date.today(), Trace())
    assert [h.ord for h in pool[: p.top_judgments]] == [0, 1, 2, 3, 4, 5, 100, 200, 101, 201, 102, 202]
    assert {100, 105} <= skipped["second"]


def test_judgment_page_marks_references_with_todays_number(client: TestClient) -> None:
    j = client.get("/v1/judgments/J1").json()
    assert [p["refs"] for p in j["passages"]] == [
        [{"raw": "Section 302 IPC", "id": "IPC:302", "other": ["BNS:103"]}]
    ] * 2
    assert j["related"][0]["id"] == "J2"


def test_section_page_and_judgment_search_agree(client: TestClient) -> None:
    page = client.get("/v1/provisions/bns/103").json()
    found = client.get("/v1/judgments", params={"q": "BNS 103"}).json()
    assert {j["id"] for j in page["precedent"]} == {j["id"] for j in found["items"]} == {"J1", "J2"}
    assert client.get("/v1/judgments", params={"q": "anticipatory bail"}).json()["items"][0]["id"] == "J4"


def test_a_made_up_judgment_costs_nothing(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(llm, "json_call", lambda *a, **k: pytest.fail("the model was called"))
    assert client.get("/v1/judgments/nope/brief").status_code == 404
    assert client.post("/v1/judgments/nope/ask", json={"question": "What was held?"}).status_code == 404


def test_rate_limit_ignores_refused_requests(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    now = [1000.0]
    monkeypatch.setattr(api.time, "time", lambda: now[0])
    monkeypatch.setattr(library, "ask", lambda *a: {})

    def ask() -> int:
        return client.post("/v1/judgments/J1/ask", json={"question": "What was held?"}).status_code

    assert [ask() for _ in range(8)] == [200] * 6 + [429] * 2
    now[0] += 61
    assert ask() == 200
