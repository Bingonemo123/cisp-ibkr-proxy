"""End to end: a real ib_async IB on the strategy side, real mutual TLS, the proxy, and a fake IB Gateway."""
import asyncio
import datetime
import json
import math
import ssl
import time
from dataclasses import asdict

import ib_async as ia
import pytest

from cisp_ibkr_proxy import server, wire
from cisp_ibkr_proxy.client import tls_context
from cisp_ibkr_proxy.proxy import INTERNAL, REFUSED, REFUSED_CHANGE, SLACK
from cisp_ibkr_proxy import proxy as proxy_module
from fake import CLIENT_ID, OTHER_ACCOUNT, Exchange, Stack, details as fake_details, make_certs
from helpers import ACCOUNT, OPTIONS, bag, combo_close, entry, lmt, single, single_close


@pytest.fixture(scope='session')
def certs(tmp_path_factory):
    tmp = tmp_path_factory.mktemp('certs')
    make_certs(tmp)
    return tmp


def run(coro):
    asyncio.run(asyncio.wait_for(coro, 30))


async def opened(s, short=5000, long=4990, qty=1, credit=3.5, ib=None):
    """An entry placed by the strategy and filled by IBKR."""
    t = (ib or s.ib).placeOrder(*entry(short, long, qty, credit))
    await s.settle()
    s.gw.fill(t.order.orderId, qty, -credit)
    await s.settle()
    assert t.orderStatus.status == 'Filled'
    return t


# ---------------------------------------------------------------- login
def test_login_looks_like_a_gateway_with_one_account(certs):
    async def body():
        async with Stack(certs) as s:
            assert s.ib.isConnected()
            assert s.ib.client.getAccounts() == [ACCOUNT] and s.ib.wrapper.accounts == [ACCOUNT]
            assert s.ib.client.serverVersion() == 178
            values = s.ib.accountValues()
            assert values and all(v.account == ACCOUNT for v in values)
            assert all(p.account == ACCOUNT for p in s.ib.positions())        # the other account's -50 never arrives
            assert ('reqAccountUpdates', True, ACCOUNT) in s.gw.requests
            assert all(r[2] == ACCOUNT for r in s.gw.sent('reqExecutions')[1:])  # forced to the account
            assert s.proxy.first_id == s.gw.seq - 1                           # IBKR's next id, handed over
    run(body())


def test_a_second_login_gets_the_account_from_the_proxy_at_once(certs):
    async def body():
        async with Stack(certs) as s:
            t0 = time.monotonic()
            ib = await s.strategy()             # replaces the first login; IBKR would ignore a second subscription
            assert time.monotonic() - t0 < 2
            assert s.gw.sent('reqAccountUpdates') == [('reqAccountUpdates', True, ACCOUNT)]     # the proxy's own only
            assert [(v.tag, v.value) for v in ib.accountValues()] == [('NetLiquidation', '100000.0')]
            assert [(p.contract.symbol, p.position, p.account) for p in ib.portfolio()] == [('SPY', 10.0, ACCOUNT)]
            ib.disconnect()
    run(body())


def test_a_request_without_a_link_raises_at_once(certs):
    async def body():
        async with Stack(certs) as s:
            s.ib.disconnect()
            with pytest.raises(ConnectionError):            # not a silent drop that waits for the request timeout
                s.ib.client.reqPositions()
    run(body())


def test_login_with_another_client_id_is_refused_and_the_session_stays(certs):
    async def body():
        async with Stack(certs) as s:
            with pytest.raises(ConnectionError, match='client id'):
                await s.strategy(client_id=CLIENT_ID + 1)
            await s.settle()
            assert s.ib.isConnected() and s.proxy.client is not None
    run(body())


def test_a_certificate_other_than_the_strategys_cannot_connect(certs):
    async def body():
        async with Stack(certs) as s:
            with pytest.raises(ConnectionError, match='does it trust this certificate'):
                await s.strategy(cert='stranger')
            await s.settle()
            assert s.ib.isConnected()
    run(body())


def test_a_new_login_never_reuses_an_id_of_the_old_session(certs):
    async def body():
        async with Stack(certs) as s:
            for _ in range(3):
                await s.ib.reqExecutionsAsync()             # request ids beyond the last order id
            high = s.proxy.high
            s.ib = await s.strategy()
            assert s.proxy.first_id > high
    run(body())


def test_no_login_while_an_order_is_being_judged(certs):
    async def body():
        async with Stack(certs) as s:
            async with s.proxy.placing:
                with pytest.raises(ConnectionError, match='being judged'):
                    await s.strategy()
            s.ib = await s.strategy()
    run(body())


def test_rebuild_counts_executions_that_arrive_during_its_lookups(certs, monkeypatch):
    async def body():
        async with Stack(certs) as s:
            t = s.ib.placeOrder(*entry(5000, 4990, 1, 3.5))
            await s.settle()
            oid, ex = t.order.orderId, s.ex
        lookup, filled = proxy_module.Proxy.lookup, []

        async def fill_during_lookup(proxy, con_ids):
            if not filled:
                filled.append(1)
                proxy.ib.client.fill(oid, 1, -3.5)
                await asyncio.sleep(0.05)
            await lookup(proxy, con_ids)
        monkeypatch.setattr(proxy_module.Proxy, 'lookup', fill_during_lookup)
        async with Stack(certs, exchange=ex) as s2:
            assert filled and s2.proxy.book.open == {(5000, 4990): [1, 1]}
    run(body())


def test_a_proxy_with_another_certificate_is_not_trusted(certs):
    async def body():
        async with Stack(certs) as s:
            ctx = tls_context('client', f'{certs}/strategy.pem', f'{certs}/strategy.key', f'{certs}/stranger.pem')
            with pytest.raises(ssl.SSLError):
                await asyncio.open_connection('127.0.0.1', s.port, ssl=ctx)
    run(body())


