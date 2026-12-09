"""Definitions for candidate senses from a reasoning model that reads a pair of usages of a word.

The model takes two usages of the same word (the same sense or different ones) and returns a
definition for each, plus whether it judges them the same sense. In the pipeline (`shiftnet define`,
after `bulk import`), each pending candidate sends its two most typical usages, which should share a
sense; the first definition becomes the candidate's proposed gloss, shown in review and pre-filled
when the candidate is promoted to a new sense.

The model itself is not wired in yet: `StubDefiner` returns no definitions. To plug one in, write a
factory returning an object with `name` and `define(pairs)` and run
`shiftnet define --definer my_package.my_module:make_definer`.
"""

from __future__ import annotations

import importlib
import logging
import sqlite3
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import Protocol

from .. import db

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Usage:
    """One usage: a sentence and the character span of the target word in it."""

    context: str
    start: int
    end: int

    @property
    def target(self) -> str:
        return self.context[self.start : self.end]


@dataclass(frozen=True)
class UsagePair:
    """Two usages of a word, the same sense or different ones. pos is set when the candidate's
    usages were clustered per part of speech."""

    lemma: str
    pos: str | None
    a: Usage
    b: Usage


@dataclass(frozen=True)
class Definition:
    """What the model returns for a pair: a definition of the word as used in each usage, and
    whether the two usages share a sense (None when the model does not say)."""

    gloss_a: str
    gloss_b: str
    same_sense: bool | None = None


class Definer(Protocol):
    name: str

    def define(self, pairs: list[UsagePair]) -> list[Definition | None]:
        """One result per pair, in order; None when the model gives no definition for that pair."""
        ...


class StubDefiner:
    """Placeholder until the reasoning model is plugged in: defines nothing."""

    name = "stub"

    def define(self, pairs: list[UsagePair]) -> list[Definition | None]:
        return [None] * len(pairs)


def load_definer(spec: str = "stub") -> Definer:
    """"stub", or "<module>:<factory>" for a function returning a Definer."""
    if spec == "stub":
        return StubDefiner()
    module, _, factory = spec.partition(":")
    if not factory:
        raise ValueError(f"definer must be 'stub' or 'module:factory', not {spec!r}")
    return getattr(importlib.import_module(module), factory)()


def _pending(conn: sqlite3.Connection, lemma: str | None, limit: int | None, redo: bool) -> list[dict]:
    """Pending candidates still without a proposed gloss (all pending ones with redo), largest first."""
    return conn.execute(
        """select c.id, c.lemma, r.pos from sense_candidates c join discovery_runs r on r.id = c.run_id
           where c.status = 'pending' and (? or c.proposed_gloss is null)
             and (? is null or c.lemma_key = normalize_lemma(?))
           order by r.rowid, c.size desc limit ?""",
        (redo, lemma, lemma, -1 if limit is None else limit),
    ).fetchall()


def _pair(conn: sqlite3.Connection, c: dict) -> UsagePair | None:
    """The candidate's two most typical usages, or None if it has fewer than two stored."""
    us = conn.execute(
        """select context, target_start, target_end from corpus_usages
           where candidate_id = ? order by similarity desc nulls last limit 2""",
        (c["id"],),
    ).fetchall()
    if len(us) < 2:
        return None
    a, b = (Usage(u["context"], u["target_start"], u["target_end"]) for u in us)
    return UsagePair(c["lemma"], c["pos"], a, b)


def define_candidates(
    conn_factory: Callable[[bool], AbstractContextManager[sqlite3.Connection]],
    definer: Definer,
    lemma: str | None = None,
    limit: int | None = None,
    batch: int = 32,
    redo: bool = False,
) -> dict[str, int]:
    """Propose a gloss for each pending candidate, from its two most typical usages. Each batch is
    committed on its own, so a long run can be stopped and started again. Returns counts."""
    with conn_factory(False) as conn:
        todo = [(c["id"], p) for c in _pending(conn, lemma, limit, redo) if (p := _pair(conn, c)) is not None]
    stats = {"candidates": len(todo), "defined": 0, "no_definition": 0}
    for i in range(0, len(todo), batch):
        chunk = todo[i : i + batch]
        results = definer.define([p for _, p in chunk])
        if len(results) != len(chunk):
            raise ValueError(f"{definer.name} returned {len(results)} definitions for {len(chunk)} pairs")
        rows = [(d.gloss_a.strip(), definer.name, d.same_sense, cid) for (cid, _), d in zip(chunk, results) if d and d.gloss_a.strip()]
        stats["defined"] += len(rows)
        stats["no_definition"] += len(chunk) - len(rows)
        if rows:
            with conn_factory(True) as conn:
                conn.executemany(
                    """update sense_candidates set proposed_gloss = ?, gloss_model = ?, gloss_same_sense = ?,
                       gloss_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now') where id = ?""",
                    rows,
                )
        log.info("define: %d/%d candidates", min(i + batch, len(todo)), len(todo))
    return stats


def conn_factory(path=None) -> Callable[[bool], AbstractContextManager[sqlite3.Connection]]:
    return lambda write: db.transaction(path) if write else db.reader(path)
