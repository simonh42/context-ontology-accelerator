# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""``coa-gold-set``: Validate via Gold Set from the command line.

    coa-gold-set evaluate --ontology o.ttl --r2rml m.ttl --gold-set g.yaml --target t.yaml
    coa-gold-set validate --ontology o.ttl --r2rml m.ttl --gold-set g.yaml --target t.yaml --out runs/x

``evaluate`` answers every question once with the given ontology and prints the
verdicts (no agent). ``validate`` runs the full loop and writes the fixed ontology.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from .evaluator import Evaluator
from .executors import load_target
from .gold_set import load_gold_set
from .logs import configure as configure_logs
from .sandbox import EmbeddingCache

DEFAULT_CACHE = Path.home() / ".cache" / "coa-gold-set" / "embeddings.jsonl"


def _common(p: argparse.ArgumentParser) -> None:
    p.add_argument("--ontology", required=True, type=Path, help="the proposal's ontology Turtle")
    p.add_argument("--r2rml", required=True, type=Path, help="the proposal's R2RML Turtle")
    p.add_argument("--gold-set", required=True, type=Path, help="gold set YAML")
    p.add_argument("--target", required=True, type=Path, help="target database YAML")
    p.add_argument("--sql-model", default=None, help="Bedrock model for the SQL writer (default: serve's default)")
    p.add_argument("--cache", type=Path, default=DEFAULT_CACHE, help="embedding cache file")


def main(argv: list[str] | None = None) -> int:
    """Entry point."""
    parser = argparse.ArgumentParser(prog="coa-gold-set", description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    ev = sub.add_parser("evaluate", help="answer the gold set once and print verdicts")
    _common(ev)
    ev.add_argument("--json", action="store_true", help="print JSON instead of a table")
    va = sub.add_parser("validate", help="fix the ontology until the gold set is answered correctly")
    _common(va)
    va.add_argument("--out", type=Path, default=None, help="run directory (default: runs/gold-set-<time>)")
    va.add_argument("--max-sessions", type=int, default=4)
    va.add_argument("--timeout-minutes", type=float, default=60.0)
    va.add_argument("--idle-minutes", type=float, default=10.0)
    va.add_argument("--kiro-model", default=None, help="kiro-cli model for the fixing agent")
    parser.add_argument("-v", "--verbose", action="store_true", help="log at INFO to stderr")
    args = parser.parse_args(argv)
    configure_logs(verbose=args.verbose)

    gold = load_gold_set(args.gold_set)
    target = load_target(args.target)
    ontology = args.ontology.read_text(encoding="utf-8")
    r2rml = args.r2rml.read_text(encoding="utf-8")

    if args.command == "evaluate":
        evaluator = Evaluator(target, EmbeddingCache(args.cache), model_id=args.sql_model)
        evaluation = evaluator.evaluate(ontology, r2rml, gold.questions)
        if args.json:
            print(json.dumps(evaluation.to_dict(), indent=2, default=str))
        elif evaluation.parse_error:
            print(f"rejected: {evaluation.parse_error}")
        else:
            for r in evaluation.results:
                split = gold.by_id(r.qid).split.value
                print(f"{'PASS' if r.passed else 'FAIL'}  {r.qid:12} {split:8} {r.reason}")
            print(
                f"{len(evaluation.passed)}/{len(evaluation.results)} correct; "
                f"{evaluation.mapped_classes} mapped class(es)"
            )
        return 0 if not evaluation.parse_error else 1

    from .harness import Budget, Harness

    out = args.out or Path("runs") / f"gold-set-{time.strftime('%Y%m%d-%H%M%S')}"
    if out.exists() and any(out.iterdir()):
        print(f"{out} already exists and is not empty", file=sys.stderr)
        return 2
    harness = Harness(
        gold_set=gold,
        target=target,
        ontology_turtle=ontology,
        r2rml_turtle=r2rml,
        out_dir=out,
        budget=Budget(
            max_sessions=args.max_sessions,
            total_seconds=args.timeout_minutes * 60,
            idle_seconds=args.idle_minutes * 60,
        ),
        sql_model_id=args.sql_model,
        kiro_model=args.kiro_model,
        cache_path=args.cache,
    )
    result = harness.run()
    n_h = len(gold.holdout)
    print(
        f"train {len(result.before.train_passed)}->{len(result.after.train_passed)}/{result.n_train}, "
        f"holdout {len(result.before.holdout_passed)}->{len(result.after.holdout_passed)}/{n_h}. "
        f"Fixed ontology: {out / 'fixed'}; report: {out / 'report.md'}"
    )
    return 0 if result.succeeded else 1


if __name__ == "__main__":
    raise SystemExit(main())
