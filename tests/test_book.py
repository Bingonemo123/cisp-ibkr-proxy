import dataclasses
import itertools

from hypothesis import given, settings, strategies as st

from cisp_ibkr_proxy import rules
from cisp_ibkr_proxy.book import Book, Rec
from helpers import LIMITS, OPTIONS, combo_close, entry, single_close

ids = itertools.count(1)


def opened(book, pair, qty, loss_unit=650.0):
    """An open of `qty` spreads, fully filled."""
    oid = next(ids)
    book.add(oid, Rec('open', pair, None, qty, loss_unit))
    fill(book, oid, pair, qty)
    book.on_status(oid, 'Filled', qty)
    return oid


def fill(book, oid, con_ids, shares):
    for c in con_ids:
        assert book.on_fill(oid, f'{oid}.{c}.{next(ids)}', c, shares)


def test_open_fills_make_a_closable_spread():
    b = Book()
    opened(b, (5000, 4990), 2)
    assert b.open == {(5000, 4990): [2, 2]}
    assert b.closable() == ({(5000, 4990): 2}, {5000: 2})


def test_partly_filled_open_is_closable_only_as_far_as_both_legs_filled():
    b = Book()
    b.add(1, Rec('open', (5000, 4990), None, 3, 650.0))
    b.on_fill(1, 'a', 5000, 2)
    b.on_fill(1, 'b', 4990, 1)
    assert b.closable() == ({(5000, 4990): 1}, {5000: 2})


def test_working_close_reserves_its_spreads_until_it_is_done():
    b = Book()
    opened(b, (5000, 4990), 2)
    b.add(10, Rec('close', (5000, 4990), None, 2))
    assert b.closable() == ({(5000, 4990): 0}, {5000: 0})
    assert b.closable(exclude=10) == ({(5000, 4990): 2}, {5000: 2})
    b.on_status(10, 'Cancelled', 0)
    assert b.closable() == ({(5000, 4990): 2}, {5000: 2})


def test_partly_filled_close_reserves_only_what_is_left():
    b = Book()
    opened(b, (5000, 4990), 3)
    b.add(10, Rec('close', (5000, 4990), None, 2))
    fill(b, 10, (5000, 4990), 1)
    b.on_status(10, 'Submitted', 1)
    assert b.open[(5000, 4990)] == [2, 2]
    assert b.closable() == ({(5000, 4990): 1}, {5000: 1})


def test_single_close_reserves_the_sold_option_and_caps_whole_closes():
    b = Book()
    opened(b, (5000, 4990), 2)
    b.add(10, Rec('close', None, 5000, 1))
    assert b.closable() == ({(5000, 4990): 1}, {5000: 1})


def test_single_close_fill_takes_from_the_oldest_spread_first():
    b = Book()
    opened(b, (5000, 4990), 1)
    opened(b, (5000, 4980), 2)
    b.add(10, Rec('close', None, 5000, 2))
    fill(b, 10, (5000,), 2)
    assert b.open == {(5000, 4990): [0, 1], (5000, 4980): [1, 2]}


def test_spreads_sharing_a_strike_stay_apart():
    """5000/4990 and 4990/4980: IBKR shows 4990 as zero.  Closing the first spread sells 4990, which against net
    positions would look like a new short; against the book it is a plain close."""
    b = Book()
    opened(b, (5000, 4990), 1)
    opened(b, (4990, 4980), 1)
    pairs, shorts = b.closable()
    v = rules.judge(*combo_close(5000, 4990, 1, 1.0), OPTIONS, pairs, shorts, 0.0, LIMITS)
    assert v.ok and v.kind == 'close' and v.pair == (5000, 4990)
    v = rules.judge(*single_close(4990, 1, 1.0), OPTIONS, pairs, shorts, 0.0, LIMITS)
    assert v.ok and v.short == 4990


def test_fills_that_are_not_the_books_are_ignored():
    b = Book()
    oid = opened(b, (5000, 4990), 1)
    assert not b.on_fill(999, 'x1', 5000, 1)                 # unknown order
    assert not b.on_fill(oid, 'x2', 5100, 1)                 # a contract not in that order
    assert b.on_fill(oid, 'dup', 5000, 1)
    assert not b.on_fill(oid, 'dup', 5000, 1)                # the same execution twice
    b.add(20, Rec('close', None, 5000, 1))
    assert not b.on_fill(20, 'x3', 4990, 1)                  # a single close fills only its option
    assert b.open == {(5000, 4990): [2, 1]}


def test_committed_counts_working_opens_in_full_and_finished_ones_as_filled():
    b = Book()
    b.add(1, Rec('open', (5000, 4990), None, 3, 650.0))      # working, nothing filled
    b.add(2, Rec('open', (5100, 5110), None, 2, 800.0))
    b.on_status(2, 'Cancelled', 1)                           # finished with 1 of 2
    b.add(3, Rec('close', (5000, 4990), None, 1))
    assert b.committed() == 3 * 650 + 1 * 800
    assert b.committed(exclude=1) == 800
    assert b.committed(exclude=2) == 3 * 650


