import dataclasses
import math

import ib_async as ia
import pytest

from cisp_ibkr_proxy import rules
from helpers import (ACCOUNT, LIMITS, OPTIONS, TODAY, bag, combo_close, entry, lmt, opt, single, single_close)

NO_BOOK = ({}, {})


def judge(contract, order, pairs=None, shorts=None, committed=0.0, limits=LIMITS, options=OPTIONS):
    return rules.judge(contract, order, options, pairs or {}, shorts or {}, committed, limits)


# ---------------------------------------------------------------- opens
def test_put_credit_spread_is_an_open_with_its_max_loss():
    v = judge(*entry(5000, 4990, 2, 3.5))
    assert v == rules.Verdict(True, 'open', pair=(5000, 4990), qty=2, loss=(10 - 3.5) * 100 * 2)


def test_call_credit_spread_is_an_open():
    v = judge(*entry(5100, 5110, 1, 2.0))
    assert (v.ok, v.kind, v.pair, v.loss) == (True, 'open', (5100, 5110), 800.0)


def test_same_spread_sent_as_a_sell_with_a_positive_price_is_the_same_open():
    contract = bag((5000, 'BUY'), (4990, 'SELL'))           # sell the combo of (buy 5000, sell 4990)
    v = judge(contract, lmt('SELL', 1, 3.5))
    assert (v.ok, v.pair, v.loss) == (True, (5000, 4990), 650.0)


@pytest.mark.parametrize('short,long', [(4990, 5000), (5110, 5100), (5000, 5100), (5100, 4990)])
def test_debit_or_mixed_spreads_are_refused(short, long):
    v = judge(*entry(short, long, 1, 1.0))
    assert not v.ok and 'credit spread' in v.reason


@pytest.mark.parametrize('credit', [0.0, -0.5, 10.0, 12.0])
def test_credit_must_be_above_zero_and_below_the_width(credit):
    v = judge(*entry(5000, 4990, 1, credit))
    assert not v.ok and 'credit' in v.reason


def test_more_contracts_than_the_cap_is_refused():
    assert judge(*entry(5000, 4990, 5, 3.0)).ok
    v = judge(*entry(5000, 4990, 6, 3.0))
    assert not v.ok and 'cap of 5' in v.reason


def test_day_cap_counts_what_is_already_committed():
    limits = dataclasses.replace(LIMITS, day_cap=1300.0)
    assert judge(*entry(5000, 4990, 1, 3.5), committed=650.0, limits=limits).ok        # exactly at the cap
    v = judge(*entry(5000, 4990, 1, 3.5), committed=650.01, limits=limits)
    assert not v.ok and 'day cap' in v.reason


def test_a_zero_cap_refuses_every_open():
    v = judge(*entry(5000, 4990, 1, 3.5), limits=dataclasses.replace(LIMITS, day_cap=0.0))
    assert not v.ok


def test_opens_are_refused_when_opening_is_not_allowed():
    v = judge(*entry(5000, 4990, 1, 3.5), limits=dataclasses.replace(LIMITS, opening_allowed=False))
    assert not v.ok and 'not allowed now' in v.reason


# ---------------------------------------------------------------- what an order must look like
@pytest.mark.parametrize('change,reason', [
    (dict(account='DU9999999'), 'account'),
    (dict(orderType='MKT'), 'DAY limit'),
    (dict(tif='GTC'), 'DAY limit'),
    (dict(lmtPrice=math.nan), 'plain price'),
    (dict(lmtPrice=math.inf), 'plain price'),
    (dict(lmtPrice=1e4), 'plain price'),
    (dict(lmtPrice=-1e4), 'plain price'),
    (dict(lmtPrice='1.0'), 'plain price'),
    (dict(action='SSHORT'), 'BUY or SELL'),
    (dict(totalQuantity=0), 'whole number'),
    (dict(totalQuantity=-1), 'whole number'),
    (dict(totalQuantity=1.5), 'whole number'),
    (dict(totalQuantity=True), 'whole number'),
    (dict(totalQuantity='1'), 'whole number'),
])
def test_malformed_orders_are_refused(change, reason):
    contract, order = entry(5000, 4990, 1, 3.5)
    v = judge(contract, dataclasses.replace(order, **change))
    assert not v.ok and reason in v.reason


