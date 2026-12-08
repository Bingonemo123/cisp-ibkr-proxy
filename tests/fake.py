"""A stand-in for IB Gateway on the proxy side, and a whole test stack: fake gateway <- proxy <- TLS <- strategy IB.

FakeGateway replaces ib_async's Client inside the proxy's IB.  It records every request and answers the way IB Gateway
does: on a later loop turn, by calling the proxy's (tapped) Wrapper with fresh copies of the objects.  Orders and
executions live in an Exchange, so a second gateway connection (a proxy restart) sees the same account.
"""
import asyncio
import copy
import dataclasses
import datetime
import itertools
import subprocess
import time

import ib_async as ia

from cisp_ibkr_proxy import client as remote, rules, server
from cisp_ibkr_proxy.config import Config, windows
from cisp_ibkr_proxy.proxy import ET, Proxy
from helpers import ACCOUNT, OPTIONS

CLIENT_ID = 45
OTHER_ACCOUNT = 'DU7654321'


def details(o: rules.Opt) -> ia.ContractDetails:
    return ia.ContractDetails(contract=ia.Contract(
        secType='OPT', conId=o.con_id, symbol=o.symbol, tradingClass=o.trading_class, right=o.right,
        strike=o.strike, multiplier=str(int(o.multiplier)), lastTradeDateOrContractMonth=o.expiry,
        exchange='SMART', currency='USD'))


class Exchange:
    def __init__(self):
        self.orders = {}            # order id -> dict(contract, order, status, filled)
        self.executions = []        # (Contract, Execution)
        self.positions = {}         # con_id -> contracts
        self.perm = itertools.count(5000)
        self.exec_ids = itertools.count(1)
        self.next_id = 100
        self.nlv = 100_000.0
        self.time = datetime.datetime(2026, 12, 8, 18, 30, tzinfo=datetime.UTC)   # of executions: today 13:30 ET