def test_a_new_login_replaces_the_old_one(certs):
    async def body():
        async with Stack(certs) as s:
            lost, first = [], s.ib.client._reqIdSeq
            s.ib.disconnectedEvent += lambda: lost.append(1)
            ib2 = await s.strategy()
            await s.settle()
            assert lost and not s.ib.isConnected() and ib2.isConnected()
            assert ib2.client._reqIdSeq > first                         # ids go on above the old session's
            ib2.disconnect()
    run(body())


def test_a_lost_link_fails_only_its_own_requests(certs):
    """ib_async's own client raises a lost socket in every blocking call of the process (globalErrorEvent); the
    strategy may be waiting on another connection then.  A lost proxy link must not reach those."""
    async def body():
        async with Stack(certs) as s:
            raised = []
            ia.util.globalErrorEvent += raised.append
            try:
                lost = []
                s.ib.disconnectedEvent += lambda: lost.append(1)
                ib2 = await s.strategy()                                # the proxy drops the first link
                await s.settle()
                assert lost and not s.ib.isConnected() and raised == []
                ib2.disconnect()
            finally:
                ia.util.globalErrorEvent -= raised.append
    run(body())


def test_a_refused_request_ends_at_once_instead_of_timing_out(certs):
    async def body():
        async with Stack(certs) as s:
            c = ia.Contract(conId=1, symbol='SPX', secType='OPT')
            c.right = None                                              # not a plain contract: refused
            t0 = time.monotonic()
            got = await asyncio.wait_for(s.ib.reqContractDetailsAsync(c), 3)
            assert got == [] and time.monotonic() - t0 < 1
            assert s.logged('refused_request')[-1]['op'] == 'reqContractDetails'
    run(body())


# ---------------------------------------------------------------- orders
def test_entry_goes_through_and_the_strategy_sees_ibkrs_answers_on_its_own_trade(certs):
    async def body():
        async with Stack(certs) as s:
            t = s.ib.placeOrder(*entry(5000, 4990, 2, 3.5))
            await s.settle()
            placed = s.gw.sent('placeOrder')
            assert len(placed) == 1 and placed[0][1] == t.order.orderId
            assert t.orderStatus.status == 'Submitted' and s.ib.trades() == [t]
            s.gw.fill(t.order.orderId, 1, -3.5)
            await s.settle()
            assert t.orderStatus.status == 'Submitted' and t.orderStatus.filled == 1
            s.gw.fill(t.order.orderId, 1, -3.5)
            await s.settle()
            assert t.orderStatus.status == 'Filled' and len(t.fills) == 6           # 2 legs + combo, twice
            assert all(f.commissionReport.commission == 0.5 for f in t.fills)
            assert s.proxy.book.open == {(5000, 4990): [2, 2]}
            assert s.logged('allowed')[0]['kind'] == 'open'
    run(body())


def test_refused_order_never_reaches_the_gateway_and_is_cancelled_for_the_strategy(certs):
    async def body():
        async with Stack(certs) as s:
            t = s.ib.placeOrder(single(5000), lmt('SELL', 1, 2.0))
            await s.settle()
            assert not s.gw.sent('placeOrder')
            assert t.orderStatus.status == 'Cancelled'
            assert t.log[-1].errorCode == REFUSED and 'proxy refused' in t.log[-1].message
            assert s.logged('REFUSED')
    run(body())


def test_combo_close_resends_and_single_close_all_go_through_after_a_fill(certs):
    async def body():
        async with Stack(certs) as s:
            await opened(s, qty=2)
            s.clock.set('15:00:00')                                          # outside the windows: closes still pass
            c = s.ib.placeOrder(*combo_close(5000, 4990, 1, 1.0))
            await s.settle()
            c.order.lmtPrice = -1.2                                          # IBBroker._modify: same id, new price
            s.ib.placeOrder(c.contract, c.order)
            await s.settle()
            sc = s.ib.placeOrder(*single_close(5000, 1, 0.8))
            await s.settle()
            placed = s.gw.sent('placeOrder')
            assert [p[1] for p in placed[-3:]] == [c.order.orderId, c.order.orderId, sc.order.orderId]
            assert placed[-2][3].lmtPrice == -1.2
            more = s.ib.placeOrder(*single_close(5000, 1, 0.8))              # nothing left to buy back
            await s.settle()
            assert more.orderStatus.status == 'Cancelled'
    run(body())


def test_close_of_spreads_that_share_a_strike(certs):
    async def body():
        async with Stack(certs) as s:
            await opened(s, 5000, 4990)
            await opened(s, 4990, 4980)
            assert s.gw.ex.positions == {5000: -1, 4990: 0, 4980: 1}
            c = s.ib.placeOrder(*combo_close(5000, 4990, 1, 1.0))           # sells 4990, which IBKR shows as 0
            await s.settle()
            assert c.orderStatus.status == 'Submitted'
            s.gw.fill(c.order.orderId, 1, -1.0)
            await s.settle()
            c2 = s.ib.placeOrder(*combo_close(4990, 4980, 1, 1.0))
            await s.settle()
            assert c2.orderStatus.status == 'Submitted'
    run(body())


def test_price_change_passes_and_a_size_change_is_refused_but_the_order_stays(certs):
    async def body():
        async with Stack(certs) as s:
            t = s.ib.placeOrder(*entry(5000, 4990, 1, 3.5))
            await s.settle()
            t.order.lmtPrice = -3.3
            s.ib.placeOrder(t.contract, t.order)
            await s.settle()
            assert s.gw.sent('placeOrder')[-1][3].lmtPrice == -3.3
            t.order.totalQuantity = 2
            s.ib.placeOrder(t.contract, t.order)
            await s.settle()
            assert len(s.gw.sent('placeOrder')) == 2
            assert t.log[-1].errorCode == REFUSED_CHANGE and t.orderStatus.status != 'Cancelled'
            assert s.gw.ex.orders[t.order.orderId]['status'] == 'Submitted'
    run(body())