def test_limit_just_inside_the_plain_price_bound_is_read():
    contract, order = entry(5000, 4990, 1, 3.5)
    v = judge(contract, dataclasses.replace(order, lmtPrice=-9999.99))
    assert not v.ok and 'credit' in v.reason                # read as a price, then refused on credit


def test_whole_float_quantity_is_accepted():
    contract, order = entry(5000, 4990, 1, 3.5)
    assert judge(contract, dataclasses.replace(order, totalQuantity=2.0)).qty == 2


@pytest.mark.parametrize('contract,reason', [
    (ia.Contract(secType='STK', conId=5000), 'not an option'),
    (bag((5000, 'SELL'), (4990, 'BUY'), (4980, 'BUY')), 'a combo has two options'),
    (bag((5000, 'SELL'), (5000, 'BUY')), 'twice'),
    (bag((5000, 'SELL'), (4990, 'SSHORT')), 'ratio 1'),
    (bag(), 'a combo has two options'),
    (bag((5000, 'SELL')), 'a combo has two options'),
])
def test_contract_shapes_that_are_refused(contract, reason):
    v = judge(contract, lmt('BUY', 1, -3.5))
    assert not v.ok and reason in v.reason


def test_combo_leg_ratio_other_than_one_is_refused():
    contract = bag((5000, 'SELL'), (4990, 'BUY'))
    contract.comboLegs[1].ratio = 2
    v = judge(contract, lmt('BUY', 1, -3.5))
    assert not v.ok and 'ratio 1' in v.reason


def test_unequal_leg_quantities_are_not_a_spread():
    assert rules.split({5000: -1, 4990: 2}) is None
    assert rules.split({5000: -1, 4990: -1}) is None
    assert rules.split({5000: -1}) is None
    assert rules.split({5000: -2, 4990: 2}) == (5000, 4990, 2)


@pytest.mark.parametrize('bad,reason', [
    (opt(5000, 'P', 5000, expiry='20261209'), 'not today'),
    (opt(5000, 'P', 5000, symbol='XSP', trading_class='XSP'), 'not an SPXW option'),
    (opt(5000, 'P', 5000, trading_class='SPX'), 'not an SPXW option'),
    (opt(5000, 'P', 5000, multiplier=10.0), 'not an SPXW option'),
    (opt(5000, 'X', 5000), 'not an SPXW option'),
])
def test_legs_must_be_spxw_options_expiring_today(bad, reason):
    v = judge(*entry(5000, 4990, 1, 3.5), options={**OPTIONS, 5000: bad})
    assert not v.ok and reason in v.reason


def test_unknown_contract_is_refused():
    v = judge(*entry(5000, 4990, 1, 3.5), options={k: o for k, o in OPTIONS.items() if k != 4990})
    assert not v.ok and 'unknown' in v.reason


def test_expiry_with_a_time_suffix_is_still_today():
    from cisp_ibkr_proxy.proxy import opt_from
    d = ia.ContractDetails(contract=ia.Contract(conId=7, symbol='SPX', tradingClass='SPXW', secType='OPT', right='P',
                                                strike=5000, multiplier='100',
                                                lastTradeDateOrContractMonth=TODAY + ' 16:00 US/Eastern'))
    assert opt_from(d) == opt(7, 'P', 5000)


# ---------------------------------------------------------------- closes
def test_combo_close_of_an_open_spread_is_a_close():
    v = judge(*combo_close(5000, 4990, 2, 1.0), pairs={(5000, 4990): 2})
    assert v == rules.Verdict(True, 'close', pair=(5000, 4990), qty=2)


