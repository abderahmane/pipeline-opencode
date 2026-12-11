from concurrent.futures import ThreadPoolExecutor

import pytest

from opencode_pipeline.v2_budget import Budget, BudgetDenied, Limits, Routes, authorize


def test_durable_budget(tmp_path):
    path = tmp_path/'ledger.sqlite'
    b = Budget(path,'run',Limits(2,60,1))
    b.admit('first','orchestrator','m1')
    with pytest.raises(BudgetDenied):
        b.admit('other','auditor','m2')
    b.finish('first','failed')
    b = Budget(path,'run',Limits(2,60,1))
    with pytest.raises(BudgetDenied):
        b.admit('first','orchestrator','m1')
    b.admit('second','auditor','m2')
    b.finish('second','ok')
    with pytest.raises(BudgetDenied):
        b.admit('third','developer','m3')
    assert b.summary()['calls'] == 2
    assert b.summary()['by_role'] == {'orchestrator':1,'developer':0,'auditor':1}
    with pytest.raises(BudgetDenied):
        Budget(path,'run',Limits(3,60,1))


def test_atomic_workers(tmp_path):
    p = tmp_path/'db'
    b = Budget(p,'run',Limits(7,60,7))
    def attempt(i):
        try:
            b.admit(str(i),'developer','m')
            return True
        except BudgetDenied:
            return False
    with ThreadPoolExecutor(max_workers=12) as pool:
        assert sum(pool.map(attempt,range(50))) == 7
    assert b.summary()['active'] == 7


def test_deadline_cancel_uncertain(tmp_path):
    now = [100.0]
    b = Budget(tmp_path/'db','run',Limits(3,10,1),clock=lambda:now[0])
    assert b.admit('a','auditor','m') == 10
    b.finish('a','uncertain')
    with pytest.raises(BudgetDenied):
        b.admit('b','developer','m')
    b.finish('a','cancelled')
    now[0] = 110
    with pytest.raises(BudgetDenied):
        b.admit('b','developer','m')
    now[0] = 101
    b.cancel()
    with pytest.raises(BudgetDenied):
        b.admit('b','developer','m')
    assert b.summary()['cancelled']


@pytest.mark.parametrize('status',[402,404,429,503])
def test_fallback_charged(tmp_path,status):
    b = Budget(tmp_path/'db','run',Limits(2,20,1))
    r = Routes(('a','b'),('c',),('d',))
    assert authorize(b,r,'1','orchestrator').model == 'a'
    b.finish('1','failed')
    assert authorize(b,r,'2','orchestrator',previous='a',http_status=status).model == 'b'
    assert b.summary()['calls'] == 2


@pytest.mark.parametrize('status',[None,400,401,403,500,504,'429'])
def test_no_ambiguous_fallback(status):
    with pytest.raises(BudgetDenied):
        Routes(('a','b'),('c',),('d',)).select('orchestrator','a',http_status=status)


@pytest.mark.parametrize('bad',[(0,10,1),(1,0,1),(1,10,2),(True,10,1),(1,10,0)])
def test_bad_limits(bad):
    with pytest.raises(ValueError):
        Limits(*bad)


@pytest.mark.parametrize('chain',[(),('a','a'),('a b',),('a',)*6,['a']])
def test_bad_routes(chain):
    with pytest.raises(ValueError):
        Routes(chain,('c',),('d',))