def test_working_entry_is_cancelled_when_the_window_ends(certs):
    async def body():
        async with Stack(certs) as s:
            t = s.ib.placeOrder(*entry(5000, 4990, 1, 3.5))
            await s.settle()
            s.proxy.tick()
            assert not s.gw.sent('cancelOrder')
            s.clock.set('13:32:00')
            s.proxy.tick()
            s.proxy.tick()
            await s.settle()
            assert s.gw.sent('cancelOrder') == [('cancelOrder', t.order.orderId)]
            assert t.orderStatus.status == 'Cancelled'
    run(body())


def test_closing_only_switch(certs):
    async def body():
        async with Stack(certs) as s:
            await opened(s)
            (certs / 'closing-only').touch()
            try:
                t = s.ib.placeOrder(*entry(5100, 5110, 1, 2.0))
                c = s.ib.placeOrder(*combo_close(5000, 4990, 1, 1.0))
                await s.settle()
                assert t.orderStatus.status == 'Cancelled' and c.orderStatus.status == 'Submitted'
            finally:
                (certs / 'closing-only').unlink()
    run(body())


def test_day_cap_is_a_share_of_the_days_starting_net_liquidation(certs):
    async def body():
        async with Stack(certs) as s:                                        # $100,000 x 0.15 = $15,000
            trades = [s.ib.placeOrder(*entry(5000, 4990, 5, 0.5)) for _ in range(4)]   # $4,750 each
            await s.settle(0.2)
            assert [t.orderStatus.status for t in trades] == ['Submitted'] * 3 + ['Cancelled']
            s.ib.cancelOrder(trades[0].order)
            await s.settle()
            again = s.ib.placeOrder(*entry(5000, 4990, 5, 0.5))              # the cancelled one frees its room
            await s.settle()
            assert again.orderStatus.status == 'Submitted'
    run(body())


# ---------------------------------------------------------------- links and restarts
def test_strategy_reconnect_keeps_orders_and_can_close_what_it_opened_before(certs):
    async def body():
        async with Stack(certs) as s:
            await opened(s)
            working = s.ib.placeOrder(*entry(5100, 5110, 1, 2.0))
            await s.settle()
            first_ids = working.order.orderId
            s.ib.disconnect()
            await s.settle()
            assert s.proxy.client is None and not s.gw.sent('cancelOrder')
            s.ib = await s.strategy()
            await s.settle()
            assert [t.order.orderId for t in s.ib.openTrades()] == [first_ids]
            assert len(s.ib.fills()) == 3
            assert {p.contract.conId: p.position for p in s.ib.positions()} == {5000: -1, 4990: 1}
            c = s.ib.placeOrder(*combo_close(5000, 4990, 1, 1.0))
            await s.settle()
            assert c.orderStatus.status == 'Submitted' and c.order.orderId > first_ids
    run(body())


def test_proxy_restart_rebuilds_its_book_from_ibkr(certs):
    async def body():
        async with Stack(certs) as s:
            await opened(s, qty=2)
            w = s.ib.placeOrder(*entry(5100, 5110, 1, 2.0))
            await s.settle()
            ex = s.ex
        async with Stack(certs, exchange=ex) as s2:
            assert s2.proxy.book.open == {(5000, 4990): [2, 2]}
            assert s2.proxy.book.committed() == pytest.approx(2 * 650 + 800)
            c = s2.ib.placeOrder(*combo_close(5000, 4990, 2, 1.0))
            await s2.settle()
            assert c.orderStatus.status == 'Submitted'
            s2.clock.set('13:32:00')
            s2.proxy.tick()
            await s2.settle()
            assert s2.gw.sent('cancelOrder') == [('cancelOrder', w.order.orderId)]
    run(body())


def test_gateway_loss_disconnects_the_strategy_until_the_proxy_is_back(certs):
    async def body():
        async with Stack(certs) as s:
            lost = []
            s.ib.disconnectedEvent += lambda: lost.append(1)
            s.gw.connected = False
            s.proxy.gateway_lost()
            await s.settle()
            assert lost and not s.ib.isConnected()
            with pytest.raises(ConnectionError, match='not connected to the gateway'):
                await s.strategy()
            s.gw.connected = True
            await s.proxy.rebuild()
            s.ib = await s.strategy()
            assert s.ib.isConnected()
    run(body())


# ---------------------------------------------------------------- what the strategy cannot do
def test_requests_the_proxy_does_not_offer_raise_at_the_strategy(certs):
    async def body():
        async with Stack(certs) as s:
            with pytest.raises(PermissionError):
                s.ib.reqMktData(ia.Stock('SPY', 'SMART', 'USD', conId=756733))
            with pytest.raises(PermissionError):
                s.ib.reqGlobalCancel()
    run(body())


async def raw(s, cert='strategy'):
    ctx = tls_context('client', f'{s.tmp}/{cert}.pem', f'{s.tmp}/{cert}.key', f'{s.tmp}/proxy.pem')
    r, w = await asyncio.open_connection('127.0.0.1', s.port, ssl=ctx)
    w.write(wire.dumps({'op': 'hello', 'version': wire.VERSION, 'client_id': CLIENT_ID}))
    assert 'hello' in json.loads(await r.readline())
    return r, w


