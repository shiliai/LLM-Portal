from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import threading

import pytest

import billing_ledger as billing


@pytest.fixture
def ledger(tmp_path):
    return billing.Ledger(tmp_path / 'ledger.db')


def stamp(year, month, day, hour=0, minute=0):
    return int(datetime(year, month, day, hour, minute, tzinfo=timezone(timedelta(hours=8))).timestamp())


def configure(ledger, amount=100, cycle='none', time='00:00', day=1):
    return ledger.configure('account', amount, cycle, time, day, 'admin')


def reserve(ledger, amount=40, account='account'):
    return ledger.reserve(account, 'openai', 'model-1', 'chat', amount, {'input': 123, 'currency': 'USD'})


def test_fixed_point_reservation_settlement_and_idempotence(ledger):
    assert configure(ledger)['available'] == 100
    rid = reserve(ledger, 60)
    assert isinstance(rid, str) and rid
    assert ledger.summary('account')['reserved'] == 60
    with pytest.raises(ValueError): reserve(ledger, 41)
    usage = {'input': 20, 'output': 5, 'cache_read': 4, 'cache_write': 1}
    assert ledger.finish(rid, 'settled', 45, usage) == 'settled'
    assert ledger.finish(rid, 'settled', 45, usage) == 'settled'
    assert ledger.summary('account') == {'limit': 100, 'spent': 45, 'reserved': 0, 'frozen': 0,
                                         'available': 55, 'cycle': 'none', 'time': '00:00', 'day': 1, 'next_reset': None}
    row = ledger.records()[0]
    assert row == {'id': rid, 'account_id': 'account', 'provider': 'openai', 'model': 'model-1', 'protocol': 'chat',
                   'amount': 45, 'reserved': 60, 'status': 'settled', 'created_at': row['created_at'],
                   'usage': usage, 'price': {'input': 123, 'currency': 'USD'}, 'reason': ''}
    assert isinstance(row['created_at'], int)
    with pytest.raises(ValueError): ledger.finish(rid, 'settled', 46, usage)
    with pytest.raises(ValueError): ledger.finish(rid, 'released')
    assert [a['action'] for a in ledger.audit()] == ['configure', 'reserve', 'settled']


def test_cloud_ledger_overage_freezes_and_admin_resolution_is_idempotent(ledger):
    configure(ledger)
    rid = reserve(ledger, 30)
    usage = {'input': 2, 'output': 3}
    assert ledger.finish(rid, 'settled', 40, usage, 'overrun') == 'frozen'
    assert ledger.finish(rid, 'settled', 40, usage, 'overrun') == 'frozen'
    state = ledger.summary('account')
    assert (state['spent'], state['reserved'], state['frozen'], state['available']) == (0, 0, 30, 70)
    row = ledger.records()[0]
    assert row['amount'] == 0 and row['reserved'] == 30 and row['status'] == 'frozen'
    assert row['usage'] == {'input': 2, 'output': 3, 'cache_read': 0, 'cache_write': 0}
    assert ledger.resolve(rid, 40, 'operator', 'receipt reviewed') == 'settled'
    assert ledger.resolve(rid, 40, 'operator', 'receipt reviewed') == 'settled'
    with pytest.raises(ValueError): ledger.resolve(rid, 41, 'operator', 'receipt reviewed')
    assert ledger.finish(rid, 'settled', 40, usage, 'overrun') == 'settled'
    assert ledger.summary('account')['spent'] == 40
    assert ledger.records()[0]['reason'] == 'receipt reviewed'
    assert ledger.audit()[-1]['actor'] == 'operator' and ledger.audit()[-1]['action'] == 'resolve'
    rid2 = reserve(ledger, 20)
    assert ledger.finish(rid2, 'frozen', reason='uncertain') == 'frozen'
    assert ledger.resolve(rid2, 0, 'operator', 'no bill') == 'released'
    assert ledger.resolve(rid2, 0, 'operator', 'no bill') == 'released'
    assert ledger.summary('account')['available'] == 60
    with pytest.raises(ValueError): ledger.resolve(rid, 40, 'other', 'receipt reviewed')
    rid3 = reserve(ledger, 10)
    assert ledger.finish(rid3, 'released') == 'released'
    with pytest.raises(ValueError): ledger.resolve(rid3, 0, 'operator', 'no bill')


def test_cloud_ledger_concurrent_reservations_are_atomic(tmp_path):
    path = tmp_path / 'ledger.db'
    first, second = billing.Ledger(path), billing.Ledger(path)
    configure(first, 100)
    gate = threading.Barrier(30)
    def worker(index):
        gate.wait()
        try:
            return reserve(first if index % 2 else second, 7)
        except ValueError:
            return None
    with ThreadPoolExecutor(max_workers=30) as pool:
        ids = list(pool.map(worker, range(30)))
    accepted = [ident for ident in ids if ident]
    assert len(accepted) == 14 and len(set(accepted)) == 14
    assert first.summary('account')['reserved'] == 98
    assert second.summary('account')['available'] == 2