class FakeGateway:
    def __init__(self, wrapper, exchange: Exchange):
        self.wrapper, self.ex = wrapper, exchange
        self.requests = []
        self.connected = True
        self.silent = set()         # con_ids whose contract details never come (a hung lookup)
        self.lookup_delay = 0       # seconds before contract details come
        self.seq = exchange.next_id
        self.clientId, self.host, self.port = CLIENT_ID, 'fake', 0
        self.subscribed = False     # to account updates

    # -- what ib_async's IB asks of its client
    def isConnected(self):
        return self.connected

    isReady = isConnected

    def getReqId(self):
        n, self.seq = self.seq, self.seq + 1
        return n

    def updateReqId(self, m):
        self.seq = max(self.seq, m)

    def serverVersion(self):
        return 178

    def getAccounts(self):
        return [ACCOUNT, OTHER_ACCOUNT]

    def disconnect(self):
        self.connected = False

    def connectionStats(self):
        return ia.ConnectionStats(0, 0, 0, 0, 0, 0)

    def later(self, name, *args):
        args = copy.deepcopy(args)
        asyncio.get_running_loop().call_soon(lambda: getattr(self.wrapper, name)(*args))

    # -- requests
    def placeOrder(self, oid, contract, order, client=None):
        """client: another API client of the same gateway login placing its own order (not a request of ours)."""
        if client is None:
            self.requests.append(('placeOrder', oid, contract, order))
        o = self.ex.orders.get(oid)
        order = copy.deepcopy(order)
        order.orderId, order.clientId = oid, client or self.clientId
        if o is None:
            order.permId = next(self.ex.perm)
            o = self.ex.orders[oid] = dict(contract=copy.deepcopy(contract), order=order, status='Submitted', filled=0)
            self.ex.next_id = max(self.ex.next_id, oid + 1)
        else:
            order.permId = o['order'].permId
            o['order'] = order
        self.later('openOrder', oid, o['contract'], o['order'], ia.OrderState(status=o['status']))
        self.status(oid)

    def status(self, oid):
        o = self.ex.orders[oid]
        q = o['order'].totalQuantity
        self.later('orderStatus', oid, o['status'], float(o['filled']), q - o['filled'], 0.0, o['order'].permId, 0,
                   0.0, o['order'].clientId, '', 0.0)

    def cancelOrder(self, oid, manual=''):
        self.requests.append(('cancelOrder', oid))
        o = self.ex.orders.get(oid)
        if o and o['status'] not in ('Filled', 'Cancelled'):
            o['status'] = 'Cancelled'
            self.status(oid)
        elif o:
            self.later('error', oid, 10148,
                       f'OrderId {oid} that needs to be cancelled cannot be cancelled, state: {o["status"]}.', '')

    def reject(self, oid, code=201, status='Cancelled'):
        """IBKR refuses an order: an error for it, then the status (None: no status at all)."""
        self.ex.orders[oid]['status'] = status or 'Inactive'
        self.later('error', oid, code, 'Order rejected - reason: test', '')
        if status:
            self.status(oid)

    def manual_close(self, con_id, n):
        """The account holder trades in TWS: positions change, no execution reaches this client."""
        self.ex.positions[con_id] = self.ex.positions.get(con_id, 0) + n
        self.later('position', ACCOUNT, details(OPTIONS[con_id]).contract, float(self.ex.positions[con_id]), 100.0)

    def fill(self, oid, n, price=1.0):
        """IBKR fills n units of an order: one execution per option leg (and one for the combo), then the status.
        price: the combo's price per unit, paid on its SELL leg (the leg sold at the combo's BUY), 0 on the other."""
        o = self.ex.orders[oid]
        c, order = o['contract'], o['order']
        legs = [(leg.conId, leg.action) for leg in c.comboLegs] if c.secType == 'BAG' else [(c.conId, 'BUY')]
        for con_id, leg_action in legs:
            buy = (leg_action == 'BUY') == (order.action == 'BUY')
            leg = details(OPTIONS[con_id]).contract
            leg_price = abs(price) if c.secType != 'BAG' or leg_action == 'SELL' else 0.0
            self.execution(leg, oid, order, 'BOT' if buy else 'SLD', n, leg_price)
            self.ex.positions[con_id] = self.ex.positions.get(con_id, 0) + (n if buy else -n)
            self.later('position', ACCOUNT, leg, float(self.ex.positions[con_id]), 100.0)
        if c.secType == 'BAG':
            self.execution(c, oid, order, 'BOT' if order.action == 'BUY' else 'SLD', n, price)
        o['filled'] += n
        if o['filled'] >= order.totalQuantity:
            o['status'] = 'Filled'
        self.status(oid)

    def execution(self, contract, oid, order, side, n, price):
        e = ia.Execution(execId=f'0000.{next(self.ex.exec_ids)}', time=self.ex.time,
                         acctNumber=order.account, side=side, shares=float(n), price=price, permId=order.permId,
                         clientId=order.clientId, orderId=oid, orderRef=order.orderRef)   # as IBKR
        self.ex.executions.append((copy.deepcopy(contract), e))
        self.later('execDetails', -1, contract, e)
        self.later('commissionReport', ia.CommissionReport(execId=e.execId, commission=0.5, currency='USD'))

    def reqContractDetails(self, rid, contract):
        self.requests.append(('reqContractDetails', rid, contract.conId))
        o = OPTIONS.get(contract.conId)
        if contract.conId in self.silent:
            return
        if o is None:
            self.later('error', rid, 200, 'No security definition has been found for the request', '')
            return
        if self.lookup_delay:
            loop = asyncio.get_running_loop()
            loop.call_later(self.lookup_delay, self.wrapper.contractDetails, rid, details(o))
            loop.call_later(self.lookup_delay, self.wrapper.contractDetailsEnd, rid)
            return
        self.later('contractDetails', rid, details(o))
        self.later('contractDetailsEnd', rid)

    def reqExecutions(self, rid, filt):
        self.requests.append(('reqExecutions', rid, filt.acctCode, filt.clientId))
        for c, e in self.ex.executions:
            if (not filt.acctCode or e.acctNumber == filt.acctCode) and (not filt.clientId or e.clientId == filt.clientId):
                self.later('execDetails', rid, c, e)
        self.later('execDetailsEnd', rid)

    def reqPositions(self):
        self.requests.append(('reqPositions',))
        for con_id, q in self.ex.positions.items():
            self.later('position', ACCOUNT, details(OPTIONS[con_id]).contract, float(q), 100.0)
        self.later('position', OTHER_ACCOUNT, details(OPTIONS[5000]).contract, -50.0, 100.0)
        self.later('positionEnd')

    def reqOpenOrders(self, every_client=False):
        self.requests.append(('reqAllOpenOrders' if every_client else 'reqOpenOrders',))
        for oid, o in self.ex.orders.items():
            if o['status'] not in ('Filled', 'Cancelled') and (every_client or o['order'].clientId == self.clientId):
                self.later('openOrder', oid, o['contract'], o['order'], ia.OrderState(status=o['status']))
                self.status(oid)
        self.later('openOrderEnd')

    def reqAllOpenOrders(self):
        self.reqOpenOrders(every_client=True)

    def reqCompletedOrders(self, api_only):
        self.requests.append(('reqCompletedOrders', api_only))
        for o in self.ex.orders.values():
            if o['status'] in ('Filled', 'Cancelled'):
                self.later('completedOrder', o['contract'], o['order'], ia.OrderState(status=o['status']))
        self.later('completedOrdersEnd')

    def reqAccountUpdates(self, subscribe, account):
        self.requests.append(('reqAccountUpdates', subscribe, account))
        if self.subscribed:                 # as IBKR: a second subscription on one connection gets no answer at all
            return
        self.subscribed = True
        self.later('updateAccountValue', 'NetLiquidation', str(self.ex.nlv), 'USD', account)
        self.later('updatePortfolio', ia.Contract(secType='STK', conId=756733, symbol='SPY', currency='USD'),
                   10.0, 600.0, 6000.0, 590.0, 100.0, 0.0, account)
        self.later('updateAccountValue', 'NetLiquidation', '1', 'USD', OTHER_ACCOUNT)
        self.later('accountDownloadEnd', account)

    def reqAccountUpdatesMulti(self, rid, account, model, ledger):
        self.requests.append(('reqAccountUpdatesMulti', rid, account))
        self.later('accountUpdateMulti', rid, account, model, 'NetLiquidation', str(self.ex.nlv), 'USD')
        self.later('accountUpdateMultiEnd', rid)

    def cancelAccountUpdatesMulti(self, rid):
        self.requests.append(('cancelAccountUpdatesMulti', rid))

    def reqCurrentTime(self):
        self.requests.append(('reqCurrentTime',))
        self.later('currentTime', int(time.time()))

    def sent(self, name):
        return [r for r in self.requests if r[0] == name]


