"""The definition stage: a model reads pairs of usages and proposes glosses for candidates."""

import pytest
from starlette.testclient import TestClient

from shiftnet_backend.api import create_app
from shiftnet_backend.discovery.define import (
    Definition, StubDefiner, UsagePair, conn_factory, define_candidates, load_definer,
)

from .test_discovery import run  # noqa: F401  (fixture: a discovery run for "cloud", two pending candidates)


class EchoDefiner:
    """Stands in for the reasoning model: defines the word by its first usage's target, skips pairs
    whose first usage mentions rain."""

    name = "echo-test"

    def __init__(self):
        self.seen: list[UsagePair] = []

    def define(self, pairs):
        self.seen.extend(pairs)
        return [None if "rain" in p.a.context else Definition(f"{p.lemma}: as in “{p.a.target}”", "-", same_sense=True)
                for p in pairs]


def test_stub_defines_nothing(db_path, run):
    assert isinstance(load_definer("stub"), StubDefiner)
    stats = define_candidates(conn_factory(db_path), load_definer("stub"))
    assert stats == {"candidates": 2, "defined": 0, "no_definition": 2}


def test_definitions_are_stored_and_shown(db_path, run, conn):
    d = EchoDefiner()
    stats = define_candidates(conn_factory(db_path), d, batch=1)
    assert stats["candidates"] == 2 and stats["defined"] == 1 and stats["no_definition"] == 1
    assert all(p.lemma == "cloud" and p.a.target.lower().startswith("cloud") for p in d.seen)
    row = conn.execute("select proposed_gloss, gloss_model, gloss_same_sense from sense_candidates where proposed_gloss is not null").fetchone()
    assert row["gloss_model"] == "echo-test" and row["gloss_same_sense"] == 1 and row["proposed_gloss"].startswith("cloud: as in")
    # Only candidates still without a gloss are sent again, unless redo.
    assert define_candidates(conn_factory(db_path), EchoDefiner())["candidates"] == 1
    assert define_candidates(conn_factory(db_path), EchoDefiner(), redo=True)["candidates"] == 2

    cands = TestClient(create_app()).get("/api/discovery/word/cloud").json()["candidates"]
    assert sum(c["proposed_gloss"] is not None for c in cands) == 1


def test_bad_definer_spec():
    with pytest.raises(ValueError, match="module:factory"):
        load_definer("nonsense")
