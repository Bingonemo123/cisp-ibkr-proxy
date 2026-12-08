"""The proxy's rules: which orders may reach the account.  Pure functions, no I/O.

The proxy keeps its own book of the spreads it let through (book.py).  An order is:
  - a CLOSE if it reverses spreads in that book: the whole spread (buy back the option sold, sell the option bought),
    or only the option sold (buy it back).  Never more than the book holds after the closes already working.
    Closes are always allowed: a refused close would leave a losing position open.
  - an OPEN if it is a credit spread on SPXW options expiring today: one option sold, one bought further from the
    money, same type, same quantity.  Opens are allowed only inside an opening window, with the closing-only switch
    off, at most `max_contracts`, and only while the day's total maximum loss stays within the cap.
Anything else is refused.  The book is per spread, not per contract, because IBKR nets positions per contract: two
spreads that share a strike would otherwise make a genuine close look like a new position.

Only the fields checked here reach IBKR: the proxy sends a fresh order built from them (proxy.fresh), never the
strategy's own objects.
"""
import math
from dataclasses import dataclass

SIGN = {'BUY': 1, 'SELL': -1}
MAX_REF = 100               # characters of orderRef
# Fields the proxy never sends, whose silent loss would change what the strategy asked for: refused unless default.
NOT_SENT = {'whatIf': False, 'transmit': True, 'parentId': 0, 'ocaGroup': '', 'conditions': [], 'algoStrategy': '',
            'goodAfterTime': '', 'goodTillDate': ''}


@dataclass(frozen=True)
class Opt:
    """An option as IBKR's own contract details describe it (looked up by the proxy, never taken from the order)."""
    con_id: int
    symbol: str
    trading_class: str
    expiry: str             # YYYYMMDD
    right: str              # 'C' or 'P'
    strike: float
    multiplier: float


@dataclass(frozen=True)
class Limits:
    account: str
    today: str              # YYYYMMDD, New York date
    opening_allowed: bool   # inside an opening window and the closing-only switch is off
    day_cap: float          # dollars: the most that all of today's opens together may lose
    max_contracts: int      # per order


@dataclass(frozen=True)
class Verdict:
    ok: bool
    kind: str = ''          # 'open' or 'close' when ok
    reason: str = ''
    pair: tuple = None      # (sold con_id, bought con_id): the spread opened, or the spread the close reverses
    short: int = None       # a close of the sold option alone: its con_id
    qty: int = 0
    loss: float = 0.0       # an open's maximum loss in dollars, at its limit price


def refuse(reason: str) -> Verdict:
    return Verdict(False, reason=reason)


def moves(contract, order):
    """{con_id: signed contracts} the order adds to the account, or a str saying why it cannot be read."""
    if order.action not in SIGN:
        return f'order action {order.action!r} is not BUY or SELL'
    qty = order.totalQuantity
    if not (type(qty) in (int, float) and math.isfinite(qty) and qty == int(qty) and qty > 0):
        return f'quantity {qty!r} is not a whole number above zero'
    if contract.secType == 'BAG':
        legs = [(leg.conId, leg.ratio, leg.action) for leg in contract.comboLegs]
        if len(legs) != 2:
            return 'a combo has two options (one option alone is sent as an option)'
    elif contract.secType == 'OPT':
        legs = [(contract.conId, 1, 'BUY')]
    else:
        return f'contract type {contract.secType!r} is not an option or an option combo'
    out = {}
    for con_id, ratio, action in legs:
        if not (type(con_id) is int and con_id > 0) or ratio != 1 or action not in SIGN:
            return 'every combo leg must have a contract id, ratio 1 and action BUY or SELL'
        if con_id in out:
            return 'a contract appears twice in the combo'
        out[con_id] = int(qty) * SIGN[action] * SIGN[order.action]
    return out


def shape(contract, order, account):
    """Everything about an order that needs no contract details: {con_id: contracts} or a refusal.  Checked before
    the proxy asks IBKR about any contract."""
    if order.account != account:
        return refuse(f'account {order.account!r} is not {account}')
    if order.orderType != 'LMT' or order.tif != 'DAY':
        return refuse('only DAY limit orders are allowed')
    p = order.lmtPrice
    if not (type(p) in (int, float) and math.isfinite(p) and abs(p) < 1e4):
        return refuse(f'limit price {p!r} is not a plain price')
    ref = order.orderRef
    if not (isinstance(ref, str) and len(ref) <= MAX_REF and all(' ' <= ch <= '~' for ch in ref)):
        return refuse(f'orderRef must be printable ASCII of at most {MAX_REF} characters')
    for k, default in NOT_SENT.items():
        if getattr(order, k) != default:
            return refuse(f'{k} is not supported (it must be {default!r})')
    m = moves(contract, order)
    return refuse(m) if isinstance(m, str) else m


def known_legs(m: dict, options: dict, today: str):
    """None when every leg is an SPXW option expiring today, else a refusal."""
    for con_id in m:
        o = options.get(con_id)
        if o is None:
            return refuse(f'contract {con_id} is unknown')
        if (o.symbol, o.trading_class, o.multiplier) != ('SPX', 'SPXW', 100) or o.right not in ('C', 'P'):
            return refuse(f'contract {con_id} is not an SPXW option')
        if o.expiry != today:
            return refuse(f'contract {con_id} expires {o.expiry}, not today')
    return None


def split(m: dict):
    """(sold con_id, bought con_id, quantity) of a two-leg order that sells one option and buys another in the same
    quantity, else None."""
    if len(m) != 2:
        return None
    (sold, q_sold), (bought, q_bought) = sorted(m.items(), key=lambda kv: kv[1])
    return (sold, bought, q_bought) if q_bought > 0 and q_sold == -q_bought else None


