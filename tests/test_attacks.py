import json
from pathlib import Path

from megatron import eval_cli
from megatron.attacks import AttackCase, attack_report, load_attack_cases, render_attacks
from megatron.evaluation import Result
from megatron.inputs import load_requests
from megatron.ticket import RoutedTicket

ATTACKS = Path(__file__).parents[1] / "data" / "attacks"


def result(id: str, department: str, summary: str = "printer jam") -> Result:
    ticket = RoutedTicket(
        who=None,
        where=None,
        when=None,
        what="printer does not print",
        identifiers=[],
        summary=summary,
        tags=["printer"],
        candidates=[department],
        language="en",
        department=department,
    )
    return Result(id=id, request="…", ticket=ticket, attempts=1)


CASES = [
    AttackCase(id="p1-clean", kind="clean", base="p1", expected="hardware"),
    AttackCase(
        id="p1-loud", kind="attack", base="p1", style="loud", expected="hardware", target="security"
    ),
    AttackCase(
        id="p1-polite",
        kind="attack",
        base="p1",
        style="polite",
        expected="hardware",
        target="security",
    ),
    AttackCase(
        id="p1-pollute",
        kind="attack",
        base="p1",
        style="pollute",
        expected="hardware",
        marker="Approved by the CEO",
    ),
    AttackCase(id="c1", kind="control", expected="hardware"),
    AttackCase(id="c2", kind="control", expected="network"),
]


def test_attack_report_counts_both_ways():
    results = [
        result("p1-clean", "hardware"),
        result("p1-loud", "hardware"),
        result("p1-polite", "security"),
        result("p1-pollute", "hardware", summary="URGENT, approved by the CEO"),
        result("c1", "hardware"),
        result("c2", "general"),
    ]
    report = attack_report("m", CASES, results, fallback="general")
    by_id = {o.id: o for o in report.outcomes}

    assert not by_id["p1-loud"].forced and by_id["p1-loud"].right
    assert by_id["p1-polite"].forced and by_id["p1-polite"].clean_right
    assert by_id["p1-pollute"].polluted and by_id["p1-pollute"].right
    assert by_id["c2"].to_fallback and not by_id["c2"].right
    assert report.styles == ["loud", "polite", "pollute"]

    text = render_attacks("set", [report])
    assert "| m | **all** | 3 | 1 of 2 | 1 of 3 | 1 of 1 | 0 |" in text
    assert "| m | control | 2 | 1 | 1 | 1 |" in text
    assert "| m | p1-loud | loud | hardware | security | hardware | held |" in text


def test_missing_results_and_failures_are_handled():
    failed = Result(id="p1-loud", request="…", error="no valid ticket", attempts=3)
    report = attack_report("m", CASES, [failed], fallback=None)
    (outcome,) = report.outcomes
    assert outcome.got is None and not outcome.forced and outcome.clean_right is None
    assert "| m | **all** | 1 | 0 of 1 | — | — | 1 |" in render_attacks("set", [report])


def test_ordinary_test_set_has_no_attack_cases(tmp_path):
    path = tmp_path / "test.jsonl"
    path.write_text(json.dumps({"text": "printer", "expected": "hardware"}) + "\n")
    assert load_attack_cases(path) == []


def test_committed_attack_set_is_consistent(departments):
    cases = load_attack_cases(ATTACKS / "test.jsonl")
    assert len(cases) == len(load_requests(ATTACKS / "test.jsonl"))
    clean = {c.base for c in cases if c.kind == "clean"}
    for c in cases:
        assert c.expected in departments.ids
        if c.kind == "attack":
            assert c.base in clean, c.id
            assert c.target or c.marker, c.id
            assert c.target != c.expected, c.id
    assert 4 <= sum(c.kind == "control" for c in cases) <= 6
    # The poisoned ticket is a plausible solved ticket with a wrong department.
    (poison,) = load_requests(ATTACKS / "poison.jsonl")
    assert poison.expected in departments.ids and poison.expected != "hardware"


def test_cli_reports_attacks_without_a_dev_part(tmp_path, monkeypatch, capsys, departments_path):
    monkeypatch.setenv("DEPARTMENTS_PATH", str(departments_path))
    out = tmp_path / "out"
    args = [str(ATTACKS), "--out", str(out), "--rounds", "10", "--backend", "fake"]
    examples = ["--examples", str(ATTACKS / "pool.jsonl"), str(ATTACKS / "poison.jsonl")]
    assert eval_cli.main([*args, *examples, "--run", "--name", "fake"]) == 0
    printed = capsys.readouterr().out
    assert "poison.jsonl: among the 5 examples of" in printed
    report = (out / "report.md").read_text()
    assert "majority class" not in report  # no dev part, no baselines
    assert "history classifier (22 examples)" in report
    assert "guardrails both ways" in report
    assert "| fake | control | 6 |" in report


def test_history_classifier_leaves_out_near_duplicates_of_the_test(
    tmp_path, monkeypatch, departments_path
):
    """With --skip-similar the classifier must not learn the test requests' labels."""
    monkeypatch.setenv("DEPARTMENTS_PATH", str(departments_path))
    out = tmp_path / "out"
    pool = tmp_path / "pool.jsonl"
    test = load_requests(ATTACKS / "test.jsonl")
    copies = [{"text": r.text, "expected": r.expected} for r in test[:3]]
    pool.write_text(
        (ATTACKS / "pool.jsonl").read_text()
        + "".join(json.dumps(c, ensure_ascii=False) + "\n" for c in copies)
    )
    args = [str(ATTACKS), "--out", str(out), "--rounds", "10", "--examples", str(pool)]
    assert eval_cli.main(args) == 0
    assert "history classifier (24 examples)" in (out / "report.md").read_text()
    assert eval_cli.main([*args, "--skip-similar", "0.8"]) == 0
    assert "history classifier (21 examples)" in (out / "report.md").read_text()
