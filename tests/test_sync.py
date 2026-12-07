"""A strategy may use ib_async's synchronous API (ib.connect, ib.sleep).  The proxy runs in its own process here, so the
strategy side's event loop turns only while ib_async runs it, exactly as in such a strategy."""
import os
import subprocess
import sys

import pytest

from cisp_ibkr_proxy.client import make_remote_ib
from fake import CLIENT_ID, make_certs
from helpers import ACCOUNT, combo_close, entry

HERE = os.path.dirname(__file__)


@pytest.fixture
def proxy_port(tmp_path):
    make_certs(tmp_path)
    env = {**os.environ, 'PYTHONPATH': os.pathsep.join([os.path.dirname(HERE), HERE])}
    p = subprocess.Popen([sys.executable, os.path.join(HERE, 'serve_stack.py'), str(tmp_path)], env=env,
                         stdout=subprocess.PIPE, text=True)
    try:
        yield tmp_path, int(p.stdout.readline())
    finally:
        p.kill()
        p.wait()


def test_synchronous_strategy_opens_and_closes_through_the_proxy(proxy_port):
    tmp, port = proxy_port
    ib = make_remote_ib(f'{tmp}/strategy.pem', f'{tmp}/strategy.key', f'{tmp}/proxy.pem')
    ib.connect('127.0.0.1', port, clientId=CLIENT_ID, timeout=5)
    try:
        assert ib.managedAccounts() == [ACCOUNT]
        t = ib.placeOrder(*entry(5000, 4990, 1, 3.5))
        ib.sleep(0.5)
        assert t.orderStatus.status == 'Filled' and len(t.fills) == 3
        assert {p.contract.conId: p.position for p in ib.reqPositions()} == {5000: -1, 4990: 1}
        c = ib.placeOrder(*combo_close(5000, 4990, 1, 1.0))
        ib.sleep(0.5)
        assert c.orderStatus.status == 'Filled'
        assert [f.execution.orderId for f in ib.reqExecutions()].count(c.order.orderId) == 3
    finally:
        ib.disconnect()
    assert not ib.isConnected()