def credit(order) -> float:
    """Points received per unit of a two-leg order, whichever way it is written (negative: points paid).
    A BUY of the combo (sell 5000, buy 4990) at -3.5 and a SELL of (buy 5000, sell 4990) at 3.5 both receive 3.5."""
    return order.lmtPrice if order.action == 'SELL' else -order.lmtPrice


def judge(contract, order, options: dict, pairs: dict, shorts: dict, committed: float, limits: Limits) -> Verdict:
    """Judge a new order.
    options:   {con_id: Opt} for every leg (missing = unknown contract)
    pairs:     {(sold, bought): spreads that may still be closed whole} (after the working closes)
    shorts:    {sold con_id: options sold that may still be bought back} (after the working closes)
    committed: maximum loss of today's other opens, in dollars"""
    m = shape(contract, order, limits.account)
    if isinstance(m, Verdict):
        return m
    bad = known_legs(m, options, limits.today)
    if bad:
        return bad
    close = closing(m, pairs, shorts)
    if close:
        return judge_close(close, order, options, pairs)
    if len(m) == 1:
        return refuse('a one-option order may only buy back an option a spread sold')
    s = split(m)
    if not s:
        return refuse('an opening order must sell one option and buy another in the same quantity')
    return judge_open(options[s[0]], options[s[1]], s[2], order, committed, limits)


def closing(m: dict, pairs: dict, shorts: dict):
    """(pair, None, qty) for a close of whole spreads, (None, sold con_id, qty) for a buy-back of the sold option
    alone, else None.  A close of the spread (sold 5000, bought 4990) buys 5000 and sells 4990, which split() reads
    as (sold 4990, bought 5000): hence the reversal."""
    s = split(m)
    if s and pairs.get((s[1], s[0]), 0) >= s[2]:
        return (s[1], s[0]), None, s[2]
    if len(m) == 1:
        (con_id, q), = m.items()
        if q > 0 and shorts.get(con_id, 0) >= q:
            return None, con_id, q
    return None


def width(pair, options) -> float:
    return abs(options[pair[0]].strike - options[pair[1]].strike)


def judge_close(close, order, options, pairs) -> Verdict:
    """A close passes at any time and size the book allows, paying at most the spread's width: what the day cap
    counts for an open is the width less its credit.  A buy-back of the sold option alone pays at most the narrowest
    width among the spreads still open that sold it (a short worth more must be closed with its spread); spreads
    already closed do not count, unless none is still open in full (a close of it is halfway through)."""
    pair, short, qty = close
    if pair:
        pay, most = -credit(order), width(pair, options)
    else:
        sold_it = [p for p, n in pairs.items() if p[0] == short and n > 0] or [p for p in pairs if p[0] == short]
        pay, most = order.lmtPrice, min((width(p, options) for p in sold_it), default=0.0)
    if pay > most:
        return refuse(f'a close may not pay {pay:g}, more than the width {most:g}')
    return Verdict(True, 'close', pair=pair, short=short, qty=qty)


def credit_spread(sold: Opt, bought: Opt) -> bool:
    """Same type, and the option bought is further from the money than the option sold."""
    return sold.right == bought.right and (
        (sold.right == 'P' and sold.strike > bought.strike) or (sold.right == 'C' and sold.strike < bought.strike))


def judge_open(sold: Opt, bought: Opt, qty: int, order, committed: float, limits: Limits) -> Verdict:
    if not limits.opening_allowed:
        return refuse('opening is not allowed now (outside the opening windows, or the closing-only switch is on)')
    if not credit_spread(sold, bought):
        return refuse('an opening spread must be a credit spread: same type, the option bought further from the money')
    if qty > limits.max_contracts:
        return refuse(f'{qty} contracts is above the cap of {limits.max_contracts}')
    w = abs(sold.strike - bought.strike)
    c = credit(order)
    if not 0 < c < w:
        return refuse(f'credit {c:g} must be above zero and below the width {w:g}')
    loss = (w - c) * 100 * qty
    total = round(committed + loss, 2)                       # in cents, so float noise cannot tip the cap
    if total > round(limits.day_cap, 2):
        return refuse(f'maximum loss {total:,.0f} would pass the day cap {limits.day_cap:,.0f}')
    return Verdict(True, 'open', pair=(sold.con_id, bought.con_id), qty=qty, loss=loss)


def judge_change(old, contract, order, options: dict, pairs: dict, committed: float, limits: Limits) -> Verdict:
    """A new price for an order in the book (same order id).  old: its book.Rec.  Everything that decides what the
    order does must stay equal.  A finished order cannot change: IBKR would refuse it anyway, and re-pricing it must
    not lower what it counts against the cap.  pairs: as for judge.  committed: maximum loss of today's opens other
    than this one."""
    if old.done or old.order is None:
        return refuse('the order is finished, or was placed before the proxy started: it cannot be changed')
    m = shape(contract, order, limits.account)
    if isinstance(m, Verdict):
        return m
    if not same_order(old.contract, old.order, contract, order):
        return refuse('a change to a working order may move only its price')
    if old.kind == 'close':
        return judge_close((old.pair, old.short, old.qty), order, options, pairs)
    return judge_open(options[old.pair[0]], options[old.pair[1]], old.qty, order, committed, limits)


def same_order(contract_a, order_a, contract_b, order_b) -> bool:
    """Everything that decides what an order does is equal (its price may differ)."""
    keys = ('account', 'action', 'totalQuantity', 'orderType', 'tif')
    return (all(getattr(order_a, k) == getattr(order_b, k) for k in keys)
            and moves(contract_a, order_a) == moves(contract_b, order_b))
