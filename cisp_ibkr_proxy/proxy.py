"""The proxy: it holds the only connection to the account's IB Gateway, lets through the requests in wire.OPS that
the rules allow, and passes back, unchanged, the callbacks about this account and this API client's orders.

Orders: the proxy never forwards the strategy's own Contract and Order objects.  It builds a fresh order from the
fields the rules checked (fresh()), so no other field of an ib_async Order can reach IBKR.

Ids: at each strategy login the proxy hands over the next id IBKR will accept, so the strategy side numbers its orders
and requests exactly as ib_async would: one id after another.  Every id the strategy uses may be at most SLACK above
the highest it has used, and a new order id must be above every order id sent before, so a strategy cannot run the
ids up to IBKR's limit.  The proxy's own lookups use ids from INTERNAL upward, which never meet the strategy's.
"""
import asyncio
import datetime
import itertools
import re
import uuid
from zoneinfo import ZoneInfo

import ib_async as ia

from . import rules, wire
from .book import Book, Rec

ET = ZoneInfo('America/New_York')
INTERNAL = 2_000_000_000            # the proxy's own request ids
SLACK = 100                         # how far above the highest id the strategy has used its next id may be
REFUSED = 10901                     # error code of a refused new order (not used by IBKR): ib_async marks it Cancelled
REFUSED_CHANGE = 321                # a refused change: IBKR's code for a rejected modify; the order stays live
LOOKUP_TIMEOUT = 5                  # seconds to wait for IBKR's contract details
CANCEL_RETRY = 5                    # seconds before a cancel of an open still working is sent again (then 10, 20, ...)
POSITION_WAIT = 2                   # seconds a close may wait for IBKR's position report to catch up with its fills
REQ_ID_CALLBACKS = {'execDetails', 'execDetailsEnd', 'contractDetails', 'contractDetailsEnd', 'accountUpdateMulti',
                    'accountUpdateMultiEnd'}
END = {'execDetailsEnd', 'contractDetailsEnd'}       # account updates (multi) go on until cancelled
FINAL = re.compile(r'state: (Cancelled|ApiCancelled|Filled|Inactive)\b')   # in error 10148's text
CONTRACT_FIELDS = ('conId', 'symbol', 'secType', 'lastTradeDateOrContractMonth', 'strike', 'right', 'multiplier',
                   'exchange', 'currency', 'localSymbol', 'tradingClass')

REQ = 'request id'                  # an int in [0, INTERNAL)
ANSWERED = ('reqExecutions', 'reqContractDetails', 'reqAccountUpdatesMulti')   # requests the strategy waits on by id
ARGS = {                            # the arguments of every request, as ib_async's Client takes them
    'placeOrder': (int, ia.Contract, ia.Order),
    'cancelOrder': (int, str),                                  # (order id, manualCancelOrderTime)
    'reqExecutions': (REQ, ia.ExecutionFilter),
    'reqPositions': (),
    'reqOpenOrders': (),
    'reqAllOpenOrders': (),
    'reqCompletedOrders': (bool,),                              # (apiOnly)
    'reqAccountUpdates': (bool, str),                           # (subscribe, account)
    'reqAccountUpdatesMulti': (REQ, str, str, bool),            # (req id, account, modelCode, ledgerAndNLV)
    'cancelAccountUpdatesMulti': (REQ,),
    'reqContractDetails': (REQ, ia.Contract),
    'reqCurrentTime': (),
}


def args_ok(op, args) -> bool:
    spec = ARGS[op]
    return len(args) == len(spec) and all(
        type(a) is int and 0 <= a < INTERNAL if t is REQ else
        type(a) is t if t in (int, str, bool) else
        isinstance(a, t) for a, t in zip(args, spec))


def opt_from(details) -> rules.Opt:
    c = details.contract
    return rules.Opt(c.conId, c.symbol, c.tradingClass, c.lastTradeDateOrContractMonth[:8], c.right, float(c.strike),
                     float(c.multiplier or 0))


