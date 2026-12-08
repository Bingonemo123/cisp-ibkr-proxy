import dataclasses
import datetime
import math

import ib_async as ia
import pytest

from cisp_ibkr_proxy import wire
from cisp_ibkr_proxy.config import Config, windows
from fake import details
from helpers import P5000, entry


def roundtrip(x):
    return wire.dec(wire.loads(wire.dumps({'a': wire.enc(x)}))['a'])


def test_orders_and_combos_survive_the_trip():
    c, o = entry(5000, 4990, 2, 3.5)
    c2, o2 = roundtrip([c, o])          # ib_async compares orders by identity, so compare their fields
    assert dataclasses.asdict(c2) == dataclasses.asdict(c) and dataclasses.asdict(o2) == dataclasses.asdict(o)
    assert type(c2.comboLegs[0]) is ia.ComboLeg


def test_subclasses_travel_as_their_accepted_base():
    lo = roundtrip(ia.LimitOrder('BUY', 1, -3.5, account='DU1'))
    assert type(lo) is ia.Order and (lo.orderType, lo.lmtPrice, lo.account) == ('LMT', -3.5, 'DU1')
    opt = roundtrip(ia.Option('SPX', '20261208', 5000, 'P', 'SMART', tradingClass='SPXW', conId=7))
    assert type(opt) is ia.Contract and (opt.secType, opt.conId, opt.strike) == ('OPT', 7, 5000)


def test_ibkr_reports_survive_the_trip():
    d = details(P5000)
    d.secIdList = [ia.TagValue('ISIN', 'X')]
    assert roundtrip(d) == d and type(roundtrip(d).secIdList[0]) is ia.TagValue
    e = ia.Execution(execId='1', time=datetime.datetime(2026, 12, 8, 18, 30, tzinfo=datetime.UTC), shares=2.0)
    assert roundtrip(e) == e
    cr = ia.CommissionReport(execId='1', commission=0.5, yield_=ia.util.UNSET_DOUBLE, realizedPNL=math.nan)
    back = roundtrip(cr)
    assert back.yield_ == ia.util.UNSET_DOUBLE and math.isnan(back.realizedPNL)
    assert roundtrip([math.inf, -math.inf]) == [math.inf, -math.inf]
    st = roundtrip(ia.OrderState(status='Submitted'))
    assert st == ia.OrderState(status='Submitted')


def test_unknown_types_are_refused_both_ways():
    with pytest.raises(TypeError):
        wire.enc(ia.Ticker())
    with pytest.raises(TypeError):
        wire.enc(object())
    with pytest.raises(ValueError, match='unknown type'):
        wire.dec({'__t': 'Ticker', 'f': {}})
    with pytest.raises(ValueError, match='unknown type'):
        wire.dec({'x': 1})


def test_unknown_fields_are_dropped():
    assert wire.dec({'__t': 'TagValue', 'f': {'tag': 'a', 'value': 'b', 'extra': 1}}) == ia.TagValue('a', 'b')


def test_messages_must_be_short_json_objects():
    with pytest.raises(ValueError, match='too long'):
        wire.loads(b'{"a":"' + b'x' * wire.MAX_LINE + b'"}')
    with pytest.raises(ValueError, match='not an object'):
        wire.loads(b'[1]')
    with pytest.raises(ValueError):
        wire.loads(b'not json')
    assert wire.dumps({'a': 1}) == b'{"a":1}\n'
    with pytest.raises(ValueError):
        wire.dumps({'a': math.nan})                     # raw NaN never goes out: enc wraps it


def test_ops_and_callbacks_hold_no_market_data():
    assert not any('Mkt' in op or 'Historical' in op or 'Tick' in op for op in wire.OPS)
    assert not any('tick' in cb.lower() or 'bar' in cb.lower() for cb in wire.CALLBACKS)
    assert all(hasattr(ia.Client, op) for op in wire.OPS)
    assert all(hasattr(ia.Wrapper, cb) for cb in wire.CALLBACKS)


ENV = dict(ACCOUNT='DU1234567', CLIENT_ID='45', MAX_CONTRACTS='5')


def test_config_defaults():
    cfg = Config.from_env(ENV)
    assert (cfg.day_cap, cfg.loss_budget, cfg.ib_port, cfg.listen_port) == (0.15, None, 4004, 8443)
    assert cfg.windows == (tuple(windows('13:29:30-13:32:00'))[0], tuple(windows('13:59:30-14:02:00'))[0])


def test_config_loss_budget_needs_start_equity():
    with pytest.raises(ValueError, match='START_EQUITY'):
        Config.from_env({**ENV, 'LOSS_BUDGET': '5000'})
    cfg = Config.from_env({**ENV, 'LOSS_BUDGET': '5000', 'START_EQUITY': '100000'})
    assert (cfg.loss_budget, cfg.start_equity) == (5000.0, 100000.0)


@pytest.mark.parametrize('change,msg', [
    (dict(ACCOUNT=''), 'ACCOUNT'), (dict(CLIENT_ID='0'), 'CLIENT_ID'), (dict(DAY_CAP='0'), 'DAY_CAP'), (dict(DAY_CAP='1.5'), 'DAY_CAP'),
    (dict(MAX_CONTRACTS='0'), 'MAX_CONTRACTS'), (dict(LOSS_BUDGET='-1', START_EQUITY='1'), 'LOSS_BUDGET'),
    (dict(OPEN_WINDOWS='14:00:00-13:00:00'), 'start must be before'),
])
def test_config_refuses_bad_values(change, msg):
    with pytest.raises(ValueError, match=msg):
        Config.from_env({**ENV, **change})


def test_switch(tmp_path):
    cfg = dataclasses.replace(Config.from_env(ENV), switch_file=str(tmp_path / 'closing-only'))
    assert not cfg.switch_on()
    (tmp_path / 'closing-only').touch()
    assert cfg.switch_on()


def test_a_nul_character_anywhere_is_refused():
    for x in ('a\x00', ['ok', '\x00'], {'__t': 'Order', 'f': {'orderRef': 'cw\x00x'}}):
        with pytest.raises(ValueError, match='NUL'):
            wire.dec(x)


def test_every_request_has_its_arguments_spelled_out():
    from cisp_ibkr_proxy.proxy import ARGS, INTERNAL, args_ok
    assert set(ARGS) == wire.OPS
    assert args_ok('reqExecutions', [0, ia.ExecutionFilter()]) and args_ok('reqPositions', [])
    assert args_ok('reqAccountUpdatesMulti', [INTERNAL - 1, 'DU1', '', False])
    for op, args in [('reqExecutions', [INTERNAL, ia.ExecutionFilter()]), ('reqExecutions', [-1, ia.ExecutionFilter()]),
                     ('reqExecutions', [True, ia.ExecutionFilter()]), ('reqExecutions', [1, ia.Contract()]),
                     ('reqPositions', [1]), ('cancelOrder', [1]), ('cancelOrder', [1, 2]),
                     ('reqCompletedOrders', [1]), ('reqAccountUpdates', [1, 'DU1']),
                     ('placeOrder', [1.0, ia.Contract(), ia.Order()])]:
        assert not args_ok(op, args), (op, args)
