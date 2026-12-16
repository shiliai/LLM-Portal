"""SQLite cloud-account spending ledger. Amounts are integer nanodollars.

Requests belong to the period in which they were reserved. Rollover and manual
reset do not move unresolved requests to a later period. Each operation opens a
short transaction so separate processes and threads share the same budget.
"""
from __future__ import annotations

import calendar
import json
import re
import sqlite3
import time as _clock
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

_BEIJING = timezone(timedelta(hours=8))
_MAX_INT = (1 << 63) - 1
_USAGE_FIELDS = ('input', 'output', 'cache_read', 'cache_write')


def _now() -> int:
    return int(_clock.time())


def _amount(value, field='amount'):
    if type(value) is not int or not 0 <= value <= _MAX_INT:
        raise ValueError(f'{field} must be a nonnegative integer nanodollar amount')
    return value


def _text(value, field, *, empty=False):
    if not isinstance(value, str) or (not empty and not value.strip()):
        raise ValueError(f'invalid {field}')
    return value


def _json(value):
    try:
        return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(',', ':'))
    except (ValueError, TypeError, OverflowError):
        raise ValueError('invalid JSON value') from None


def _usage(value):
    if value is None:
        return None
    if not isinstance(value, dict) or any(k not in _USAGE_FIELDS for k in value):
        raise ValueError('invalid usage')
    return {key: _amount(value.get(key, 0), key) for key in _USAGE_FIELDS}


def _schedule(cycle, at, day):
    if cycle not in ('none', 'daily', 'weekly', 'monthly'):
        raise ValueError('invalid cycle')
    if not isinstance(at, str) or not re.fullmatch(r'(?:[01][0-9]|2[0-3]):[0-5][0-9]', at):
        raise ValueError('invalid reset time')
    if type(day) is not int or not 1 <= day <= (7 if cycle == 'weekly' else 31):
        raise ValueError('invalid reset day')


def _next_reset(cycle, at, day, now):
    if cycle == 'none':
        return None
    local = datetime.fromtimestamp(now, _BEIJING)
    hour, minute = map(int, at.split(':'))
    if cycle == 'daily':
        candidate = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if candidate.timestamp() <= now:
            candidate += timedelta(days=1)
    elif cycle == 'weekly':
        candidate = (local + timedelta(days=(day - local.isoweekday()) % 7)).replace(hour=hour, minute=minute, second=0, microsecond=0)
        if candidate.timestamp() <= now:
            candidate += timedelta(days=7)
    else:
        year, month = local.year, local.month
        candidate = local.replace(day=min(day, calendar.monthrange(year, month)[1]), hour=hour, minute=minute, second=0, microsecond=0)
        if candidate.timestamp() <= now:
            year, month = (year + 1, 1) if month == 12 else (year, month + 1)
            candidate = candidate.replace(year=year, month=month, day=min(day, calendar.monthrange(year, month)[1]))
    return int(candidate.timestamp())