def make_certs(tmp):
    for name in ('proxy', 'strategy', 'stranger'):
        subprocess.run(['openssl', 'req', '-x509', '-newkey', 'ec', '-pkeyopt', 'ec_paramgen_curve:prime256v1',
                        '-nodes', '-days', '2', '-subj', f'/CN={name}', '-keyout', f'{tmp}/{name}.key',
                        '-out', f'{tmp}/{name}.pem'], check=True, capture_output=True)


class Clock:
    def __init__(self, hhmmss='13:30:00'):
        self.set(hhmmss)

    def set(self, hhmmss):
        self.t = datetime.datetime.combine(datetime.date(2026, 12, 8), datetime.time.fromisoformat(hhmmss), ET)

    def __call__(self):
        return self.t


class Stack:
    """Fake gateway <- proxy (with its TLS server) <- strategy IB.  Use: async with Stack(tmp) as s: ..."""

    def __init__(self, tmp, exchange=None, **cfg):
        self.tmp, self.ex = tmp, exchange or Exchange()
        self.cfg = dataclasses.replace(Config(
            account=ACCOUNT, ib_host='-', ib_port=0, client_id=CLIENT_ID, listen_port=0,
            tls_cert=f'{tmp}/proxy.pem', tls_key=f'{tmp}/proxy.key', strategy_cert=f'{tmp}/strategy.pem',
            day_cap=0.15, max_contracts=5, loss_budget=None, start_equity=None,
            windows=tuple(windows('13:29:30-13:32:00,13:59:30-14:02:00')), switch_file=f'{tmp}/closing-only',
            log_file='-'), **cfg)
        self.events = []
        self.clock = Clock()
        self.arrived = 0            # bursts of callbacks that reached a strategy IB

    def log(self, event, **fields):
        self.events.append((event, fields))

    def logged(self, event):
        return [f for e, f in self.events if e == event]

    async def start_proxy(self):
        self.gib = ia.IB()
        self.gw = FakeGateway(self.gib.wrapper, self.ex)
        self.gib.client = self.gw
        self.proxy = Proxy(self.cfg, self.gib, self.log, now=self.clock)
        self.gib.wrapper.clientId = CLIENT_ID
        # what ib_async's IB.connectAsync does on the proxy side, against the fake
        await self.gib.reqPositionsAsync()
        await self.gib.reqOpenOrdersAsync()
        await self.gib.reqAccountUpdatesAsync(ACCOUNT)
        await self.gib.reqExecutionsAsync()
        await self.proxy.rebuild()

    async def __aenter__(self):
        await self.start_proxy()
        self.server = await server.serve(self.proxy, self.cfg, self.log, host='127.0.0.1')
        self.port = self.server.sockets[0].getsockname()[1]
        self.ib = await self.strategy()
        return self

    async def strategy(self, cert='strategy', client_id=CLIENT_ID):
        ib = remote.make_remote_ib(f'{self.tmp}/{cert}.pem', f'{self.tmp}/{cert}.key', f'{self.tmp}/proxy.pem')
        await ib.connectAsync('127.0.0.1', self.port, clientId=client_id, timeout=5)
        ib.updateEvent += self._arrive
        return ib

    def _arrive(self):
        self.arrived += 1

    async def __aexit__(self, *exc):
        self.ib.disconnect()
        self.server.close()
        await asyncio.sleep(0.05)

    async def settle(self, seconds=0.05):
        """Let the callbacks of the last request travel: fake gateway -> proxy -> TLS -> strategy.  Waits `seconds`,
        then on while callbacks still arrive (a slow machine, or tests under coverage or mutmut)."""
        await asyncio.sleep(seconds)
        for _ in range(40):
            n = self.arrived
            await asyncio.sleep(0.03)
            if self.arrived == n:
                return
