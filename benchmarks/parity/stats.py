"""Inclusive quartiles; incomplete cells are explicitly insufficient."""
from __future__ import annotations

import statistics


def describe(values: list[float]) -> dict:
    if len(values) < 5:
        return {'n': len(values), 'status': 'insufficient', 'median': None, 'iqr': None}
    q = statistics.quantiles(values, n=4, method='inclusive')
    return {'n': len(values), 'status': 'measured', 'median': statistics.median(values),
            'iqr': q[2] - q[0]}


def financial_conclusion(external_source: bool, coverage: float, observable: bool,
                         discrepancy: float | None) -> str:
    if not external_source or not 0.95 <= coverage <= 1 or not observable:
        return 'non-concluant'
    if discrepancy is None or not 0 <= discrepancy <= 0.10:
        return 'non-concluant'
    return 'source-externe-a-verifier'
