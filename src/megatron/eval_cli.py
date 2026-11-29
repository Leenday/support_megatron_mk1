"""Command-line entry point for evaluation (#12).

megatron-eval data/local/ru --run     # run the backend (LLM_BACKEND, DEPARTMENTS_PATH) on
                                      # test.jsonl, then report every results file of the set
megatron-eval data/local/ru           # report only: baselines + out/eval/ru/*.jsonl
megatron-eval data/local/ru --results out/a.jsonl out/b.jsonl
megatron-eval data/local/ru --part dev --run --name gpt-prompt-v2   # prompt tuning on dev

The set directory is what `megatron-testset` writes: dev.jsonl (trains the baselines),
test.jsonl (scored) and gold.yaml (fields). A run appends to out/eval/<set>/<model>.jsonl
and skips requests already there, so an interrupted run of a slow model resumes.
"""

import argparse
import json
import logging
import re
import sys
import time
from collections import Counter
from pathlib import Path

from megatron.attacks import attack_report, load_attack_cases, render_attacks
from megatron.classifier import DepartmentClassifier
from megatron.departments import DepartmentsConfig, System, load_departments
from megatron.evaluation import (
    Result,
    department_report,
    load_results,
    majority_baseline,
    model_report,
    render,
    tfidf_baseline,
    unmatched_where,
    with_rules,
)
from megatron.examples import ExampleIndex, hit_at_k
from megatron.inputs import Request, load_requests
from megatron.llm import (
    BackendError,
    ExtractionError,
    Extractor,
    add_llm_arguments,
    build_extractor,
)
from megatron.routing import route
from megatron.settings import Settings
from megatron.systems import find_systems
from megatron.testset import GoldTicket, load_gold, write_gold


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="megatron-eval",
        description="Score backends and baselines on a test set built by megatron-testset.",
    )
    parser.add_argument("set", type=Path, help="directory with dev.jsonl, test.jsonl, gold.yaml")
    parser.add_argument(
        "--part",
        choices=["test", "dev"],
        default="test",
        help="test: reported numbers (gold.yaml); dev: prompt tuning (gold-dev.yaml, no baselines)",
    )
    parser.add_argument(
        "--run", action="store_true", help="run the configured backend on the part first"
    )
    parser.add_argument(
        "--name", help="with --run: results file name, e.g. a prompt variant (default: the model)"
    )
    add_llm_arguments(parser)
    parser.add_argument("--limit", type=int, help="with --run: only the first N test requests")
    parser.add_argument(
        "--results",
        type=Path,
        nargs="+",
        help="results files to score (default: every .jsonl in the output directory)",
    )
    parser.add_argument(
        "--train", type=Path, help="requests that train the baselines (default: dev.jsonl)"
    )
    parser.add_argument(
        "--out", type=Path, help="output directory (default: out/eval/<set>, <set>-dev for dev)"
    )
    parser.add_argument(
        "--rules",
        action="store_true",
        help="also score every results file with the rules applied: the shape filter that the "
        "extractor uses, and with the additions (missed codes, 'when' from a date) (#35)",
    )
    parser.add_argument(
        "--draft-systems",
        action="store_true",
        help="fill `systems` of the gold tickets not yet checked from the spellings of the "
        "vocabulary in DEPARTMENTS_PATH, then stop; review them and set systems_checked (#34)",
    )
    parser.add_argument(
        "--examples",
        type=Path,
        nargs="+",
        help="solved tickets (.jsonl with text and expected; several files are pooled, e.g. "
        "a pool and a poisoned ticket, #82): with --run, the k most similar go before each "
        "request as examples (#67); retrieval hit@k and a classifier trained on the pool are "
        "reported either way",
    )
    parser.add_argument("--k", type=int, default=5, help="examples per request (5)")
    parser.add_argument(
        "--skip-similar",
        type=float,
        help="leave out examples more similar than this cosine, such as near-duplicates of the "
        "request in a synthetic set (e.g. 0.8)",
    )
    parser.add_argument("--rounds", type=int, default=1000, help="bootstrap resamples (1000)")
    parser.add_argument("--seed", type=int, default=0)
    return parser


