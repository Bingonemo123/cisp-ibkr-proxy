"""Order and contract builders in the exact shapes the CISP strategy sends.
Orders are plain Order objects: a LimitOrder travels to the proxy as an Order anyway (wire._wire_class)."""
import ib_async as ia

from cisp_ibkr_proxy import rules

ACCOUNT = 'DU1234567'
TODAY = '20261208'
LIMITS = rules.Limits(ACCOUNT, TODAY, True, 10_000.0, 5)


def opt(con_id, right, strike, expiry=TODAY, symbol='SPX', trading_class='SPXW', multiplier=100.0):
    return rules.Opt(con_id, symbol, trading_class, expiry, right, float(strike), multiplier)


# a put side 5000/4990/4980 and a call side 5100/5110/5120; con_id = strike for readability
P5000, P4990, P4980 = opt(5000, 'P', 5000), opt(4990, 'P', 4990), opt(4980, 'P', 4980)
C5100, C5110, C5120 = opt(5100, 'C', 5100), opt(5110, 'C', 5110), opt(5120, 'C', 5120)
OPTIONS = {o.con_id: o for o in (P5000, P4990, P4980, C5100, C5110, C5120)}


def bag(*legs):
    """legs: (con_id, 'BUY'|'SELL'), ratio 1."""
    return ia.Contract(secType='BAG', symbol='SPX', exchange='SMART', currency='USD',
                       comboLegs=[ia.ComboLeg(conId=c, ratio=1, action=a, exchange='SMART') for c, a in legs])


def single(con_id):
    return ia.Contract(secType='OPT', conId=con_id, symbol='SPX', exchange='SMART', currency='USD')


def lmt(action, qty, price, account=ACCOUNT, **kw):
    return ia.Order(**{**dict(orderType='LMT', action=action, totalQuantity=qty, lmtPrice=price, account=account,
                             tif='DAY'), **kw})


def entry(short, long, qty, credit):
    """place_spread: BAG BUY [(short, SELL), (long, BUY)] at -credit."""
    return bag((short, 'SELL'), (long, 'BUY')), lmt('BUY', qty, -credit)


def combo_close(short, long, qty, debit):
    """close_spec combo: BAG SELL of the same legs at -debit."""
    return bag((short, 'SELL'), (long, 'BUY')), lmt('SELL', qty, -debit)


def single_close(short, qty, price):
    """close_spec single: BUY the short option alone."""
    return single(short), lmt('BUY', qty, price)