def test_raw_requests_outside_the_list_are_refused_and_garbage_ends_the_session(certs):
    async def body():
        async with Stack(certs) as s:
            r, w = await raw(s)
            w.write(wire.dumps({'op': 'reqGlobalCancel', 'args': []}))
            w.write(wire.dumps({'op': 'reqAccountUpdates', 'args': [True, OTHER_ACCOUNT]}))
            w.write(wire.dumps({'op': 'reqAccountUpdatesMulti', 'args': [7, OTHER_ACCOUNT, '', False]}))
            await s.settle()
            assert [f['op'] for f in s.logged('refused_request')] == ['reqGlobalCancel', 'reqAccountUpdates',
                                                                      'reqAccountUpdatesMulti']
            assert not any(r[0] == 'reqAccountUpdates' and r[2] == OTHER_ACCOUNT for r in s.gw.requests)
            w.write(wire.dumps({'op': 'placeOrder', 'args': [1, 'not a contract', 'nor an order']}))
            w.write(wire.dumps({"op": "reqExecutions", "args": wire.enc([INTERNAL, ia.ExecutionFilter()])}))
            w.write(wire.dumps({'op': 'cancelOrder', 'args': [True, '']}))
            await s.settle()
            assert [f['op'] for f in s.logged('refused_request')][3:] == ['placeOrder', 'reqExecutions', 'cancelOrder']
            assert s.proxy.client is not None and not any(r[0] == 'reqExecutions' and r[1] == INTERNAL
                                                          for r in s.gw.requests)
            w.write(b'{"op": "placeOrder", "args": [1, {"__t": "Evil", "f": {}}, {}]}\n')
            await s.settle()
            assert 'unknown type' in s.logged('strategy_disconnected')[-1]['why']
            r, w = await raw(s)
            w.write(b'not json\n')
            await s.settle()
            assert s.proxy.client is None and s.proxy.ready()             # the proxy itself carries on
    run(body())


def test_wrong_first_message_is_refused(certs):
    async def body():
        async with Stack(certs) as s:
            ctx = tls_context('client', f'{certs}/strategy.pem', f'{certs}/strategy.key', f'{certs}/proxy.pem')
            r, w = await asyncio.open_connection('127.0.0.1', s.port, ssl=ctx)
            w.write(wire.dumps({'op': 'placeOrder', 'args': []}))
            assert 'hello' in json.loads(await r.readline())['refused']
            assert s.ib.isConnected()
    run(body())


# ---------------------------------------------------------------- IBKR's errors, lookups, budgets, rebuilds
def test_ibkr_errors_reach_only_the_strategy_they_belong_to(certs):
    async def body():
        async with Stack(certs) as s:
            errors = []
            s.ib.errorEvent += lambda req, code, *rest: errors.append((req, code))
            t = s.ib.placeOrder(*entry(5000, 4990, 1, 3.5))
            await s.settle()
            s.gw.reject(t.order.orderId)
            await s.settle()
            assert t.orderStatus.status == 'Cancelled' and (t.order.orderId, 201) in errors
            assert s.logged('ibkr_error') == [dict(order_id=t.order.orderId, code=201,
                                                   msg='Order rejected - reason: test')]
            assert s.proxy.book.recs[t.order.orderId].done
            s.gw.later('error', 987654, 200, 'No security definition', '')          # another client's request
            s.gw.later('error', -1, 2104, 'Market data farm connection is OK', '')   # about the connection
            await s.settle()
            assert (987654, 200) not in errors and (-1, 2104) in errors
    run(body())


def test_completed_orders_reach_the_strategy_only_when_it_asked(certs):
    async def body():
        async with Stack(certs) as s:
            t = await opened(s)
            done = await s.ib.reqCompletedOrdersAsync(False)
            assert [d.order.orderId for d in done] == [t.order.orderId]
            assert s.proxy._filter('completedOrder', (t.contract, t.order, ia.OrderState())) is None
    run(body())


def test_a_contract_ibkr_does_not_describe_in_time_is_refused(certs, monkeypatch):
    import cisp_ibkr_proxy.proxy
    monkeypatch.setattr(cisp_ibkr_proxy.proxy, 'LOOKUP_TIMEOUT', 0.2)

    async def body():
        async with Stack(certs) as s:
            s.gw.silent.add(4242)
            t = s.ib.placeOrder(bag((5000, 'SELL'), (4242, 'BUY')), lmt('BUY', 1, -1.0))
            u = s.ib.placeOrder(bag((5000, 'SELL'), (4343, 'BUY')), lmt('BUY', 1, -1.0))   # IBKR: no such contract
            await s.settle(0.6)
            assert t.orderStatus.status == u.orderStatus.status == 'Cancelled'
            assert [f['con_id'] for f in s.logged('lookup_failed')] == [4242]
            assert [f['reason'] for f in s.logged('REFUSED')] == ['contract 4242 is unknown', 'contract 4343 is unknown']
            assert not s.gw.sent('placeOrder')
    run(body())


def test_loss_budget_shrinks_the_day_cap(certs):
    async def body():
        async with Stack(certs, loss_budget=1000.0, start_equity=100_500.0) as s:     # $500 of the budget is gone
            t = s.ib.placeOrder(*entry(5000, 4990, 1, 3.5))                           # could lose $650
            u = s.ib.placeOrder(*entry(5000, 4990, 1, 5.5))                           # could lose $450
            await s.settle()
            assert (t.orderStatus.status, u.orderStatus.status) == ('Cancelled', 'Submitted')
            assert s.logged('REFUSED')[0]['reason'] == 'maximum loss 650 would pass the day cap 500'
    run(body())


def test_unknown_net_liquidation_refuses_every_open(certs):
    async def body():
        async with Stack(certs) as s:
            s.gib.wrapper.accountValues.clear()
            s.proxy.start_nlv = None
            t = s.ib.placeOrder(*entry(5000, 4990, 1, 3.5))
            await s.settle()
            assert t.orderStatus.status == 'Cancelled'
    run(body())


def test_rebuild_reads_finished_closes_and_names_orders_it_cannot_read(certs):
    async def body():
        async with Stack(certs) as s:
            await opened(s, qty=2)
            c = s.ib.placeOrder(*combo_close(5000, 4990, 1, 1.0))
            await s.settle()
            s.gw.fill(c.order.orderId, 1, -1.0)
            s.gw.placeOrder(999_999_999, bag((5000, 'SELL'), (4990, 'BUY'), (4980, 'BUY')), lmt('BUY', 1, -1.0))
            await s.settle()
            ex, close_id = s.ex, c.order.orderId
        async with Stack(certs, exchange=ex) as s2:
            assert s2.proxy.book.open == {(5000, 4990): [1, 1]}
            r = s2.proxy.book.recs[close_id]
            assert (r.kind, r.pair, r.done) == ('close', (5000, 4990), True)
            assert [f['order_id'] for f in s2.logged('rebuild_unknown_order')] == [999_999_999]
    run(body())