def test_status_of_an_unknown_order_is_ignored():
    b = Book()
    b.on_status(5, 'Filled', 1)
    assert b.recs == {}


def test_done_statuses():
    b = Book()
    for i, s in enumerate(['Filled', 'Cancelled', 'ApiCancelled', 'Inactive', 'Submitted', 'PreSubmitted',
                           'PendingSubmit', 'PendingCancel', 'ApiPending']):
        b.add(i, Rec('close', (1, 2), None, 1))
        b.on_status(i, s, 0)
        assert b.recs[i].done == (i < 3), s          # an Inactive order may still come back: it stays counted


def test_a_close_stays_reserved_until_its_executions_arrive():
    b = Book()
    opened(b, (5000, 4990), 2)
    b.add(10, Rec('close', (5000, 4990), None, 2))
    b.on_status(10, 'Filled', 2)                             # IBKR's final status, before its executions
    assert b.closable() == ({(5000, 4990): 0}, {5000: 0})
    fill(b, 10, (5000,), 2)                                  # one leg reported: the spread is not whole any more
    assert b.closable() == ({(5000, 4990): 0}, {5000: 0})
    fill(b, 10, (4990,), 2)
    assert b.open == {(5000, 4990): [0, 0]} and b.closable() == ({(5000, 4990): 0}, {5000: 0})
    assert list(b.working_closes()) == []


def test_a_cancelled_close_reserves_only_what_it_filled_and_has_not_reported():
    b = Book()
    opened(b, (5000, 4990), 3)
    b.add(10, Rec('close', (5000, 4990), None, 3))
    b.on_status(10, 'Cancelled', 1)
    assert b.closable() == ({(5000, 4990): 2}, {5000: 2})
    fill(b, 10, (5000, 4990), 1)
    assert b.closable() == ({(5000, 4990): 2}, {5000: 2})


def test_a_buy_back_counts_its_executions_on_its_one_option():
    b = Book()
    opened(b, (5000, 4990), 2)
    b.add(10, Rec('close', None, 5000, 2))
    fill(b, 10, (5000,), 1)
    assert b.recs[10].executed == {5000: 1} and b.closable() == ({(5000, 4990): 0}, {5000: 0})


def test_an_inactive_open_still_counts_against_the_cap():
    b = Book()
    b.add(1, Rec('open', (5000, 4990), None, 2, 650.0))
    b.on_status(1, 'Inactive', 0)
    assert not b.recs[1].done and b.committed() == 1300.0


# ---------------------------------------------------------------- the safety property, on random order flows
SPREADS = [(5000, 4990), (4990, 4980), (5000, 4980), (5100, 5110), (5110, 5120), (5100, 5120)]
step = st.one_of(
    st.tuples(st.just('open'), st.sampled_from(SPREADS), st.integers(1, 6), st.floats(0.05, 19.0)),
    st.tuples(st.just('close'), st.sampled_from(SPREADS), st.integers(1, 6), st.floats(0.05, 19.0)),
    st.tuples(st.just('single'), st.sampled_from([5000, 4990, 4980, 5100, 5110, 5120]), st.integers(1, 6),
              st.floats(0.05, 5.0)),
    st.tuples(st.just('fill'), st.integers(0, 30), st.integers(1, 6), st.just(0.0)),
    st.tuples(st.just('cancel'), st.integers(0, 30), st.just(0), st.just(0.0)),
    st.tuples(st.just('arrive'), st.just(0), st.just(0), st.just(0.0)))