def test_combo_close_is_allowed_outside_the_windows_and_beyond_the_caps():
    limits = dataclasses.replace(LIMITS, opening_allowed=False, day_cap=0.0, max_contracts=1)
    v = judge(*combo_close(5000, 4990, 3, 9.99), pairs={(5000, 4990): 3}, limits=limits)
    assert v.ok and v.kind == 'close'


def test_combo_close_of_more_than_is_open_is_refused():
    v = judge(*combo_close(5000, 4990, 3, 1.0), pairs={(5000, 4990): 2})
    assert not v.ok                     # read as an open of the reverse spread: a debit spread


def test_combo_close_of_a_spread_not_in_the_book_is_refused():
    v = judge(*combo_close(5000, 4990, 1, 1.0), pairs={(5100, 5110): 1})
    assert not v.ok


def test_single_close_buys_back_a_sold_option():
    v = judge(*single_close(5000, 2, 1.2), pairs={(5000, 4990): 2}, shorts={5000: 2})
    assert v == rules.Verdict(True, 'close', short=5000, qty=2)


def test_single_close_of_more_than_was_sold_is_refused():
    v = judge(*single_close(5000, 3, 1.2), shorts={5000: 2})
    assert not v.ok and 'buy back' in v.reason


def test_single_option_sell_is_refused_even_if_it_is_in_the_book():
    v = judge(single(4990), lmt('SELL', 1, 0.5), pairs={(5000, 4990): 1}, shorts={5000: 1})
    assert not v.ok


def test_single_buy_of_an_option_nobody_sold_is_refused():
    v = judge(single(4980), lmt('BUY', 1, 0.5), shorts={5000: 1})
    assert not v.ok and 'buy back' in v.reason


def test_closing_needs_both_directions_reversed():
    m = rules.moves(*entry(5000, 4990, 1, 3.5))         # the open itself, not its reverse
    assert rules.closing(m, {(5000, 4990): 1}, {}) is None
    assert rules.closing({5000: 1, 4990: -1}, {(5000, 4990): 1}, {}) == ((5000, 4990), None, 1)
    assert rules.closing({5000: 1}, {}, {5000: 1}) == (None, 5000, 1)
    assert rules.closing({5000: -1}, {}, {5000: 1}) is None
    assert rules.closing({5000: 2}, {}, {5000: 1}) is None


# ---------------------------------------------------------------- changes to working orders
def test_same_order_allows_a_new_price_only():
    c, o = entry(5000, 4990, 1, 3.5)
    assert rules.same_order(c, o, c, dataclasses.replace(o, lmtPrice=-3.3))
    for change in (dict(totalQuantity=2), dict(action='SELL'), dict(orderType='MKT'), dict(tif='GTC'),
                   dict(account='DU9999999')):
        assert not rules.same_order(c, o, c, dataclasses.replace(o, **change)), change
    assert not rules.same_order(c, o, bag((5000, 'SELL'), (4980, 'BUY')), o)
    assert not rules.same_order(c, o, bag((4990, 'BUY'), (5000, 'SELL')), dataclasses.replace(o, action='SELL'))


def test_moves_reads_the_strategys_shapes():
    assert rules.moves(*entry(5000, 4990, 2, 3.5)) == {5000: -2, 4990: 2}
    assert rules.moves(*combo_close(5000, 4990, 2, 1.0)) == {5000: 2, 4990: -2}
    assert rules.moves(*single_close(5000, 2, 1.0)) == {5000: 2}
    assert rules.moves(single(5000), lmt('SELL', 1, 1.0)) == {5000: -1}


def test_account_is_checked_before_anything_else():
    v = judge(ia.Contract(secType='STK'), lmt('BUY', 1, 1.0, account='DU9999999'))
    assert 'account' in v.reason and ACCOUNT in v.reason


