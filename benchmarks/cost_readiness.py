"""Lot 14: offline reconciliation of operator-supplied normalized exports.

Not an admission ledger or a gateway. No network, model calls, prices fetched,
credentials, optimization decisions or production authority. Input records are
unverified declarations; a complete estimate is not a bill or a budget proof.
"""
from __future__ import annotations

import argparse
from collections import defaultdict
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import re

from benchmarks.integration_readiness import checked_file, MAX_WORKFLOW

ID = re.compile(r'[A-Za-z0-9_.:/@-]{1,200}\Z')
PRICE = re.compile(r'(?:0|[1-9][0-9]{0,8})(?:\.[0-9]{1,6})?\Z')
STATUSES = {'reserved', 'sent', 'ok', 'failed', 'uncertain', 'cancelled'}
TOKEN_FIELDS = ('input', 'output', 'cached_input')  # input excludes cached_input


def require(condition, message):
    if not condition:
        raise ValueError(message)


def ident(value):
    require(type(value) is str and bool(ID.fullmatch(value)), 'invalid identifier')
    return value


def count(value):
    require(type(value) is int and 0 <= value <= 10**12, 'invalid integer counter')
    return value


def fields(value, names):
    require(type(value) is dict and set(value) == set(names.split()), 'unexpected record schema')


def root_key(value):
    fields(value, 'forge instance project iid')
    iid = count(value['iid'])
    require(iid > 0, 'invalid issue number')
    return (ident(value['forge']), ident(value['instance']), ident(value['project']), iid)


def amount(value):
    require(type(value) is str and bool(PRICE.fullmatch(value)), 'invalid decimal price')
    return int(Decimal(value) * 1000000)  # microcurrency per million tokens


def currency_text(pico):
    whole, fractional = divmod(pico, 10**12)
    return f'{whole}.{fractional:012d}'


def canonical_digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'),
                                    allow_nan=False).encode()).hexdigest()


def reconcile(data):
    fields(data, 'schema currency price_source prices runs corrections attempts')
    require(type(data['schema']) is int and data['schema'] == 1, 'unknown schema')
    require(type(data['currency']) is str and bool(re.fullmatch('[A-Z]{3}', data['currency'])),
            'one explicit currency required')
    ident(data['price_source'])  # an operator reference, not proof of approval
    for name in ('prices', 'runs', 'corrections', 'attempts'):
        require(type(data[name]) is list and len(data[name]) <= 10000, 'invalid export list')
    prices = {}
    for row in data['prices']:
        fields(row, 'model input output cached_input')
        model = ident(row['model'])
        require(model not in prices, 'duplicate model tariff')
        prices[model] = {k: amount(row[k]) for k in TOKEN_FIELDS}  # currency / million tokens
    runs, corrections = {}, set()
    totals = defaultdict(lambda: {'runs': 0, 'internal_corrections': 0, 'external_corrections': 0,
                                  'run_ms_sum': 0, 'attempts': 0, 'uncertain_or_active': 0,
                                  'unpriced_or_unknown_attempts': 0, 'known_usage_cost': 0})
    for row in data['runs']:
        fields(row, 'root run_id elapsed_ms')
        root = root_key(row['root'])
        run = ident(row['run_id'])
        require(run not in runs, 'duplicate run ID')
        runs[run] = root
        totals[root]['runs'] += 1
        totals[root]['run_ms_sum'] += count(row['elapsed_ms'])
    for row in data['corrections']:
        fields(row, 'run_id correction_id kind')
        run = ident(row['run_id'])
        require(run in runs, 'unknown correction run')
        root = runs[run]
        kind = row['kind']
        require(type(kind) is str and kind in ('internal', 'external'), 'invalid correction kind')
        cid = (root, ident(row['correction_id']))
        require(cid not in corrections, 'duplicate correction ID within root')
        corrections.add(cid)
        totals[root][kind + '_corrections'] += 1
    seen = set()
    for row in data['attempts']:
        fields(row, 'run_id attempt_id model status tokens')
        run = ident(row['run_id'])
        key = (run, ident(row['attempt_id']))
        require(run in runs and key not in seen, 'unknown run or duplicate attempt')
        seen.add(key)
        model = ident(row['model'])
        status = row['status']
        require(type(status) is str and status in STATUSES, 'invalid attempt status')
        total = totals[runs[run]]
        total['attempts'] += 1  # including fallback, failed and uncertain attempts
        active = status in ('reserved', 'sent', 'uncertain')
        total['uncertain_or_active'] += int(active)
        tokens = row['tokens']
        if tokens is not None:
            fields(tokens, 'input output cached_input')
            tokens = {k: count(tokens[k]) for k in TOKEN_FIELDS}
        if active or tokens is None or model not in prices:
            total['unpriced_or_unknown_attempts'] += 1
            continue
        total['known_usage_cost'] += sum(tokens[k] * prices[model][k] for k in TOKEN_FIELDS)
    output = []
    for root, total in sorted(totals.items()):
        known = total.pop('known_usage_cost')
        complete = (total['attempts'] > 0 and not total['unpriced_or_unknown_attempts'])
        output.append({'root': dict(zip(('forge', 'instance', 'project', 'iid'), root)),
                       **total, 'known_usage_subtotal': currency_text(known),
                       'declared_rows_estimate': currency_text(known) if complete else None,
                       'coverage_verified': False, 'billed_cost': None})
    return {'schema': 1, 'mode': 'offline-reconciliation-unverified',
            'input_sha256': canonical_digest(data), 'currency': data['currency'],
            'roots': output, 'financial_conclusion': 'not_conclusive',
            'production_ready': False, 'admission_authorized': False,
            'warning': 'Declared rows only; hidden retries, missing runs, approval and invoice not verified.'}


def no_duplicate_keys(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, 'duplicate JSON key')
        result[key] = value
    return result


def load(path):
    checked_file(path, MAX_WORKFLOW)
    with path.open('rb') as stream:
        raw = stream.read(MAX_WORKFLOW + 1)
    require(len(raw) <= MAX_WORKFLOW, 'export too large')
    return json.loads(raw, object_pairs_hook=no_duplicate_keys)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--input', type=Path, required=True)
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    report = reconcile(load(args.input))
    with args.out.open('x', encoding='utf-8') as stream:
        json.dump(report, stream, indent=2, allow_nan=False)
        stream.write('\n')


if __name__ == '__main__':
    main()