def test_an_order_that_cannot_be_sent_on_is_logged_and_the_proxy_carries_on(certs):
    async def body():
        async with Stack(certs) as s:
            order = lmt('BUY', 1, 1.0)
            order.conditions = [ia.PriceCondition(price=5000.0, conId=5000, exch='SMART')]
            order.clientId = CLIENT_ID
            s.gw.later('openOrder', 77, single(5000), order, ia.OrderState(status='Submitted'))
            await s.settle()
            assert s.logged('callback_not_sent')[0]['callback'] == 'openOrder'
            t = s.ib.placeOrder(*entry(5000, 4990, 1, 3.5))
            await s.settle()
            assert t.orderStatus.status == 'Submitted'
    run(body())


def test_a_hello_in_another_wire_version_is_refused(certs):
    async def body():
        async with Stack(certs) as s:
            ctx = tls_context('client', f'{certs}/strategy.pem', f'{certs}/strategy.key', f'{certs}/proxy.pem')
            r, w = await asyncio.open_connection('127.0.0.1', s.port, ssl=ctx)
            w.write(wire.dumps({'op': 'hello', 'version': 2, 'client_id': CLIENT_ID}))
            assert 'wire version 2' in json.loads(await r.readline())['refused']
    run(body())


# ---------------------------------------------------------------- heartbeats
def test_pings_keep_a_quiet_link_and_silence_drops_it(certs, monkeypatch):
    from cisp_ibkr_proxy import client
    monkeypatch.setattr(client, 'PING', 0.1)
    monkeypatch.setattr(client, 'IDLE', 0.6)

    async def body():
        async with Stack(certs) as s:
            await s.settle(1.5)
            assert s.ib.isConnected() and s.proxy.client is not None
            monkeypatch.setattr(client, 'PING', 100)                 # the strategy side falls silent
            await s.settle(1.5)
            assert s.proxy.client is None and 'nothing from the strategy' in s.logged('strategy_disconnected')[-1]['why']
            assert not s.ib.isConnected()
    run(body())


def test_strategy_side_drops_a_proxy_that_sends_callbacks_outside_the_list():
    from cisp_ibkr_proxy.client import RemoteClient

    async def body():
        ib = ia.IB()
        rc = RemoteClient(ib.wrapper, None)
        rc._apiReady, rc.connState = True, ia.Client.CONNECTED
        lost = []
        rc.apiEnd += lambda: lost.append(1)
        reader = asyncio.StreamReader()
        reader.feed_data(wire.dumps({'cb': [['position', ['not', 'enough']]]}))          # logged, not fatal
        reader.feed_data(wire.dumps({'cb': [['tickPrice', [1, 1, 1.0, None]]]}))         # market data: never
        await rc._read(reader)
        assert lost and not rc.isConnected()
    run(body())


# ---------------------------------------------------------------- what reaches IBKR is only what the rules checked
def test_the_gateway_gets_a_fresh_order_with_only_the_checked_fields(certs):
    async def body():
        async with Stack(certs) as s:
            c, o = entry(5000, 4990, 1, 3.5)
            o.orderRef = 'cw|2026-12-08|1|SPX|entry'
            for k, v in dict(discretionaryAmt=2.0, outsideRth=True, faGroup='all', advancedErrorOverride='8229',
                             hidden=True, smartComboRoutingParams=[ia.TagValue('NonGuaranteed', '1')]).items():
                setattr(o, k, v)
            c.comboLegsDescrip = 'x'
            c.deltaNeutralContract = ia.DeltaNeutralContract(conId=1, delta=0.5, price=1.0)
            c.comboLegs[0].openClose, c.comboLegs[0].designatedLocation = 2, 'x'
            t = s.ib.placeOrder(c, o)
            await s.settle()
            _, oid, sent_c, sent_o = s.gw.sent('placeOrder')[0]
            assert asdict(sent_o) == asdict(ia.Order(action='BUY', totalQuantity=1, orderType='LMT', lmtPrice=-3.5,
                                                     tif='DAY', account=ACCOUNT, orderRef='cw|2026-12-08|1|SPX|entry'))
            assert asdict(sent_c) == asdict(bag((5000, 'SELL'), (4990, 'BUY')))
            assert t.orderStatus.status == 'Submitted'                      # the strategy's own trade still matches
            s.gw.fill(oid, 1, -3.5)
            await s.settle()
            u = s.ib.placeOrder(single(5000), lmt('BUY', 1, 2.0, outsideRth=True, transmit=True))
            await s.settle()
            assert asdict(s.gw.sent('placeOrder')[1][2]) == asdict(
                ia.Contract(secType='OPT', conId=5000, exchange='SMART', currency='USD'))
            assert u.orderStatus.status == 'Submitted'
    run(body())


def test_a_nul_character_ends_the_session_before_anything_is_sent(certs):
    async def body():
        async with Stack(certs) as s:
            r, w = await raw(s)
            c, o = entry(5000, 4990, 1, 3.5)
            o.orderRef = 'cw\x0020|1'
            w.write(wire.dumps({'op': 'placeOrder', 'args': wire.enc([s.proxy.first_id, c, o])}))
            await s.settle()
            assert 'NUL' in s.logged('strategy_disconnected')[-1]['why'] and not s.gw.sent('placeOrder')
    run(body())


def test_a_filled_open_cannot_be_repriced_to_free_room_under_the_cap(certs):
    async def body():
        async with Stack(certs, day_cap=0.0065) as s:                           # $650: room for one spread
            t = await opened(s)
            c, o = entry(5000, 4990, 1, 9.9)                                     # would count as $10
            await s.proxy.handle('placeOrder', [t.order.orderId, c, o])         # ib_async itself would not send it
            await s.settle()
            assert len(s.gw.sent('placeOrder')) == 1 and s.proxy.book.committed() == 650
            assert s.logged('REFUSED')[-1]['reason'].startswith('the order is finished')
            u = s.ib.placeOrder(*entry(5100, 5110, 1, 9.9))
            await s.settle()
            assert u.orderStatus.status == 'Cancelled'
    run(body())