def plain_contract(c):
    """A Contract for a contract-details lookup with only its describing fields, or None when one is not plain."""
    if not all(type(getattr(c, k)) in (str, int, float) for k in CONTRACT_FIELDS):
        return None
    return ia.Contract(**{k: getattr(c, k) for k in CONTRACT_FIELDS})


def fresh(contract, order, account):
    """The order the proxy sends: only the fields the rules checked, written the way the strategy wrote them (same
    action, same legs in the same order), so its own ib_async sees the order it placed."""
    if contract.secType == 'BAG':
        c = ia.Contract(secType='BAG', symbol='SPX', exchange='SMART', currency='USD', comboLegs=[
            ia.ComboLeg(conId=leg.conId, ratio=1, action=leg.action, exchange='SMART') for leg in contract.comboLegs])
    else:
        c = ia.Contract(secType='OPT', conId=contract.conId, exchange='SMART', currency='USD')
    o = ia.Order(action=order.action, totalQuantity=int(order.totalQuantity), orderType='LMT',
                 lmtPrice=float(order.lmtPrice), tif='DAY', account=account, orderRef=order.orderRef)
    return c, o


class Proxy:
    def __init__(self, cfg, ib: ia.IB, log, now=lambda: datetime.datetime.now(ET)):
        self.cfg, self.ib, self.log, self.now = cfg, ib, log, now
        self.client = None              # the strategy link: object with send(batch) and close()
        self.client_reqs = set()        # request keys the strategy is waiting on (req ids, 'completedOrders')
        self.multi = set()              # the strategy's account-update subscriptions (req ids)
        self.first_id = INTERNAL        # the first id of the current strategy session
        self.high = 0                   # the highest id the strategy has used, in any session
        self.last_order = 0             # the highest order id sent to IBKR
        self.placing = asyncio.Lock()   # one order at a time: a judgement must not interleave with another's
        self.internal = itertools.count(INTERNAL)
        self.batch = None
        self.synced = False             # True once the book is rebuilt after a gateway (re)connect
        self._new_day(None)
        self._tap()

    def _new_day(self, day):
        """Everything that lasts one New York day (the options of yesterday have settled)."""
        self.day, self.book, self.start_nlv = day, Book(), None
        self.options = {}               # con_id -> rules.Opt, from contract details the proxy asked for itself
        self.cancel_sent = {}           # order id -> (time of the last cancel, cancels sent)
        self.abandoned = set()          # order ids IBKR rejected or made Inactive: cancelled once, to make them final
        self.perm_ids = set()           # IBKR's permanent ids of this client's orders (completed orders carry no other)
        self.sent_execs = set()         # execution ids passed to the strategy (their commission reports follow)

    # ------------------------------------------------------------------ IBKR callbacks
    def _tap(self):
        w = self.ib.wrapper
        for name in wire.CALLBACKS:
            orig = getattr(w, name)

            def tapped(*args, _orig=orig, _name=name):
                out = self._outgoing(_name, args)          # before ib_async may change the arguments
                try:
                    _orig(*args)
                except Exception as e:
                    # ib_async keeps no result list for a request only the strategy made: KeyError, harmless
                    if not (isinstance(e, KeyError) and _name in ('contractDetails', 'completedOrder')):
                        self.log('wrapper_error', callback=_name, error=repr(e))
                self._observe(_name, args)
                if out is not None:
                    self._push(out)
            setattr(w, name, tapped)

    def _outgoing(self, name, args):
        """The callback as it goes to the strategy, or None when it is not the strategy's to see."""
        if self.client is None:
            return None
        try:
            return self._filter(name, args)
        except Exception as e:                              # e.g. an order with fields the wire cannot carry
            self.log('callback_not_sent', callback=name, error=repr(e))
            return None

    def _ours(self, name, args) -> bool:
        """False for a callback about another account, or about the orders of another API client."""
        cid, acct = self.cfg.client_id, self.cfg.account
        if name == 'openOrder':             # (orderId, contract, order, orderState)
            return args[2].clientId == cid and args[2].account == acct
        if name == 'orderStatus':           # (orderId, status, filled, remaining, avgFillPrice, permId, parentId,
            return args[8] == cid           #  lastFillPrice, clientId, whyHeld, mktCapPrice)
        if name == 'execDetails':           # (reqId, contract, execution)
            return args[2].clientId == cid and args[2].acctNumber == acct
        if name == 'commissionReport':      # (commissionReport): no account, follows the execDetails it belongs to
            return args[0].execId in self.sent_execs
        if name == 'completedOrder':        # (contract, order, orderState): no client id or order id, only permId
            return args[1].account == acct and args[1].permId in self.perm_ids
        if name == 'position':              # (account, contract, position, avgCost)
            return args[0] == acct
        if name in ('updateAccountValue', 'updatePortfolio'):     # (..., accountName)
            return args[-1] == acct
        if name == 'accountUpdateMulti':    # (reqId, account, modelCode, key, value, currency)
            return args[1] == acct
        return True

    def _filter(self, name, args):
        if not self._ours(name, args):
            return None
        if name in REQ_ID_CALLBACKS and not (name == 'execDetails' and args[0] == -1):
            if args[0] not in self.client_reqs:
                return None
            if name in END:
                self.client_reqs.discard(args[0])
        elif name in ('completedOrder', 'completedOrdersEnd'):
            if 'completedOrders' not in self.client_reqs:
                return None
            if name == 'completedOrdersEnd':
                self.client_reqs.discard('completedOrders')
        elif name == 'error':               # (reqId, errorCode, errorString, advancedOrderRejectJson)
            req = args[0]
            if not (req == -1 or req in self.client_reqs or req in self.book.recs):
                return None
            self.client_reqs.discard(req)
        out = [name, wire.enc(list(args))]
        if name == 'execDetails':
            self.sent_execs.add(args[2].execId)
        return out

    def _push(self, item):
        """Callbacks of one burst from IBKR go out together, in IBKR's order."""
        if self.batch is None:
            self.batch = []
            asyncio.get_running_loop().call_soon(self._flush)
        self.batch.append(item)

    def _flush(self):
        batch, self.batch = self.batch, None
        if batch and self.client is not None:
            self.client.send(batch)

    def _observe(self, name, args):
        cid, acct = self.cfg.client_id, self.cfg.account
        if name == 'orderStatus' and args[8] == cid:
            self.book.on_status(args[0], args[1], args[2])
            self._perm(args[5])
            if args[1] == 'Inactive':
                self._abandon(args[0], 'Inactive')
        elif name == 'openOrder' and args[2].clientId == cid:
            self._perm(args[2].permId)
        elif name == 'execDetails' and args[1].secType == 'OPT':
            e = args[2]
            if e.clientId == cid and e.acctNumber == acct:
                self.book.on_fill(e.orderId, e.execId, args[1].conId, e.shares)
        elif name == 'contractDetails' and args[0] >= INTERNAL:
            self._remember(args[1])
        elif name == 'error' and args[0] in self.book.recs:
            oid, code = args[0], args[1]
            if code in (201, 202, 203):
                self.log('ibkr_error', order_id=oid, code=code, msg=args[2])
            if code == 201:                                 # rejected: a final status may never come
                self._abandon(oid, 'rejected')
            elif code == 10147 or (code == 10148 and FINAL.search(args[2])):    # a cancel found it gone or final
                self.book.recs[oid].done = True

    def _perm(self, perm_id):
        if perm_id:                                     # 0 until IBKR has accepted the order
            self.perm_ids.add(perm_id)

    def _abandon(self, oid, why):
        """An order of the book IBKR rejected or made Inactive: one cancel, so that IBKR's answer makes it final and
        its reservation (a close) or its room under the cap (an open) is freed."""
        r = self.book.recs.get(oid)
        if r is None or r.done or oid in self.abandoned:
            return
        self.abandoned.add(oid)
        self.ib.client.cancelOrder(oid, '')
        self.log('abandon', order_id=oid, why=why)

    def _remember(self, details):
        if details.contract.secType == 'OPT':
            self.options[details.contract.conId] = opt_from(details)

    # ------------------------------------------------------------------ the strategy link
    def ready(self) -> bool:
        return self.synced and self.ib.isConnected()

    def attach(self, client, hello: dict) -> dict:
        """A strategy login.  Raises ValueError when it is refused.  A new login replaces the old one."""
        if hello.get('version') != wire.VERSION:
            raise ValueError(f'wire version {hello.get("version")!r} is not {wire.VERSION}')
        if hello.get('client_id') != self.cfg.client_id:
            raise ValueError(f'client id {hello.get("client_id")!r} is not the proxy\'s {self.cfg.client_id} '
                             '(orders are matched by client id: both sides must use the same)')
        if not self.ready():
            raise ValueError('the proxy is not connected to the gateway yet')
        if self.placing.locked():           # its order id is not settled yet
            raise ValueError('an order is being judged: log in again in a few seconds')
        if self.client is not None:
            self.detach(self.client, 'replaced by a new strategy login')
        self.client, self.client_reqs = client, set()
        base = max(self.ib.client.getReqId(), self.last_order + 1, self.high + 1)   # never an id an old session used
        self.first_id, self.high = base, base - 1
        info = dict(version=wire.VERSION, session=uuid.uuid4().hex, accounts=[self.cfg.account], next_id=base,
                    server_version=self.ib.client.serverVersion())
        self.log('strategy_connected', next_id=base)
        return info

    def detach(self, client, why):
        if client is not self.client:
            return
        self.client = None
        client.close()
        for rid in self.multi:                          # subscriptions die with the session, as with a gateway
            if self.ib.isConnected():
                self.ib.client.cancelAccountUpdatesMulti(rid)
        self.multi = set()
        self.log('strategy_disconnected', why=why)      # working orders stay, as with a gateway; tick() still cancels
                                                        # opens at the end of each window

    async def handle(self, op, args):
        if op not in ARGS or not args_ok(op, args):
            self.refuse_request(op, args)
            return
        acct = self.cfg.account
        if op in ANSWERED:
            if args[0] > self.high + SLACK:
                self.refuse_request(op, args, why=f'request id more than {SLACK} above the last')
                return
            self.high = max(self.high, args[0])
        if op == 'placeOrder':
            async with self.placing:
                await self.place(*args)
            return
        if op == 'cancelOrder':
            if args[0] not in self.book.recs:
                self.refuse_request(op, args, why='not an order of this proxy today', order_id=args[0])
                return
            self.ib.client.cancelOrder(args[0], '')
            self.log('cancel', order_id=args[0])
            return
        if op == 'reqAccountUpdates':
            if args != [True, acct]:                                # the proxy's own account values come from it
                self.refuse_request(op, args)
            else:
                self._send_account()
            return
        if op == 'reqAccountUpdatesMulti':
            if args[1] != acct:
                self.refuse_request(op, args)
                return
            self.client_reqs.add(args[0])
            self.multi.add(args[0])
        elif op == 'cancelAccountUpdatesMulti':
            if args[0] not in self.multi:
                self.refuse_request(op, args)
                return
            self.client_reqs.discard(args[0])
            self.multi.discard(args[0])
        elif op == 'reqExecutions':
            self.client_reqs.add(args[0])
            args = [args[0], ia.ExecutionFilter(clientId=self.cfg.client_id, acctCode=acct)]
        elif op == 'reqContractDetails':
            c = plain_contract(args[1])
            if c is None:
                self.refuse_request(op, args)
                return
            self.client_reqs.add(args[0])
            args = [args[0], c]
        elif op == 'reqCompletedOrders':
            self.client_reqs.add('completedOrders')
        elif op == 'reqAllOpenOrders':
            op = 'reqOpenOrders'            # this client's orders only (reqAllOpenOrders lists every client's)
        getattr(self.ib.client, op)(*args)

    def refuse_request(self, op, args, **why):
        """Log a refused request.  One the strategy waits on by request id is answered with an error, so its call
        ends at once instead of after its timeout."""
        self.log('refused_request', op=str(op), args=repr(args), **why)
        if op in ANSWERED and args and type(args[0]) is int:
            self._push(['error', wire.enc([args[0], REFUSED, f"proxy refused the request: {why.get('why', op)}", ''])])

    def _send_account(self):
        """Answer a strategy's account subscription from the proxy's own.  IBKR sends a subscription's values once per
        connection and ignores a second request on it, so the strategy's login would wait for its whole timeout."""
        acct = self.cfg.account
        for v in self.ib.accountValues(acct):
            if not v.modelCode:                         # values of reqAccountUpdatesMulti carry a model code
                self._push(['updateAccountValue', wire.enc([v.tag, v.value, v.currency, acct])])
        for i in self.ib.portfolio(acct):
            self._push(['updatePortfolio', wire.enc([i.contract, i.position, i.marketPrice, i.marketValue, i.averageCost,
                                                     i.unrealizedPNL, i.realizedPNL, acct])])
        self._push(['accountDownloadEnd', wire.enc([acct])])

    # ------------------------------------------------------------------ orders
    async def place(self, order_id, contract, order):
        self.roll()
        old = self.book.recs.get(order_id)
        if old is None:
            if not max(self.first_id, self.last_order + 1) <= order_id <= self.high + SLACK:
                return self._refuse(order_id, old, f'order id {order_id} is not one this session may use next', order)
            self.high = max(self.high, order_id)
        m = rules.shape(contract, order, self.cfg.account)    # before asking IBKR about any contract
        if isinstance(m, rules.Verdict):
            return self._refuse(order_id, old, m.reason, order)
        await self.lookup(m)
        v = self._judge(order_id, old, contract, order)
        if v.ok and v.kind == 'close' and old is None and self._unexplained(m):
            for _ in range(int(POSITION_WAIT * 10)):             # IBKR's position report may lag its executions
                await asyncio.sleep(0.1)
                if not self._unexplained(m):
                    break
            v = self._judge(order_id, old, contract, order)
            if v.ok and v.kind == 'close' and self._unexplained(m):
                v = rules.refuse('the account holds these options in other amounts than the proxy\'s book (traded '
                                 f'by hand?), {{con_id: (account, book)}}: {self._unexplained(m)}; close them by hand')
        if not v.ok:
            return self._refuse(order_id, old, v.reason, order, m)
        c, o = fresh(contract, order, self.cfg.account)
        self.ib.client.placeOrder(order_id, c, o)
        if old is None:
            self.last_order = order_id
            self.book.add(order_id, Rec(v.kind, v.pair, v.short, v.qty, v.loss / v.qty if v.kind == 'open' else 0.0,
                                        contract=c, order=o))
        else:
            old.contract, old.order = c, o
            if v.kind == 'open':
                old.loss_unit = max(old.loss_unit, v.loss / v.qty)
        self.log('allowed', kind=v.kind, change=old is not None, loss=round(v.loss), **self._fields(order_id, o, m))

    def _judge(self, order_id, old, contract, order) -> rules.Verdict:
        if old is None:
            pairs, shorts = self.book.closable()
            return rules.judge(contract, order, self.options, pairs, shorts, self.book.committed(), self.limits())
        pairs, _ = self.book.closable(exclude=order_id)
        return rules.judge_change(old, contract, order, self.options, pairs, self.book.committed(exclude=order_id),
                                  self.limits())

    def _refuse(self, order_id, old, reason, order, legs=()):
        code = REFUSED if old is None else REFUSED_CHANGE
        self._push(['error', [order_id, code, f'proxy refused: {reason}', '']])
        self.log('REFUSED', reason=reason, change=old is not None, **self._fields(order_id, order, legs))

    def _fields(self, order_id, order, legs):
        return dict(order_id=order_id, action=order.action, qty=order.totalQuantity, lmt=order.lmtPrice,
                    legs=[(c, self._describe(c)) for c in legs], ref=order.orderRef)

    def _describe(self, con_id):
        o = self.options.get(con_id)
        return f'{o.trading_class} {o.expiry} {o.right} {o.strike:g}' if o else '?'

    async def lookup(self, con_ids):
        """IBKR's own description of every contract not yet known (a missing one stays unknown: refused)."""
        for con_id in con_ids:
            if con_id in self.options:
                continue
            rid = next(self.internal)
            future = self.ib.wrapper.startReq(rid)
            self.ib.client.reqContractDetails(rid, ia.Contract(conId=con_id))
            try:
                for d in await asyncio.wait_for(future, LOOKUP_TIMEOUT):
                    self._remember(d)
            except Exception as e:
                self.log('lookup_failed', con_id=con_id, error=f'{type(e).__name__}: {e}')

    # ------------------------------------------------------------------ limits, time, cancels
    def nlv(self):
        for v in self.ib.accountValues(self.cfg.account):
            if v.tag == 'NetLiquidation' and v.currency == 'USD':
                try:
                    return float(v.value)
                except ValueError:
                    return None
        return None

    def opening_allowed(self) -> bool:
        t = self.now().time()
        return not self.cfg.switch_on() and any(a <= t < b for a, b in self.cfg.windows)

    def limits(self) -> rules.Limits:
        nlv = self.nlv()
        if self.start_nlv is None:
            self.start_nlv = nlv
        cap = 0.0 if self.start_nlv is None or nlv is None else self.cfg.day_cap * self.start_nlv
        if self.cfg.loss_budget is not None:
            spent = 0.0 if nlv is None else max(0.0, self.cfg.start_equity - nlv)
            cap = min(cap, self.cfg.loss_budget - spent)
        return rules.Limits(self.cfg.account, self.now().strftime('%Y%m%d'), self.opening_allowed(), cap,
                            self.cfg.max_contracts)

    def roll(self):
        today = self.now().date()
        if self.day != today:
            self._new_day(today)

    def cancel_opens(self, why):
        """Cancel every open still working; a cancel with no effect yet is sent again after 5, 10, 20, ... s."""
        now = self.now()
        for oid, r in self.book.recs.items():
            if r.kind != 'open' or r.done:
                continue
            last, n = self.cancel_sent.get(oid, (None, 0))
            if last is None or (now - last).total_seconds() >= CANCEL_RETRY * 2 ** (n - 1):
                self.cancel_sent[oid] = (now, n + 1)
                self.ib.client.cancelOrder(oid, '')
                self.log('self_cancel', order_id=oid, why=why, attempt=n + 1)

    def tick(self):
        """Once a second: an open still working outside the windows or with the switch on is cancelled."""
        self.roll()
        if not self.opening_allowed():
            self.cancel_opens('outside the opening windows or the closing-only switch is on')

    # ------------------------------------------------------------------ start-up
    def gateway_lost(self):
        self.synced = False
        if self.client is not None:
            self.detach(self.client, 'the proxy lost its gateway connection')

    async def rebuild(self):
        """After (re)connecting to the gateway: today's book from IBKR's executions and open orders of this client."""
        self.synced = False
        self._new_day(self.now().date())
        while True:                                   # again if executions arrived during the contract lookups
            fills, orders, cash, units, working = self._gather()
            await self.lookup({c for m in orders.values() for c in m})
            if len(self._fills()) == len(fills):
                break
        for oid, m in orders.items():
            t = working.get(oid)
            rec = self._rebuilt(m, t, cash.get(oid, 0.0), units.get(oid, 0))
            if rec is None:
                self.log('rebuild_unknown_order', order_id=oid, why='not a spread or a close of one')
                continue
            self.book.add(oid, rec)
            for f in fills:
                if f.execution.orderId == oid:
                    self.book.on_fill(oid, f.execution.execId, f.contract.conId, f.execution.shares)
        self.last_order = max([self.last_order, *self.book.recs])
        self.log('rebuilt', orders=len(self.book.recs), spreads={str(k): v for k, v in self.book.open.items()})
        odd = self._unexplained()
        if odd:
            raise RuntimeError('the account holds SPXW options expiring today that the proxy\'s own orders do not '
                               f'explain, {{con_id: (account, book)}}: {odd}')
        self.synced = True

    def _fills(self):
        """Today's executions of this client's option orders in the account, oldest first."""
        cid, acct = self.cfg.client_id, self.cfg.account
        return sorted((f for f in self.ib.fills() if f.contract.secType == 'OPT' and f.execution.clientId == cid
                       and f.execution.acctNumber == acct and f.execution.time.astimezone(ET).date() == self.day),
                      key=lambda f: f.execution.time)

    def _gather(self):
        """(fills, {order id: {con_id: contracts}}, {order id: points received}, {order id: spreads executed},
        {order id: working trade}) for rebuild()."""
        cid, acct = self.cfg.client_id, self.cfg.account
        fills, orders, cash = self._fills(), {}, {}
        for f in fills:
            e, m = f.execution, orders.setdefault(f.execution.orderId, {})
            sign = 1 if e.side == 'BOT' else -1
            m[f.contract.conId] = m.get(f.contract.conId, 0) + sign * e.shares
            cash[e.orderId] = cash.get(e.orderId, 0.0) - sign * e.price * e.shares
            self._perm(e.permId)
        units = {oid: min(abs(q) for q in m.values()) for oid, m in orders.items()}     # spreads executed so far
        working = {t.order.orderId: t for t in self.ib.openTrades()
                   if t.order.clientId == cid and t.order.account == acct}
        for oid, t in working.items():
            self._perm(t.order.permId)
            m = rules.moves(t.contract, t.order)
            if isinstance(m, str):
                self.log('rebuild_unknown_order', order_id=oid, why=m)
                continue
            orders[oid] = m                           # a working order is judged at its full size
        return fills, orders, cash, units, working

    def _unexplained(self, con_ids=None):
        """{con_id: (account position, book position)} where the two differ, for today's SPXW options (or only for
        con_ids).  They differ when someone traded these options outside the proxy, e.g. by hand in TWS."""
        today = self.day.strftime('%Y%m%d')
        held = {p.contract.conId: p.position for p in self.ib.positions(self.cfg.account)
                if p.contract.secType == 'OPT' and p.contract.tradingClass == 'SPXW'
                and p.contract.lastTradeDateOrContractMonth[:8] == today}
        book = {}
        for (s, b), (qs, qb) in self.book.open.items():
            book[s] = book.get(s, 0) - qs
            book[b] = book.get(b, 0) + qb
        cs = held.keys() | book.keys() if con_ids is None else con_ids
        return {c: (held.get(c, 0), book.get(c, 0)) for c in cs if held.get(c, 0) != book.get(c, 0)}

    def _rebuilt(self, m, trade, cash, units):
        """The Rec of an order found at start-up: working (trade) or finished (only its fills, m and cash).
        cash: points received for its executions so far, units: spreads executed so far."""
        if any(c not in self.options for c in m):
            return None
        pairs, shorts = self.book.closable()
        close = rules.closing(m, pairs, shorts)
        qty = int(trade.order.totalQuantity) if trade else int(max(abs(q) for q in m.values()))
        known = dict(filled=float(trade.orderStatus.filled) if trade else float(qty), done=trade is None,
                     contract=trade.contract if trade else None, order=trade.order if trade else None)
        if close:
            return Rec('close', close[0], close[1], qty, **known)
        s = rules.split(m)
        if s and rules.credit_spread(self.options[s[0]], self.options[s[1]]):
            credit = cash / qty if trade is None else rules.credit(trade.order)
            if trade is not None and units:                  # re-priced after a part filled: the worse of the two
                credit = min(credit, cash / units)
            return Rec('open', (s[0], s[1]), None, qty, (rules.width(s[:2], self.options) - credit) * 100, **known)
        return None