# ---------------------------------------------------------------- edges found by mutation testing
def test_refusals_are_exactly_false_and_say_exactly_why():
    limits = dataclasses.replace(LIMITS, day_cap=1000.0)
    cases = [
        (entry(5000, 4990, 1, 3.5)[0], lmt('BUY', 1, -3.5, orderType='MKT'), 'only DAY limit orders are allowed'),
        (bag((5000, 'SELL'), (4990, 'SSHORT')), lmt('BUY', 1, -3.5),
         'every combo leg must have a contract id, ratio 1 and action BUY or SELL'),
        (bag((5000, 'SELL'), (5000, 'BUY')), lmt('BUY', 1, -3.5), 'a contract appears twice in the combo'),
        (bag((5000, 'SELL'), (4990, 'BUY'), (4980, 'BUY')), lmt('BUY', 1, -3.5),
         'a combo has two options (one option alone is sent as an option)'),
        (bag((5000, 'SELL'), (4990, 'SELL')), lmt('BUY', 1, -3.5),
         'an opening order must sell one option and buy another in the same quantity'),
        (*entry(4990, 5000, 1, 3.5),
         'an opening spread must be a credit spread: same type, the option bought further from the money'),
        (*entry(5000, 4990, 2, 3.5), 'maximum loss 1,300 would pass the day cap 1,000'),
    ]
    for contract, order, reason in cases:
        assert judge(contract, order, limits=limits) == rules.Verdict(False, reason=reason)
    closed = dataclasses.replace(LIMITS, opening_allowed=False)
    assert judge(*entry(5000, 4990, 1, 3.5), limits=closed).reason == (
        'opening is not allowed now (outside the opening windows, or the closing-only switch is on)')
    assert judge(*entry(5000, 4990, 1, 3.5), committed=400.0, limits=limits).reason == (
        'maximum loss 1,050 would pass the day cap 1,000')


def test_day_cap_compares_in_cents():
    limits = dataclasses.replace(LIMITS, day_cap=670.0)
    assert judge(*entry(5000, 4990, 1, 3.3), limits=limits).ok           # (10 - 3.3) * 100 = 670.0000000000001
    assert not judge(*entry(5000, 4990, 1, 3.3), limits=dataclasses.replace(limits, day_cap=669.99)).ok


def test_moves_are_whole_numbers():
    assert all(type(q) is int for q in rules.moves(*entry(5000, 4990, 2.0, 3.5)).values())


def test_zero_quantities_are_neither_spreads_nor_buy_backs():
    assert rules.split({5000: 0, 4990: 0}) is None
    assert rules.split({5000: -1, 4990: 0}) is None
    assert rules.closing({5000: 0}, {}, {5000: 1}) is None


def test_equal_strikes_are_not_a_credit_spread():
    assert not rules.credit_spread(opt(1, 'P', 5000), opt(2, 'P', 5000))
    assert not rules.credit_spread(opt(1, 'C', 5100), opt(2, 'C', 5100))


def test_one_option_sell_says_why():
    assert judge(single(5000), lmt('SELL', 1, 1.0)).reason == 'a one-option order may only buy back an option a spread sold'


def test_day_cap_rounds_both_sides_to_cents():
    limits = dataclasses.replace(LIMITS, day_cap=670.0)
    assert judge(*entry(5000, 4990, 1, 3.3), committed=0.004, limits=limits).ok     # 670.004 is 670.00
    assert judge(*entry(5000, 4990, 1, 3.3), limits=dataclasses.replace(LIMITS, day_cap=669.996)).ok


# ---------------------------------------------------------------- every field the proxy sends on is checked
@pytest.mark.parametrize('price', [math.nan, math.inf, -math.inf, '-3.5', None, True, 1e4, -1e4])
def test_limit_price_must_be_a_plain_number(price):
    v = judge(entry(5000, 4990, 1, 3.5)[0], lmt('BUY', 1, price))
    assert v == rules.refuse(f'limit price {price!r} is not a plain price')