def test_a_repriced_open_never_counts_less_than_before(certs):
    async def body():
        async with Stack(certs) as s:
            t = s.ib.placeOrder(*entry(5000, 4990, 2, 3.5))                     # $650 a spread
            await s.settle()
            s.gw.fill(t.order.orderId, 1, -3.5)
            await s.settle()
            t.order.lmtPrice = -5.5                                              # $450 a spread
            s.ib.placeOrder(t.contract, t.order)
            await s.settle()
            assert s.gw.sent('placeOrder')[-1][3].lmtPrice == -5.5
            assert s.proxy.book.recs[t.order.orderId].loss_unit == 650
            t.order.lmtPrice = -2.5                                              # $750 a spread
            s.ib.placeOrder(t.contract, t.order)
            await s.settle()
            assert s.proxy.book.recs[t.order.orderId].loss_unit == 750 and s.proxy.book.committed() == 1500
    run(body())


def test_order_ids_outside_the_sessions_block_are_refused(certs):
    async def body():
        async with Stack(certs) as s:
            bad = (s.proxy.first_id - 1, s.proxy.high + SLACK + 1, INTERNAL)
            for oid in bad:
                await s.proxy.handle('placeOrder', [oid, *entry(5000, 4990, 1, 3.5)])
            await s.settle()
            assert not s.gw.sent('placeOrder')
            assert [f['reason'] for f in s.logged('REFUSED')] == [
                f'order id {oid} is not one this session may use next' for oid in bad]
    run(body())


def test_an_order_with_too_many_legs_is_refused_before_ibkr_is_asked_anything(certs):
    async def body():
        async with Stack(certs) as s:
            t = s.ib.placeOrder(bag((7001, 'SELL'), (7002, 'BUY'), (7003, 'BUY')), lmt('BUY', 1, -1.0))
            u = s.ib.placeOrder(bag((7001, 'SELL'), (7002, 'BUY')), lmt('BUY', 1, math.nan))
            await s.settle()
            assert t.orderStatus.status == u.orderStatus.status == 'Cancelled'
            assert not [r for r in s.gw.sent('reqContractDetails') if r[2] > 7000]
    run(body())


def test_cancels_are_sent_again_until_the_open_is_done(certs):
    async def body():
        async with Stack(certs) as s:
            t = s.ib.placeOrder(*entry(5000, 4990, 1, 3.5))
            await s.settle()
            s.gw.cancelOrder = lambda oid, manual='': s.gw.requests.append(('cancelOrder', oid))   # IBKR is silent
            sent = []
            for hhmmss in ('13:32:00', '13:32:01', '13:32:05', '13:32:14', '13:32:15', '13:32:34', '13:32:35'):
                s.clock.set(hhmmss)
                s.proxy.tick()
                sent.append(len(s.gw.sent('cancelOrder')))
            assert sent == [1, 1, 2, 2, 3, 3, 4]                                # after 5, 10, 20 s
            s.gw.ex.orders[t.order.orderId]['status'] = 'Cancelled'
            s.gw.status(t.order.orderId)
            await s.settle()
            s.clock.set('13:40:00')
            s.proxy.tick()
            assert len(s.gw.sent('cancelOrder')) == 4
    run(body())


def test_a_cancel_of_an_order_the_proxy_did_not_let_through_is_refused(certs):
    async def body():
        async with Stack(certs) as s:
            s.gw.placeOrder(900, *entry(5000, 4990, 1, 3.5), client=CLIENT_ID + 5)
            s.ib.client.cancelOrder(900, '')
            await s.settle()
            assert not s.gw.sent('cancelOrder') and s.logged('refused_request')[-1]['order_id'] == 900
    run(body())


# ---------------------------------------------------------------- only this account and this API client
def test_another_api_clients_orders_never_reach_the_strategy_or_the_book(certs):
    async def body():
        async with Stack(certs) as s:
            other = CLIENT_ID + 5
            s.gw.placeOrder(900, *entry(5000, 4990, 1, 3.5), client=other)
            await s.settle()
            s.gw.fill(900, 1, -3.5)
            await s.settle()
            t = await opened(s, short=5100, long=5110, credit=2.0)
            assert [x.order.orderId for x in s.ib.trades()] == [t.order.orderId]
            assert {f.execution.orderId for f in s.ib.fills()} == {t.order.orderId}
            assert set(s.proxy.book.recs) == {t.order.orderId} and (5000, 4990) not in s.proxy.book.open
            s.gw.placeOrder(901, *entry(5000, 4990, 1, 3.5), client=other)       # working, of the other client
            opens = await s.ib.reqAllOpenOrdersAsync()
            assert opens == [] and s.gw.sent('reqOpenOrders')[-1:] and not s.gw.sent('reqAllOpenOrders')
            fills = await s.ib.reqExecutionsAsync()
            assert {f.execution.orderId for f in fills} == {t.order.orderId}
            assert s.gw.sent('reqExecutions')[-1][2:] == (ACCOUNT, CLIENT_ID)
            done = await s.ib.reqCompletedOrdersAsync(False)
            assert [d.order.permId for d in done] == [s.gw.ex.orders[t.order.orderId]['order'].permId]
    run(body())


def test_errors_for_orders_of_an_earlier_session_still_reach_the_strategy(certs):
    async def body():
        async with Stack(certs) as s:
            t = s.ib.placeOrder(*entry(5000, 4990, 1, 3.5))
            await s.settle()
            s.ib.disconnect()
            s.ib = await s.strategy()
            errors = []
            s.ib.errorEvent += lambda req, code, *rest: errors.append((req, code))
            s.gw.later('error', t.order.orderId, 202, 'Order Canceled - reason:', '')
            await s.settle()
            assert errors == [(t.order.orderId, 202)]
    run(body())