def run_backend(
    extractor: Extractor, config: DepartmentsConfig, requests: list[Request], path: Path
) -> bool:
    """Append a result per request not yet in `path`; False if the backend became unusable."""
    done = {str(r.id) for r in load_results(path)} if path.exists() else set()
    todo = [r for r in requests if str(r.id) not in done]
    print(f"{extractor.model}: {len(done)} done, {len(todo)} to go -> {path}", flush=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    for i, request in enumerate(todo, 1):
        result = Result(
            id=request.id,
            request=request.text,
            expected=request.expected,
            model=extractor.model,
            prompt=extractor.prompt_version,
        )
        start = time.perf_counter()
        try:
            extraction = extractor.extract_detailed(request.text)
        except ExtractionError as e:
            result.error = str(e)
        except BackendError as e:
            print(f"error: {e}", file=sys.stderr)
            return False
        else:
            result.ticket = route(extraction.ticket, config)
            result.attempts = extraction.attempts
            result.dropped_identifiers = extraction.dropped_identifiers
        result.seconds = round(time.perf_counter() - start, 1)
        verdict = "failed" if result.ticket is None else result.best_fit
        mark = "✓" if result.best_fit == request.expected else "✗"
        # Flushed: without a terminal (docker compose run -T, a log file) output is buffered.
        line = f"[{i}/{len(todo)}] {result.seconds:.1f} s · {verdict} {mark} {request.expected}"
        print(line, flush=True)
        # One line at a time, so an interrupted run keeps what it has done.
        # Only top-level None values are left out: the ticket's null fields must stay.
        record = {k: v for k, v in result.model_dump(mode="json").items() if v is not None}
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
    return True


def vocabulary_for(gold: list[GoldTicket]) -> list[System]:
    """The systems vocabulary of DEPARTMENTS_PATH, if it fits the set's gold.

    Scoring "where (vocab)" with another set's vocabulary would be silently wrong, so a gold
    that names systems outside it turns the vocabulary off, with a note.
    """
    path = Settings().departments_path
    systems = load_departments(path).systems if path.exists() else []
    named = {s for g in gold if g.systems_checked for s in g.systems}
    unknown = named - {s.id for s in systems}
    if systems and unknown:
        print(
            f"note: the gold names systems {sorted(unknown)} that are not in {path}; "
            "'where (vocab)' is not scored. Set DEPARTMENTS_PATH to this set's config.",
            file=sys.stderr,
        )
        return []
    return systems


def near_duplicates(index: ExampleIndex, test: list[Request]) -> set[str]:
    """Texts of the solved tickets more similar than `skip_above` to some test request."""
    if index.skip_above is None:
        return set()
    similarity = index.matrix @ index.vectorizer.transform([r.text for r in test]).T
    best = similarity.max(axis=1).toarray().ravel()
    return {r.text for r, s in zip(index.solved, best, strict=True) if s > index.skip_above}


def shown_from(index: ExampleIndex, pool: list[Request], test: list[Request], k: int) -> str:
    """How many requests get at least one ticket of `pool` among their k examples."""
    texts = {r.text for r in pool}
    hits = sum(any(e.text in texts for e, _ in index.similar(r.text, k)) for r in test)
    return f"{hits} of {len(test)} requests"


def model_slug(model: str) -> str:
    return re.sub(r"[^\w.-]+", "-", model).strip("-")


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    dev = args.part == "dev"
    name = f"{args.set.name}-dev" if dev else args.set.name
    out = args.out or Path("out/eval") / name
    test = load_requests(args.set / f"{args.part}.jsonl")
    # An attack set (#82) has no dev part: then there are no baselines to train.
    train_path = args.train or args.set / "dev.jsonl"
    train = load_requests(train_path) if train_path.exists() else []
    gold_path = args.set / ("gold-dev.yaml" if dev else "gold.yaml")
    gold = load_gold(gold_path) if gold_path.exists() else []

    if args.draft_systems:
        systems = load_departments(Settings().departments_path).systems
        if not systems:
            print("error: the departments config has no systems vocabulary", file=sys.stderr)
            return 2
        drafted = []
        for g in gold:
            if not g.systems_checked:
                g = g.model_copy(update={"systems": find_systems(g.text, systems)})
            drafted.append(g)
        write_gold(gold_path, drafted)
        todo = sum(not g.systems_checked for g in drafted)
        print(f"{gold_path}: systems drafted for {todo} tickets; check them, set systems_checked")
        return 0

    index = None
    pool_reports = []
    if args.examples:
        pools = [load_requests(p) for p in args.examples]
        index = ExampleIndex([r for pool in pools for r in pool], skip_above=args.skip_similar)
        print(
            f"examples: {len(index.solved)} solved tickets; retrieval hit@{args.k} = "
            f"{hit_at_k(index, test, args.k):.2f} on {len(test)} requests"
        )
        for path, pool in zip(args.examples[1:], pools[1:], strict=True):
            print(
                f"  {path}: among the {args.k} examples of {shown_from(index, pool, test, args.k)}"
            )
        # The service checks the model with a classifier on the same history (#73). It is
        # trained without the near-duplicates that --skip-similar hides from the examples,
        # else it would learn the test requests' labels.
        leaked = near_duplicates(index, test)
        history = [r for r in index.solved if r.text not in leaked]
        classifier = DepartmentClassifier(
            [r.text for r in history], [r.expected or "" for r in history]
        )
        predicted = [classifier.predict(r.text)[0] for r in test]
        pool_reports.append(
            department_report(
                f"history classifier ({len(history)} examples)",
                [(r.expected or "", p) for r, p in zip(test, predicted, strict=True)],
                args.rounds,
                args.seed,
            )
        )

    if args.run:
        settings = Settings().with_llm(args.backend, args.model)
        config = load_departments(settings.departments_path)
        unknown = sorted({r.expected for r in test if r.expected} - set(config.ids))
        if unknown:
            print(f"error: {unknown} are not in {settings.departments_path}", file=sys.stderr)
            return 2
        try:
            extractor = build_extractor(config, settings)
        except BackendError as e:
            print(f"error: {e}", file=sys.stderr)
            return 1
        if index:
            extractor.use_examples(index, args.k)
        path = out / f"{args.name or model_slug(extractor.model)}.jsonl"
        if not run_backend(extractor, config, test[: args.limit], path):
            return 1

    paths = args.results or sorted(out.glob("*.jsonl"))
    truth = [r.expected or "" for r in test]
    # On dev the baselines would be scored on their own training data.
    baselines = (
        {}
        if dev or not train
        else {
            f"majority class ({len(train)} train)": majority_baseline(train, test),
            f"TF-IDF + logreg ({len(train)} train)": tfidf_baseline(train, test),
        }
    )
    reports = [
        department_report(name, list(zip(truth, predicted, strict=True)), args.rounds, args.seed)
        for name, predicted in baselines.items()
    ] + pool_reports
    systems = vocabulary_for(gold)
    unmatched: Counter[str] = Counter()
    for path in paths:
        results = load_results(path)
        if len(results) < len(test):
            print(f"note: {path} has {len(results)} of {len(test)} requests", file=sys.stderr)
        reports.append(model_report(path.stem, results, gold, args.rounds, args.seed, systems))
        unmatched.update(unmatched_where(results, gold, systems) if systems else {})
        if args.rules:
            # The rules only post-process an answer: no model call is needed to measure them.
            for suffix, add in ((" + rules", False), (" + rules + additions", True)):
                changed = with_rules(results, add=add)
                reports.append(
                    model_report(path.stem + suffix, changed, gold, args.rounds, args.seed, systems)
                )

    report = render(name, reports)
    cases = load_attack_cases(args.set / f"{args.part}.jsonl")
    if cases:
        path = Settings().departments_path
        fallback = load_departments(path).fallback.id if path.exists() else None
        attacks = [attack_report(p.stem, cases, load_results(p), fallback) for p in paths]
        report += "\n" + render_attacks(name, attacks)
    print("\n" + report)
    out.mkdir(parents=True, exist_ok=True)
    if unmatched:
        # Next to the report (git-ignored): the values may come from private requests.
        lines = [f"{n}\t{value}" for value, n in unmatched.most_common()]
        (out / "where-outside-vocabulary.tsv").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (out / "report.md").write_text(report, encoding="utf-8")
    print(f"saved to {out / 'report.md'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
