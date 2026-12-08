"""main.py: the run loop and the check command, with ib_async's connect pointed at the fake gateway."""
import asyncio
import json
import socket
import types

import ib_async as ia
import pytest

from cisp_ibkr_proxy import main
from fake import CLIENT_ID, Exchange, FakeGateway, Stack, make_certs
from helpers import ACCOUNT, entry


@pytest.fixture
def setup(tmp_path, monkeypatch):
    make_certs(tmp_path)
    ex = Exchange()
    connects = []

    async def connect(self, host, port, clientId, timeout=4, account='', **kw):
        connects.append((host, port, clientId, account))
        if len(connects) == 1:
            raise ConnectionRefusedError('the gateway is still starting')
        self.client = FakeGateway(self.wrapper, ex)
        self.wrapper.clientId = clientId
        await self.reqPositionsAsync()
        await self.reqOpenOrdersAsync()
        await self.reqAccountUpdatesAsync(account)
        await self.reqExecutionsAsync()
        return self

    gateway_ib = type('GatewayIB', (ia.IB,), {'connectAsync': connect})     # only the proxy's IB, not the strategy's
    monkeypatch.setattr(main, 'ia', types.SimpleNamespace(IB=gateway_ib))
    monkeypatch.setattr(main, 'RETRY', 0.05)
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        port = s.getsockname()[1]
    cfg = Stack(tmp_path, listen_port=port, log_file=str(tmp_path / 'proxy.jsonl')).cfg
    return cfg, ex, connects, tmp_path


def test_run_retries_the_gateway_then_serves_the_strategy(setup):
    cfg, ex, connects, tmp = setup

    async def body():
        log = main.make_log(cfg.log_file)
        task = asyncio.create_task(main.run(cfg, log))
        stack = Stack(tmp)
        stack.port = cfg.listen_port
        for _ in range(100):
            await asyncio.sleep(0.05)
            try:
                ib = await stack.strategy()
                break
            except (ConnectionError, OSError):
                continue
        assert ib.client.getAccounts() == [ACCOUNT]
        ib.placeOrder(*entry(5000, 4990, 1, 3.5))
        await asyncio.sleep(0.2)
        ib.disconnect()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(asyncio.wait_for(body(), 30))
    assert connects[:2] == [('-', 0, CLIENT_ID, ACCOUNT)] * 2
    events = [json.loads(line)['event'] for line in open(cfg.log_file)]
    order = ['started', 'gateway_connect_failed', 'rebuilt', 'gateway_connected', 'session']
    seen = [e for e in events if e in order]
    assert sorted(set(seen), key=seen.index) == order          # in this order (a login before the rebuild is refused)
    assert any(e in ('allowed', 'REFUSED') for e in events)            # depends on the clock: judged either way


def test_check_prints_the_account_and_places_nothing(setup, capsys):
    cfg, ex, connects, tmp = setup
    connects.append('pretend the first attempt already failed')
    asyncio.run(main.check(cfg, main.make_log(cfg.log_file)))
    check = [json.loads(line) for line in capsys.readouterr().out.splitlines() if '"check"' in line][0]
    assert check['accounts'] == [ACCOUNT, 'DU7654321'] and check['net_liquidation'] == 100_000.0
    assert check['day_cap_dollars'] == 15_000 and check['orders_today'] == 0


def test_check_refuses_a_login_without_the_account(setup, monkeypatch):
    cfg, ex, connects, tmp = setup
    connects.append('pretend the first attempt already failed')
    monkeypatch.setattr(FakeGateway, 'getAccounts', lambda self: ['DU0000000'])
    with pytest.raises(SystemExit, match='check failed: the gateway login does not hold account'):   # no traceback
        asyncio.run(main.check(cfg, main.make_log(cfg.log_file)))


def test_check_that_cannot_reach_the_gateway_says_what_to_do(setup):
    cfg, ex, connects, tmp = setup                                   # the fixture's first connect is refused
    with pytest.raises(SystemExit, match='docker compose stop proxy'):
        asyncio.run(main.check(cfg, main.make_log(cfg.log_file)))


def test_unknown_command_shows_the_usage(monkeypatch):
    with pytest.raises(SystemExit, match='python -m cisp_ibkr_proxy'):
        main.main(['serve'])


def test_a_failing_tick_is_logged_and_the_loop_carries_on(setup, monkeypatch):
    cfg, ex, connects, tmp = setup
    ticks = []

    def tick(self):
        ticks.append(1)
        raise RuntimeError('gateway write failed')
    monkeypatch.setattr(main.Proxy, 'tick', tick)

    async def body():
        task = asyncio.create_task(main.run(cfg, main.make_log(cfg.log_file)))
        await asyncio.sleep(2.6)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(asyncio.wait_for(body(), 30))
    failed = [json.loads(line) for line in open(cfg.log_file) if '"tick_failed"' in line]
    assert len(ticks) >= 2 and len(failed) == len(ticks)
    assert failed[0]['error'] == 'RuntimeError: gateway write failed'


def test_log_cuts_long_texts_rotates_the_file_and_never_raises(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(main, 'ROTATE', 300)
    path = tmp_path / 'proxy.jsonl'
    log = main.make_log(str(path))
    log('first', ref='a' * 1000, legs=[(1, 'b' * 500)], n=3, ok=True, none=None)
    line = json.loads(path.read_text())
    assert line['ref'] == 'a' * 200 + '...' and line['legs'] == [[1, 'b' * 200 + '...']]
    assert (line['n'], line['ok'], line['none']) == (3, True, None)
    log('second')
    assert json.loads((tmp_path / 'proxy.jsonl.1').read_text())['event'] == 'first'
    assert json.loads(path.read_text())['event'] == 'second'
    assert main.short(list(range(500))) == list(range(200))
    main.make_log(str(tmp_path / 'no-such-dir' / 'proxy.jsonl'))('still', x=1)
    out = capsys.readouterr()
    assert '"still"' in out.out and 'log failed' in out.err