def test_cloud_ledger_concurrent_finish_is_idempotent(ledger):
    configure(ledger, 100)
    rid = reserve(ledger, 50)
    gate = threading.Barrier(12)
    def finish(_):
        gate.wait()
        return ledger.finish(rid, 'settled', 40, {'input': 20})
    with ThreadPoolExecutor(max_workers=12) as pool:
        assert list(pool.map(finish, range(12))) == ['settled'] * 12
    assert ledger.summary('account')['spent'] == 40
    assert sum(a['action'] == 'settled' for a in ledger.audit()) == 1


def test_cloud_ledger_month_end_rollover_and_pending_old_period(ledger, monkeypatch):
    now = [stamp(2027, 1, 30, 12)]
    monkeypatch.setattr(billing, '_now', lambda: now[0])
    configure(ledger, 100, 'monthly', '09:30', 31)
    assert ledger.summary('account')['next_reset'] == stamp(2027, 1, 31, 9, 30)
    old = reserve(ledger, 60)
    now[0] = stamp(2027, 1, 31, 9, 30)
    state = ledger.summary('account')
    assert state['next_reset'] == stamp(2027, 2, 28, 9, 30)
    assert state['available'] == 100 and state['reserved'] == 0
    assert ledger.finish(old, 'settled', 50) == 'settled'
    assert ledger.summary('account')['spent'] == 0
    assert ledger.records()[0]['amount'] == 50
    now[0] = stamp(2027, 2, 28, 9, 30)
    assert ledger.summary('account')['next_reset'] == stamp(2027, 3, 31, 9, 30)
    assert [a['action'] for a in ledger.audit()].count('rollover') == 2
    now[0] = stamp(2028, 2, 27, 12)
    assert ledger.summary('account')['next_reset'] == stamp(2028, 2, 29, 9, 30)


def test_cloud_ledger_weekly_daily_and_configure_preserve_consumption(ledger, monkeypatch):
    now = [stamp(2026, 12, 16, 10)]  # Wednesday Beijing
    monkeypatch.setattr(billing, '_now', lambda: now[0])
    configure(ledger, 100, 'weekly', '09:30', 3)
    assert ledger.summary('account')['next_reset'] == stamp(2026, 12, 23, 9, 30)
    rid = reserve(ledger, 20)
    ledger.finish(rid, 'settled', 15)
    rid2 = reserve(ledger, 50)
    updated = ledger.configure('account', 30, 'daily', '11:00', 1, 'operator')
    assert (updated['spent'], updated['reserved'], updated['available']) == (15, 50, -35)
    assert updated['next_reset'] == stamp(2026, 12, 16, 11)
    with pytest.raises(ValueError): reserve(ledger, 0)
    state = ledger.reset('account', 'operator')
    assert (state['spent'], state['reserved'], state['available']) == (0, 0, 30)
    assert ledger.finish(rid2, 'settled', 40) == 'settled'
    assert ledger.summary('account')['spent'] == 0
    assert ledger.audit()[-2]['action'] == 'reset'
    now[0] = stamp(2026, 12, 16, 11)
    assert ledger.summary('account')['next_reset'] == stamp(2026, 12, 17, 11)


def test_cloud_ledger_reopens_with_unfinished_requests_and_validates_input(tmp_path):
    path = tmp_path / 'ledger.db'
    ledger = billing.Ledger(path)
    configure(ledger, 100)
    pending = reserve(ledger, 30)
    ledger = billing.Ledger(path)
    assert ledger.summary('account')['reserved'] == 30
    assert ledger.finish(pending, 'frozen', reason='restart') == 'frozen'
    assert ledger.resolve(pending, 0, 'operator', 'cancelled') == 'released'
    for amount in (-1, 1.2, True, 2**63):
        with pytest.raises(ValueError): reserve(ledger, amount)
    with pytest.raises(ValueError): ledger.configure('x', 1, 'weekly', '12:00', 8, 'admin')
    with pytest.raises(ValueError): ledger.configure('x', 1, 'monthly', '24:00', 31, 'admin')
    with pytest.raises(ValueError): ledger.configure('x', 1, 'monthly', '09:00', 32, 'admin')
    with pytest.raises(ValueError): reserve(ledger, 1, account='missing')
    with pytest.raises(ValueError): ledger.finish('missing', 'released')
    with pytest.raises(ValueError): ledger.reserve('account', 'openai', 'model', 'chat', 1, {'price': float('nan')})
    rid = reserve(ledger, 1)
    with pytest.raises(ValueError): ledger.finish(rid, 'settled', 1, {'input': 1.5})
    with pytest.raises(ValueError): ledger.finish(rid, 'released', 1)
    assert ledger.finish(rid, 'released') == 'released'