def test_rebuild_reads_only_todays_executions(certs):
    async def body():
        async with Stack(certs) as s:
            await opened(s)
            ex = s.ex
        for _, e in ex.executions:
            e.time = datetime.datetime(2026, 12, 7, 18, 30, tzinfo=datetime.UTC)
        ex.positions.clear()                                                    # yesterday's options have expired
        async with Stack(certs, exchange=ex) as s2:
            assert s2.proxy.book.open == {} and s2.proxy.book.recs == {}
    run(body())


def test_pace_lets_a_burst_through_then_waits():
    async def body():
        loop = asyncio.get_running_loop()
        p, t0 = server.Pace(), loop.time()
        for _ in range(server.BURST):
            await p.take(1)
        assert loop.time() - t0 < 0.05
        await p.take(3)
        assert loop.time() - t0 >= 3 / server.RATE - 0.01
    run(body())


def test_the_strategys_own_lookups_and_account_subscriptions_reach_it(certs):
    async def body():
        async with Stack(certs) as s:
            ds = await s.ib.reqContractDetailsAsync(ia.Contract(conId=5000))
            assert [d.contract.conId for d in ds] == [5000]
            await s.proxy.handle('reqAccountUpdatesMulti', [77, ACCOUNT, '', False])
            await s.proxy.handle('cancelAccountUpdatesMulti', [77])
            await s.proxy.handle('cancelAccountUpdatesMulti', [78])                # never asked for
            assert s.gw.sent('cancelAccountUpdatesMulti') == [('cancelAccountUpdatesMulti', 77)]
            assert s.logged('refused_request')[-1]['op'] == 'cancelAccountUpdatesMulti'
    run(body())


def test_a_new_day_starts_a_new_book(certs):
    async def body():
        async with Stack(certs) as s:
            await opened(s)
            s.proxy.limits()
            s.clock.t += datetime.timedelta(days=1)
            s.proxy.tick()
            assert s.proxy.book.recs == {} and s.proxy.start_nlv is None and s.proxy.perm_ids == set()
    run(body())


def test_a_net_liquidation_that_is_not_a_number_refuses_every_open(certs):
    async def body():
        async with Stack(certs) as s:
            s.gw.later('updateAccountValue', 'NetLiquidation', 'n/a', 'USD', ACCOUNT)
            await s.settle()
            s.proxy.start_nlv = None
            t = s.ib.placeOrder(*entry(5000, 4990, 1, 3.5))
            await s.settle()
            assert s.proxy.nlv() is None and t.orderStatus.status == 'Cancelled'
    run(body())


@pytest.mark.parametrize('field,value', [('whatIf', True), ('transmit', False), ('parentId', 5), ('ocaGroup', 'g'),
                                         ('algoStrategy', 'Adaptive'), ('goodTillDate', '20261208 16:00:00'),
                                         ('conditions', [ia.PriceCondition(price=1.0, conId=5000, exch='SMART')])])
def test_fields_whose_loss_would_change_the_order_are_refused_not_dropped(certs, field, value):
    async def body():
        async with Stack(certs) as s:
            c, o = entry(5000, 4990, 1, 3.5)
            setattr(o, field, value)
            await s.proxy.handle('placeOrder', [s.proxy.first_id, c, o])
            await s.settle()
            assert not s.gw.sent('placeOrder') and s.logged('REFUSED')[-1]['reason'].startswith(f'{field} is not')
    run(body())


# ---------------------------------------------------------------- second adversarial review
def test_a_buy_back_may_not_pay_more_than_the_spreads_width(certs):
    async def body():
        async with Stack(certs) as s:
            await opened(s, credit=9.9)
            t = s.ib.placeOrder(*single_close(5000, 1, 9999.0))
            u = s.ib.placeOrder(*single_close(5000, 1, 10.0))
            await s.settle()
            assert t.orderStatus.status == 'Cancelled' and u.orderStatus.status == 'Submitted'
            assert [r[3].lmtPrice for r in s.gw.sent('placeOrder')] == [-9.9, 10.0]
    run(body())


def test_logins_share_one_pace(certs):
    async def body():
        async with Stack(certs) as s:
            loop = asyncio.get_running_loop()
            t0 = loop.time()
            for _ in range(8):                               # 80 tokens of logins on top of the strategy's own
                await raw(s)
            assert loop.time() - t0 >= 1.5
    run(body())


def test_ids_only_go_up_one_step_at_a_time(certs):
    async def body():
        async with Stack(certs) as s:
            h = s.proxy.high
            await s.proxy.handle('placeOrder', [h + 5, *entry(5000, 4990, 1, 3.5)])
            await s.proxy.handle('placeOrder', [h + 3, *entry(5100, 5110, 1, 2.0)])               # below the last
            await s.proxy.handle('placeOrder', [h + 6 + SLACK, *entry(5100, 5110, 1, 2.0)])       # too far up
            await s.proxy.handle('reqExecutions', [h + 6 + SLACK, ia.ExecutionFilter()])          # nor a request
            await s.proxy.handle('reqExecutions', [h + 5 + SLACK, ia.ExecutionFilter()])
            await s.proxy.handle('placeOrder', [h + 5 + 2 * SLACK, *entry(5100, 5110, 1, 2.0)])
            await s.settle()
            assert [r[1] for r in s.gw.sent('placeOrder')] == [h + 5, h + 5 + 2 * SLACK]
            assert s.gw.sent('reqExecutions')[-1][1] == h + 5 + SLACK
            ib2 = await s.strategy()
            assert s.proxy.first_id == h + 6 + 2 * SLACK and ib2.client._reqIdSeq >= h + 6 + 2 * SLACK
            for _ in range(SLACK + 1):                                      # ids taken that never reached the proxy
                ib2.client.getReqId()
            t = ib2.placeOrder(*combo_close(5000, 4990, 1, 1.0))
            await s.settle()
            assert t.orderStatus.status == 'Cancelled'
    run(body())