@pytest.mark.parametrize('qty', [math.nan, math.inf, 1.5, '1', True, 0, -1, None])
def test_quantity_must_be_a_whole_number_above_zero(qty):
    v = judge(entry(5000, 4990, 1, 3.5)[0], lmt('BUY', qty, -3.5))
    assert v == rules.refuse(f'quantity {qty!r} is not a whole number above zero')


@pytest.mark.parametrize('ref', ['cw|a\x00b', 'tab\there', 'café', 'x' * 101, None, 7])
def test_order_ref_must_be_short_printable_ascii(ref):
    v = judge(entry(5000, 4990, 1, 3.5)[0], lmt('BUY', 1, -3.5, orderRef=ref))
    assert v == rules.refuse('orderRef must be printable ASCII of at most 100 characters')


def test_order_refs_the_strategy_writes_pass():
    for ref in ('', 'cw|2026-12-08|1|SPX|entry', '~' * 100):
        assert judge(entry(5000, 4990, 1, 3.5)[0], lmt('BUY', 1, -3.5, orderRef=ref)).ok, ref


@pytest.mark.parametrize('con_id', [0, -5000, '5000', 5000.0, None, True])
def test_combo_legs_need_a_positive_whole_contract_id(con_id):
    v = judge(bag((con_id, 'SELL'), (4990, 'BUY')), lmt('BUY', 1, -3.5))
    assert v.reason == 'every combo leg must have a contract id, ratio 1 and action BUY or SELL'


def test_shape_needs_no_contract_details():
    assert rules.shape(*entry(77, 78, 1, 3.5), ACCOUNT) == {77: -1, 78: 1}
    assert rules.shape(bag(), lmt('BUY', 1, -3.5), ACCOUNT).reason.startswith('a combo has two options')
    assert rules.shape(*entry(77, 78, 1, 3.5), 'DU0000000').reason == f"account '{ACCOUNT}' is not DU0000000"


def test_credit_reads_both_ways_of_writing_a_spread():
    assert rules.credit(lmt('BUY', 1, -3.5)) == 3.5
    assert rules.credit(lmt('SELL', 1, 3.5)) == 3.5
    assert rules.credit(lmt('SELL', 1, -1.0)) == -1.0


# ---------------------------------------------------------------- what a close may pay
def test_a_whole_spread_close_may_pay_up_to_the_width_and_no_more():
    assert judge(*combo_close(5000, 4990, 1, 10.0), pairs={(5000, 4990): 1}).ok
    v = judge(*combo_close(5000, 4990, 1, 10.05), pairs={(5000, 4990): 1})
    assert v == rules.refuse('a close may not pay 10.05, more than the width 10')


def test_a_buy_back_of_the_sold_option_pays_at_most_the_narrowest_width_that_sold_it():
    pairs, shorts = {(5000, 4990): 1, (5000, 4980): 1}, {5000: 2}
    assert judge(*single_close(5000, 1, 10.0), pairs=pairs, shorts=shorts).ok
    v = judge(*single_close(5000, 1, 10.5), pairs=pairs, shorts=shorts)
    assert v == rules.refuse('a close may not pay 10.5, more than the width 10')
    assert judge(*single_close(5000, 1, 0.05), shorts={5000: 1}).reason == 'a close may not pay 0.05, more than the width 0'


def test_a_spread_already_closed_does_not_lower_what_a_buy_back_may_pay():
    pairs, shorts = {(5000, 4990): 0, (5000, 4980): 1}, {5000: 1}        # 4990 closed today, 4980 still open
    assert judge(*single_close(5000, 1, 12.0), pairs=pairs, shorts=shorts).ok
    v = judge(*single_close(5000, 1, 20.5), pairs=pairs, shorts=shorts)
    assert v == rules.refuse('a close may not pay 20.5, more than the width 20')
    halfway = {(5000, 4990): 0, (5000, 4980): 0}                         # no spread open in full: the narrowest
    assert judge(*single_close(5000, 1, 10.0), pairs=halfway, shorts=shorts).ok
    assert not judge(*single_close(5000, 1, 12.0), pairs=halfway, shorts=shorts).ok


