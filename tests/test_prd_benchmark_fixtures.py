from __future__ import annotations

from evals.__main__ import _select_cases
from evals.cases import SEED_CASES
from evals.prd_cases import PRD_BENCHMARK_CASES


def test_eval_cli_keeps_prd_benchmarks_opt_in():
    default_names = {case.name for case in _select_cases(include_prd=False, prd_only=False)}
    with_prd_names = {case.name for case in _select_cases(include_prd=True, prd_only=False)}
    prd_only_names = {case.name for case in _select_cases(include_prd=False, prd_only=True)}

    assert default_names == {case.name for case in SEED_CASES}
    assert prd_only_names == {case.name for case in PRD_BENCHMARK_CASES}
    assert default_names < with_prd_names
