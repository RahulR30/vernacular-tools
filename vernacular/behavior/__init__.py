"""Behavior diff: don't summarize the change, run it.

Replay base vs head over a corpus, diff outputs, flag what needs a human.
"""
from vernacular.behavior.core import BehaviorDiff, Row, Side, behavior_diff
from vernacular.behavior.corpus import CorpusItem, load_corpus, synthetic_orders
from vernacular.behavior.report import render_json, render_markdown

__all__ = ["BehaviorDiff", "Row", "Side", "behavior_diff", "CorpusItem",
           "load_corpus", "synthetic_orders", "render_json", "render_markdown"]