def test_the_same_new_order_id_from_two_connections_is_judged_once(certs):
    async def body():
        async with Stack(certs) as s:
            s.gw.lookup_delay = 0.1
            oid = s.proxy.high + 1
            a = asyncio.create_task(s.proxy.handle('placeOrder', [oid, bag((5100, 'SELL'), (5110, 'BUY')),
                                                                  lmt('BUY', 1, -9.95)]))
            await asyncio.sleep(0.01)
            await s.proxy.handle('placeOrder', [oid, *entry(5000, 4990, 5, 0.5)])
            await a
            await s.settle(0.2)
            assert [r[1] for r in s.gw.sent('placeOrder')] == [oid]
            assert s.proxy.book.recs[oid].pair == (5100, 5110)
            assert s.logged('REFUSED')[-1]['reason'] == 'a change to a working order may move only its price'
    run(body())


def test_a_start_with_positions_the_book_does_not_explain_is_refused(certs):
    async def body():
        ex = Exchange()
        ex.positions = {5000: -2, 4990: 2}                  # e.g. the executions request timed out
        s = Stack(certs, exchange=ex)
        with pytest.raises(RuntimeError, match=r'do not explain.*5000: \(-2.0, 0\)'):
            await s.start_proxy()
        assert not s.proxy.ready()
    run(body())


@pytest.mark.parametrize('status', ['Inactive', None])
def test_an_order_ibkr_rejects_frees_its_reservation(certs, status):
    async def body():
        async with Stack(certs) as s:
            await opened(s)
            c = s.ib.placeOrder(*combo_close(5000, 4990, 1, 1.0))
            await s.settle()
            s.gw.reject(c.order.orderId, status=status)
            await s.settle()
            assert s.gw.sent('cancelOrder') == [('cancelOrder', c.order.orderId)]
            assert s.proxy.book.recs[c.order.orderId].done
            again = s.ib.placeOrder(*combo_close(5000, 4990, 1, 1.0))
            await s.settle()
            assert again.orderStatus.status == 'Submitted'
            o = s.ib.placeOrder(*entry(5100, 5110, 1, 2.0))
            await s.settle()
            s.gw.reject(o.order.orderId, status=status)
            await s.settle()
            assert s.proxy.book.committed() == 650                         # the rejected open no longer counts
    run(body())


def test_a_close_of_options_closed_by_hand_is_refused(certs, monkeypatch):
    monkeypatch.setattr(proxy_module, 'POSITION_WAIT', 0.3)

    async def body():
        async with Stack(certs) as s:
            await opened(s)
            s.gw.manual_close(5000, 1)
            s.gw.manual_close(4990, -1)
            await s.settle()
            c = s.ib.placeOrder(*combo_close(5000, 4990, 1, 1.0))
            await s.settle(0.5)
            assert c.orderStatus.status == 'Cancelled' and len(s.gw.sent('placeOrder')) == 1
            assert 'close them by hand' in s.logged('REFUSED')[-1]['reason']
    run(body())


def test_a_close_waits_for_a_lagging_position_report(certs):
    async def body():
        async with Stack(certs) as s:
            t = s.ib.placeOrder(*entry(5000, 4990, 1, 3.5))
            await s.settle()
            later = s.gw.later
            s.gw.later = lambda name, *a: None if name == 'position' else later(name, *a)   # reports held back
            s.gw.fill(t.order.orderId, 1, -3.5)
            s.gw.later = later
            await s.settle()
            c = s.ib.placeOrder(*combo_close(5000, 4990, 1, 1.0))
            await asyncio.sleep(0.3)
            for con_id in (5000, 4990):
                s.gw.later('position', ACCOUNT, fake_details(OPTIONS[con_id]).contract,
                           float(s.ex.positions[con_id]), 100.0)
            await s.settle(0.3)
            assert c.orderStatus.status == 'Submitted'
    run(body())


def test_strategy_subscriptions_and_lookups_reach_the_gateway_only_in_plain_form(certs):
    async def body():
        async with Stack(certs) as s:
            await s.proxy.handle('reqAccountUpdatesMulti', [77, ACCOUNT, '', False])
            await s.settle()
            await s.proxy.handle('reqContractDetails', [78, ia.Contract(conId=5000, symbol='SPX', strike=5000.0)])
            await s.proxy.handle('reqContractDetails', [79, ia.Contract(conId=5000, symbol=ia.Contract())])
            await s.proxy.handle('cancelOrder', [s.proxy.first_id, 'x'])
            assert [r[1:] for r in s.gw.sent('reqContractDetails') if r[1] in (78, 79)] == [(78, 5000)]
            s.ib.disconnect()
            await s.settle()
            assert ('cancelAccountUpdatesMulti', 77) in s.gw.sent('cancelAccountUpdatesMulti')
            s.ib = await s.strategy()
    run(body())


def test_rebuild_counts_a_repriced_partly_filled_open_at_its_worse_price(certs):
    async def body():
        async with Stack(certs) as s:
            t = s.ib.placeOrder(*entry(5000, 4990, 2, 3.5))
            await s.settle()
            s.gw.fill(t.order.orderId, 1, -3.5)
            await s.settle()
            t.order.lmtPrice = -9.5                                           # $50 a spread at the new price
            s.ib.placeOrder(t.contract, t.order)
            await s.settle()
            ex = s.ex
        async with Stack(certs, exchange=ex) as s2:
            assert s2.proxy.book.committed() == 2 * 650
    run(body())


@pytest.mark.parametrize('state,done', [('Cancelled', True), ('Filled', True), ('Inactive', True),
                                        ('PendingCancel', False)])
def test_a_cancel_that_finds_the_order_final_makes_it_done(certs, state, done):
    async def body():
        async with Stack(certs) as s:
            t = s.ib.placeOrder(*entry(5000, 4990, 1, 3.5))
            await s.settle()
            oid = t.order.orderId
            s.gw.later('error', oid, 10148, f'OrderId {oid} that needs to be cancelled cannot be cancelled, '
                                            f'state: {state}.', '')
            await s.settle()
            assert s.proxy.book.recs[oid].done is done
    run(body())
