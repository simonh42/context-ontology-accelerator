# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""``coa-gold-set``: Validate via Gold Set from the command line.

    coa-gold-set evaluate --ontology o.ttl --r2rml m.ttl --gold-set g.yaml --target t.yaml
    coa-gold-set validate --ontology o.ttl --r2rml m.ttl --gold-set g.yaml --target t.yaml --out runs/x

``evaluate`` answers every question once with the given ontology and prints the
verdicts (no agent). ``validate`` runs the full loop and writes the updated ontology.
``ablate`` answers the gold set with degraded copies of the ontology (bare, labels,
full) to show how much of the score the ontology itself earns. ``probe`` asks a model
to identify a database from its schema alone, to test whether an obfuscation leaks.
"""

from __future__ import annotations

import argparse
import contextlib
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
    va = sub.add_parser("validate", help="update the ontology until the gold set is answered correctly")
    _common(va)
    va.add_argument("--out", type=Path, default=None, help="run directory (default: runs/gold-set-<time>)")
    va.add_argument("--max-sessions", type=int, default=4)
    va.add_argument("--wave-size", type=int, default=5, help="hypotheses proposed and scored per wave (1-10)")
    va.add_argument("--timeout-minutes", type=float, default=60.0)
    va.add_argument("--idle-minutes", type=float, default=10.0)
    va.add_argument("--kiro-model", default=None, help="kiro-cli model for the agent that updates the ontology")
    va.add_argument("--docs", type=Path, default=None, help="reference documents the agent may read")
    va.add_argument(
        "--confirm", type=Path, default=None, help="confirm.yaml: also confirm the result in a scratch namespace"
    )
    ab = sub.add_parser("ablate", help="answer the gold set at each ontology level (bare, labels, full)")
    _common(ab)
    ab.add_argument("--levels", default="bare,labels,full", help="comma-separated; default: bare,labels,full")
    ab.add_argument("--out", type=Path, default=None, help="write the result as JSON here")
    pr = sub.add_parser("probe", help="ask a model to identify the database from its schema alone")
    pr.add_argument("--target", required=True, type=Path, help="target database YAML")
    pr.add_argument("--mapping", type=Path, default=None, help="secret mapping.json to score recovered names against")
    pr.add_argument(
        "--dataset-keyword",
        action="append",
        default=[],
        help="lower-case fragment of the true dataset's name (repeatable), e.g. nhanes",
    )
    pr.add_argument("--model", default=None, help="Bedrock model id (default: Claude Sonnet 5)")
    pr.add_argument("--sample-rows", type=int, default=5)
    pr.add_argument("--out", type=Path, default=None, help="write the reply and score as JSON here")
    co = sub.add_parser("confirm", help="accept the ontology into a scratch namespace and ask the deployment")
    co.add_argument("--ontology", required=True, type=Path)
    co.add_argument("--r2rml", required=True, type=Path)
    co.add_argument("--gold-set", required=True, type=Path)
    co.add_argument("--config", required=True, type=Path, help="confirm.yaml")
    co.add_argument("--out", type=Path, default=None, help="write the result as JSON here")
    parser.add_argument("-v", "--verbose", action="store_true", help="log at INFO to stderr")
    args = parser.parse_args(argv)
    configure_logs(verbose=args.verbose)

    if args.command == "probe":
        return _probe(args)

    gold = load_gold_set(args.gold_set)
    ontology = args.ontology.read_text(encoding="utf-8")
    r2rml = args.r2rml.read_text(encoding="utf-8")

    if args.command == "confirm":
        return _confirm(args.config, gold, ontology, r2rml, args.out)

    target = load_target(args.target)

    if args.command == "evaluate":
        evaluator = Evaluator(target, EmbeddingCache(args.cache), model_id=args.sql_model)
        with contextlib.redirect_stdout(sys.stderr):  # library metric lines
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

    if args.command == "ablate":
        return _ablate(args, gold, ontology, r2rml, target)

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
        docs_dir=args.docs,
        wave_size=args.wave_size,
    )
    result = harness.run()
    n_h = len(gold.holdout)
    print(
        f"train {len(result.before.train_passed)}->{len(result.after.train_passed)}/{result.n_train}, "
        f"holdout {len(result.before.holdout_passed)}->{len(result.after.holdout_passed)}/{n_h}. "
        f"Auto-modified ontology: {out / 'fixed'}; report: {out / 'report.md'}"
    )
    if args.confirm:
        fixed = out / "fixed"
        rc = _confirm(
            args.confirm,
            gold,
            (fixed / "ontology.ttl").read_text("utf-8"),
            (fixed / "r2rml.ttl").read_text("utf-8"),
            out / "confirmation.json",
        )
        return 0 if result.succeeded and rc == 0 else 1
    return 0 if result.succeeded else 1


def _ablate(args, gold, ontology: str, r2rml: str, target) -> int:  # noqa: ANN001
    """Answer the gold set at each ontology level and print the lift."""
    from .ablation import Level, degrade, parse_levels

    try:
        levels = parse_levels(args.levels)
    except ValueError as e:
        print(e, file=sys.stderr)
        return 2
    evaluator = Evaluator(target, EmbeddingCache(args.cache), model_id=args.sql_model)
    train = {q.id for q in gold.train}
    holdout = {q.id for q in gold.holdout}
    rows: dict[str, dict] = {}
    for level in levels:
        with contextlib.redirect_stdout(sys.stderr):
            evaluation = evaluator.evaluate(degrade(ontology, r2rml, level), r2rml, gold.questions)
        if evaluation.parse_error:
            print(f"{level.value}: rejected: {evaluation.parse_error}", file=sys.stderr)
            return 1
        passed = set(evaluation.passed)
        rows[level.value] = {
            "train": len(passed & train),
            "holdout": len(passed & holdout),
            "passed": sorted(passed),
            "evaluation": evaluation.to_dict(),
        }
        print(
            f"{level.value:7} train {len(passed & train)}/{len(train)}  holdout {len(passed & holdout)}/{len(holdout)}",
            flush=True,
        )
    if Level.bare.value in rows and Level.full.value in rows:
        total = len(train) + len(holdout)
        bare = rows["bare"]["train"] + rows["bare"]["holdout"]
        full = rows["full"]["train"] + rows["full"]["holdout"]
        print(f"lift of the full ontology over bare: {full - bare:+d} of {total} questions")
    if args.out:
        args.out.write_text(
            json.dumps({"n_train": len(train), "n_holdout": len(holdout), "levels": rows}, indent=2, default=str),
            encoding="utf-8",
        )
    return 0


def _probe(args) -> int:  # noqa: ANN001
    """Run the memorization probe and print how much of the original naming came back."""
    from .probe import DEFAULT_MODEL, ask_model, read_tables, render_schema, score_probe

    target = load_target(args.target)
    views = read_tables(target, args.sample_rows)
    reply, raw = ask_model(render_schema(views), model_id=args.model or DEFAULT_MODEL, region=target.region)
    print(f"recognized dataset: {reply.get('recognized_dataset')} (confidence {reply.get('confidence')})")
    print(f"evidence: {reply.get('evidence')}")
    result: dict = {"reply": reply, "raw": raw}
    if args.mapping:
        mapping = json.loads(args.mapping.read_text(encoding="utf-8"))
        scored = score_probe(reply, mapping, [k.lower() for k in args.dataset_keyword])
        result["score"] = scored.to_dict()
        print(
            f"dataset named: {scored.dataset_named}; tables recovered {scored.tables_recovered}/{scored.tables_total}; "
            f"columns recovered {scored.columns_recovered}/{scored.columns_total} ({scored.column_rate:.0%})"
        )
    if args.out:
        args.out.write_text(json.dumps(result, indent=2, default=str), encoding="utf-8")
    return 0


def _confirm(config: Path, gold, ontology: str, r2rml: str, out: Path | None) -> int:  # noqa: ANN001
    """Run the scratch-namespace confirmation; 0 when every train question passes."""
    from .confirm import Confirmation, load_confirm_settings

    result = Confirmation(load_confirm_settings(config), gold, ontology, r2rml).run()
    if out:
        out.write_text(json.dumps(result.to_dict(), indent=2, default=str), encoding="utf-8")
    train = {q.id for q in gold.train}
    holdout = {q.id for q in gold.holdout}
    passed = set(result.passed)
    print(
        f"confirmation: train {len(passed & train)}/{len(train)}, holdout {len(passed & holdout)}/{len(holdout)}"
        + (f"; error: {result.error}" if result.error else "")
    )
    return 0 if not result.error and train <= passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