# ---------------------------------------------------------------- changes (same order id) judged by rules.judge_change
def rec(kind='open', done=False, **kw):
    from cisp_ibkr_proxy.book import Rec
    c, o = entry(5000, 4990, 1, 3.5) if kind == 'open' else combo_close(5000, 4990, 1, 1.0)
    pair = (5000, 4990)
    return Rec(kind, pair, None, 1, 650.0 if kind == 'open' else 0.0, done=done, contract=c, order=o, **kw)


PAIRS = {(5000, 4990): 1}


def change(r, price, **kw):
    return rules.judge_change(r, r.contract, dataclasses.replace(r.order, lmtPrice=price, **kw), OPTIONS, PAIRS, 0.0,
                              LIMITS)


def test_a_new_price_of_a_working_open_is_judged_as_an_open():
    assert change(rec(), -4.0) == rules.Verdict(True, 'open', pair=(5000, 4990), qty=1, loss=600.0)
    assert change(rec(), -10.0).reason == 'credit 10 must be above zero and below the width 10'


def test_a_new_price_of_a_working_close_is_judged_as_a_close():
    assert change(rec('close'), -2.0) == rules.Verdict(True, 'close', pair=(5000, 4990), qty=1)
    assert change(rec('close'), -11.0).reason == 'a close may not pay 11, more than the width 10'


def test_a_finished_order_or_one_from_before_the_proxy_started_cannot_change():
    why = 'the order is finished, or was placed before the proxy started: it cannot be changed'
    assert change(rec(done=True), -9.0) == rules.refuse(why)
    r = rec()
    r.order = None
    assert rules.judge_change(r, r.contract, lmt('BUY', 1, -9.0), OPTIONS, PAIRS, 0.0, LIMITS) == rules.refuse(why)


def test_a_change_is_shape_checked_like_a_new_order():
    assert change(rec(), math.nan).reason == 'limit price nan is not a plain price'
    assert change(rec(), -3.0, orderRef='a\x00b').reason.startswith('orderRef')
    assert change(rec(), -3.0, totalQuantity=2).reason == 'a change to a working order may move only its price'


def test_a_change_counts_against_the_cap_with_what_the_other_opens_commit():
    r = rec()
    o = dataclasses.replace(r.order, lmtPrice=-3.0)
    assert not rules.judge_change(r, r.contract, o, OPTIONS, PAIRS, 9_400.0, LIMITS).ok  # 700 more passes 10,000
    assert rules.judge_change(r, r.contract, o, OPTIONS, PAIRS, 9_300.0, LIMITS).ok


def test_contract_id_one_and_spaces_in_order_refs_are_fine():
    assert rules.shape(bag((1, 'SELL'), (2, 'BUY')), lmt('BUY', 1, -3.5, orderRef='a b'), ACCOUNT) == {1: -1, 2: 1}


def test_a_new_price_of_a_working_buy_back_keeps_the_width_ceiling():
    from cisp_ibkr_proxy.book import Rec
    c, o = single_close(5000, 1, 2.0)
    r = Rec('close', None, 5000, 1, contract=c, order=o)
    assert rules.judge_change(r, c, dataclasses.replace(o, lmtPrice=10.0), OPTIONS, PAIRS, 0.0, LIMITS).ok
    v = rules.judge_change(r, c, dataclasses.replace(o, lmtPrice=10.5), OPTIONS, PAIRS, 0.0, LIMITS)
    assert v.reason == 'a close may not pay 10.5, more than the width 10'


def test_a_one_leg_combo_cannot_dodge_the_buy_back_ceiling():
    v = judge(bag((5000, 'SELL')), lmt('SELL', 1, -9999.0), pairs={(5000, 4990): 1}, shorts={5000: 1})
    assert not v.ok and v.reason.startswith('a combo has two options')