@settings(max_examples=3000, deadline=None)
@given(st.lists(step, max_size=40))
def test_no_order_flow_can_leave_a_naked_short_or_pass_the_day_cap(steps):
    """Whatever the strategy sends and however IBKR fills it (combo legs fill together; any order may fill partly or
    be cancelled), the account never holds a sold option that its spread's bought option does not cover, closes never
    sell more of a bought option than is held, and today's opens never risk more than the day cap.  IBKR's final
    status may come before the executions it reports: they arrive only at an 'arrive' step."""
    book, net, orders, exec_ids, late = Book(), {}, {}, itertools.count(), []
    limits = LIMITS._replace(day_cap=5000.0) if hasattr(LIMITS, '_replace') else rules.Limits(
        LIMITS.account, LIMITS.today, True, 5000.0, LIMITS.max_contracts)
    for kind, what, qty, price in steps:
        if kind in ('open', 'close', 'single'):
            contract, order = {'open': lambda: entry(*what, qty, price), 'close': lambda: combo_close(*what, qty, price),
                               'single': lambda: single_close(what, qty, price)}[kind]()
            pairs, shorts = book.closable()
            v = rules.judge(contract, order, OPTIONS, pairs, shorts, book.committed(), limits)
            if v.ok:
                oid = len(orders)
                orders[oid] = rules.moves(contract, order)
                book.add(oid, Rec(v.kind, v.pair, v.short, v.qty, v.loss / v.qty if v.kind == 'open' else 0.0))
        elif kind == 'arrive':
            for args in late:
                book.on_fill(*args)
            late.clear()
        elif what in orders and not book.recs[what].done:
            r = book.recs[what]
            if kind == 'fill':
                n = min(qty, r.qty - int(r.filled))
                for con_id, q in orders[what].items():
                    late.append((what, next(exec_ids), con_id, n))
                    net[con_id] = net.get(con_id, 0) + n * (1 if q > 0 else -1)
                r.filled += n
                book.on_status(what, 'Filled' if r.filled == r.qty else 'Submitted', r.filled)
            else:
                book.on_status(what, 'Cancelled', r.filled)
        # the account: for each type, every sold option is covered by a bought one further from the money
        for right, sign in (('P', 1), ('C', -1)):
            strikes = sorted((o.strike for o in OPTIONS.values() if o.right == right), key=lambda k: sign * k)
            uncovered = 0                      # walking from the far wing toward the money
            for k in strikes:
                uncovered += net.get(int(k), 0)
                assert uncovered >= 0, (right, net)
        # the book: no spread holds more sold than bought, and nothing negative is left to sell
        for (s, b), (qs, qb) in book.open.items():
            assert qs <= qb and qb >= 0, book.open
        # worst case: every working close fills too
        pairs, shorts = book.closable()
        assert all(q >= 0 for q in pairs.values()) and all(q >= 0 for q in shorts.values())
        assert book.committed() < limits.day_cap + 0.005        # the cap is compared in cents


# ---------------------------------------------------------------- edges found by mutation testing
def test_spreads_sharing_a_sold_option_add_up_and_a_whole_close_counts_against_its_own_spread():
    b = Book()
    opened(b, (5000, 4990), 1)
    opened(b, (5000, 4980), 2)
    assert b.closable() == ({(5000, 4990): 1, (5000, 4980): 2}, {5000: 3})
    b.add(10, Rec('close', (5000, 4990), None, 1))
    assert b.closable() == ({(5000, 4990): 0, (5000, 4980): 2}, {5000: 2})


def test_single_close_skips_spreads_of_other_options_and_carries_the_rest_on():
    b = Book()
    opened(b, (5100, 5110), 1)
    opened(b, (5000, 4990), 1)
    opened(b, (5000, 4980), 3)
    b.add(10, Rec('close', None, 5000, 3))
    fill(b, 10, (5000,), 3)
    assert b.open == {(5100, 5110): [1, 1], (5000, 4990): [0, 1], (5000, 4980): [1, 3]}


def test_single_close_takes_only_what_is_still_sold_in_each_spread():
    b = Book()
    opened(b, (5000, 4990), 2)
    b.add(10, Rec('close', None, 5000, 1))
    fill(b, 10, (5000,), 1)                                  # (5000, 4990) is now [1, 2]
    opened(b, (5000, 4980), 1)
    b.add(11, Rec('close', None, 5000, 2))
    fill(b, 11, (5000,), 2)
    assert b.open == {(5000, 4990): [0, 2], (5000, 4980): [0, 1]}


def test_a_working_close_for_a_spread_not_open_shows_as_negative_room():
    b = Book()
    b.add(1, Rec('close', (5000, 4990), None, 1))
    assert b.closable() == ({(5000, 4990): -1}, {5000: -1})
    opened(b, (5000, 4980), 2)
    assert b.closable() == ({(5000, 4980): 1, (5000, 4990): -1}, {5000: 1})


def test_partial_executions_of_one_leg_add_up():
    b = Book()
    opened(b, (5000, 4990), 2)
    b.add(10, Rec('close', (5000, 4990), None, 2))
    fill(b, 10, (5000,), 1)
    fill(b, 10, (5000,), 1)
    assert b.recs[10].executed == {5000: 2}


def test_two_working_buy_backs_of_one_option_both_count():
    b = Book()
    opened(b, (5000, 4990), 2)
    b.add(10, Rec('close', None, 5000, 1))
    b.add(11, Rec('close', None, 5000, 1))
    assert b.closable() == ({(5000, 4990): 0}, {5000: 0})


def test_a_whole_close_reserves_the_bought_leg_too():
    b = Book()
    b.add(1, Rec('open', (5000, 4990), None, 2, 650.0))
    fill(b, 1, (5000,), 2)
    fill(b, 1, (4990,), 1)                                   # the bought leg reported only in part so far
    b.add(10, Rec('close', (5000, 4990), None, 1))
    assert b.closable() == ({(5000, 4990): 0}, {5000: 1})


def test_whole_closes_are_capped_by_each_leg_of_their_own_spread():
    b = Book()
    opened(b, (5000, 4980), 1)
    b.add(1, Rec('open', (5000, 4990), None, 2, 650.0))
    fill(b, 1, (5000,), 1)
    fill(b, 1, (4990,), 2)
    assert b.closable() == ({(5000, 4980): 1, (5000, 4990): 1}, {5000: 2})