class Ledger:
    def __init__(self, path):
        self.path = str(Path(path))
        with self._tx() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS accounts (
                id TEXT PRIMARY KEY, budget INTEGER NOT NULL, cycle TEXT NOT NULL,
                reset_time TEXT NOT NULL, reset_day INTEGER NOT NULL,
                next_reset INTEGER, period TEXT NOT NULL)''')
            db.execute('''CREATE TABLE IF NOT EXISTS requests (
                id TEXT PRIMARY KEY, account_id TEXT NOT NULL REFERENCES accounts(id), period TEXT NOT NULL,
                provider TEXT NOT NULL, model TEXT NOT NULL, protocol TEXT NOT NULL,
                reserved INTEGER NOT NULL, amount INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL, created_at INTEGER NOT NULL, usage TEXT, price TEXT NOT NULL,
                reason TEXT NOT NULL DEFAULT '', intent TEXT, intent_amount INTEGER,
                intent_usage TEXT, resolution_amount INTEGER, resolution_actor TEXT, resolution_reason TEXT)''')
            db.execute('''CREATE INDEX IF NOT EXISTS request_account_period ON requests(account_id, period)''')
            db.execute('''CREATE TABLE IF NOT EXISTS audit_log (
                seq INTEGER PRIMARY KEY AUTOINCREMENT, created_at INTEGER NOT NULL, account_id TEXT NOT NULL,
                request_id TEXT, action TEXT NOT NULL, actor TEXT NOT NULL, detail TEXT NOT NULL)''')

    @contextmanager
    def _tx(self):
        db = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute('PRAGMA foreign_keys=ON')
            db.execute('BEGIN IMMEDIATE')
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    @staticmethod
    def _audit(db, account_id, request_id, action, actor, detail, now):
        db.execute('INSERT INTO audit_log(created_at,account_id,request_id,action,actor,detail) VALUES(?,?,?,?,?,?)',
                   (now, account_id, request_id, action, actor, _json(detail)))

    def _account(self, db, account_id, now):
        account = db.execute('SELECT * FROM accounts WHERE id=?', (account_id,)).fetchone()
        if account is None:
            raise ValueError('unknown account')
        if account['next_reset'] is not None and now >= account['next_reset']:
            period = uuid.uuid4().hex
            next_reset = _next_reset(account['cycle'], account['reset_time'], account['reset_day'], now)
            db.execute('UPDATE accounts SET period=?, next_reset=? WHERE id=?', (period, next_reset, account_id))
            self._audit(db, account_id, None, 'rollover', 'system', {'scheduled_at': account['next_reset']}, now)
            account = db.execute('SELECT * FROM accounts WHERE id=?', (account_id,)).fetchone()
        return account

    @staticmethod
    def _totals(db, account):
        spent = reserved = frozen = 0
        for row in db.execute('SELECT status,amount,reserved FROM requests WHERE account_id=? AND period=?', (account['id'], account['period'])):
            if row['status'] == 'settled': spent += row['amount']
            elif row['status'] == 'reserved': reserved += row['reserved']
            elif row['status'] == 'frozen': frozen += row['reserved']
        return {'limit': account['budget'], 'spent': spent, 'reserved': reserved, 'frozen': frozen,
                'available': account['budget'] - spent - reserved - frozen,
                'cycle': account['cycle'], 'time': account['reset_time'], 'day': account['reset_day'],
                'next_reset': account['next_reset']}

    def configure(self, account_id, limit, cycle, time, day, actor):
        _text(account_id, 'account_id'); _amount(limit, 'limit'); _schedule(cycle, time, day); _text(actor, 'actor')
        now = _now()
        with self._tx() as db:
            existing = db.execute('SELECT * FROM accounts WHERE id=?', (account_id,)).fetchone()
            if existing:
                self._account(db, account_id, now)
                db.execute('UPDATE accounts SET budget=?,cycle=?,reset_time=?,reset_day=?,next_reset=? WHERE id=?',
                           (limit, cycle, time, day, _next_reset(cycle, time, day, now), account_id))
            else:
                db.execute('INSERT INTO accounts VALUES (?,?,?,?,?,?,?)',
                           (account_id, limit, cycle, time, day, _next_reset(cycle, time, day, now), uuid.uuid4().hex))
            self._audit(db, account_id, None, 'configure', actor, {'limit': limit, 'cycle': cycle, 'time': time, 'day': day}, now)
            return self._totals(db, self._account(db, account_id, now))

    def recover(self):
        with self._tx() as db:
            stale = db.execute("SELECT id FROM requests WHERE status='reserved'").fetchall()
        for row in stale:
            self.finish(row['id'], 'frozen', reason='process_restart')

    def summary(self, account_id):
        _text(account_id, 'account_id')
        with self._tx() as db:
            if not db.execute('SELECT 1 FROM accounts WHERE id=?', (account_id,)).fetchone():
                return dict(limit=0, spent=0, reserved=0, frozen=0, available=0,
                            cycle='none', time='00:00', day=1, next_reset=None)
            return self._totals(db, self._account(db, account_id, _now()))

    def reset(self, account_id, actor):
        _text(account_id, 'account_id'); _text(actor, 'actor')
        now = _now()
        with self._tx() as db:
            account = self._account(db, account_id, now)
            db.execute('UPDATE accounts SET period=?,next_reset=? WHERE id=?',
                       (uuid.uuid4().hex, _next_reset(account['cycle'], account['reset_time'], account['reset_day'], now), account_id))
            self._audit(db, account_id, None, 'reset', actor, {}, now)
            return self._totals(db, self._account(db, account_id, now))

    def reserve(self, account_id, provider, model, protocol, amount, snapshot):
        for field, value in (('account_id', account_id), ('provider', provider), ('model', model), ('protocol', protocol)):
            _text(value, field)
        _amount(amount)
        if not isinstance(snapshot, dict):
            raise ValueError('invalid price snapshot')
        price = _json(snapshot)
        now = _now()
        with self._tx() as db:
            account = self._account(db, account_id, now)
            if amount > self._totals(db, account)['available']:
                raise ValueError('insufficient available budget')
            ident = uuid.uuid4().hex
            db.execute('''INSERT INTO requests(id,account_id,period,provider,model,protocol,reserved,status,created_at,price)
                          VALUES(?,?,?,?,?,?,?,'reserved',?,?)''',
                       (ident, account_id, account['period'], provider, model, protocol, amount, now, price))
            self._audit(db, account_id, ident, 'reserve', 'system', {'reserved': amount}, now)
            return ident

    def finish(self, rid, status, amount=0, usage=None, reason=''):
        _text(rid, 'request id'); _amount(amount); _text(reason, 'reason', empty=True)
        if status not in ('settled', 'released', 'frozen') or (status == 'released' and amount != 0):
            raise ValueError('invalid finish status or amount')
        packed_usage = _json(_usage(usage)) if usage is not None else None
        now = _now()
        with self._tx() as db:
            row = db.execute('SELECT * FROM requests WHERE id=?', (rid,)).fetchone()
            if row is None:
                raise ValueError('unknown request')
            if row['intent'] is not None:
                if (row['intent'], row['intent_amount'], row['intent_usage']) != (status, amount, packed_usage):
                    raise ValueError('request already finished with different result')
                return row['status']
            if row['status'] != 'reserved':
                raise ValueError('request is not reserved')
            actual_status = 'frozen' if status == 'settled' and amount > row['reserved'] else status
            final_amount = amount if actual_status == 'settled' else 0
            final_reason = reason or ('实际费用超过预留' if actual_status == 'frozen' and status == 'settled' else '')
            db.execute('''UPDATE requests SET status=?,amount=?,usage=?,reason=?,intent=?,intent_amount=?,intent_usage=? WHERE id=?''',
                       (actual_status, final_amount, packed_usage, final_reason, status, amount, packed_usage, rid))
            self._audit(db, row['account_id'], rid, actual_status, 'system', {'amount': amount, 'reason': final_reason}, now)
            return actual_status

    def resolve(self, rid, amount, actor, reason):
        _text(rid, 'request id'); _amount(amount); _text(actor, 'actor'); _text(reason, 'reason', empty=True)
        now = _now()
        with self._tx() as db:
            row = db.execute('SELECT * FROM requests WHERE id=?', (rid,)).fetchone()
            if row is None:
                raise ValueError('unknown request')
            if row['resolution_amount'] is not None:
                if (row['resolution_amount'], row['resolution_actor'], row['resolution_reason']) != (amount, actor, reason):
                    raise ValueError('request already resolved differently')
                return row['status']
            if row['status'] != 'frozen':
                raise ValueError('only frozen requests can be resolved')
            status = 'settled' if amount else 'released'
            db.execute('''UPDATE requests SET status=?,amount=?,reason=?,resolution_amount=?,resolution_actor=?,resolution_reason=? WHERE id=?''',
                       (status, amount, reason, amount, actor, reason, rid))
            self._audit(db, row['account_id'], rid, 'resolve', actor, {'amount': amount, 'reason': reason}, now)
            return status

    def records(self):
        with self._tx() as db:
            rows = db.execute('SELECT id,account_id,provider,model,protocol,amount,reserved,status,created_at,usage,price,reason FROM requests ORDER BY created_at,rowid').fetchall()
            return [{**dict(row), 'usage': json.loads(row['usage']) if row['usage'] is not None else None,
                     'price': json.loads(row['price'])} for row in rows]

    def audit(self):
        with self._tx() as db:
            rows = db.execute('SELECT seq,created_at,account_id,request_id,action,actor,detail FROM audit_log ORDER BY seq').fetchall()
            return [{**dict(row), 'detail': json.loads(row['detail'])} for row in rows]
