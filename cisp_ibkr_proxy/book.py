"""The proxy's own book: the orders it let through today and the spreads they left open.  No I/O.

Fills come from IBKR's execution reports for the option legs; they are matched to the order that caused them, so
spreads that share a strike stay apart.  The spreads still open (self.open) follow executions only.  An order's status
says how much it will fill in the end once it is done; until its executions arrive, the rest stays reserved.
"""
from dataclasses import dataclass, field

DONE = frozenset({'Filled', 'Cancelled', 'ApiCancelled'})   # as ib_async: an Inactive order may still come back


@dataclass
class Rec:
    """One order the proxy let through (or found working / filled when it started)."""
    kind: str                   # 'open' | 'close'
    pair: tuple = None          # (sold, bought) con_ids: the spread opened, or the spread closed whole
    short: int = None           # a close of the sold option alone
    qty: int = 0
    loss_unit: float = 0.0      # an open: maximum loss of one spread in dollars (a change never lowers it)
    filled: float = 0.0         # from IBKR's order status
    done: bool = False
    contract: object = None     # as sent, to check later changes (rules.same_order)
    order: object = None
    executed: dict = field(default_factory=dict)    # con_id -> contracts executed, from IBKR's execution reports

    def legs(self):
        return self.pair or (self.short,)


class Book:
    def __init__(self):
        self.recs = {}          # order id -> Rec
        self.open = {}          # (sold, bought) -> [sold still open, bought still open]
        self.seen = set()       # execution ids already counted

    def add(self, order_id, rec: Rec):
        self.recs[order_id] = rec

    def on_status(self, order_id, status, filled):
        r = self.recs.get(order_id)
        if r is not None:
            r.filled, r.done = float(filled), status in DONE

    def on_fill(self, order_id, exec_id, con_id, shares) -> bool:
        """An execution of one option leg.  False when it belongs to no order in the book (it is then ignored)."""
        r = self.recs.get(order_id)
        if r is None or exec_id in self.seen or con_id not in r.legs():
            return False
        self.seen.add(exec_id)
        r.executed[con_id] = r.executed.get(con_id, 0) + shares
        if r.pair is not None:
            legs = self.open.setdefault(r.pair, [0, 0])
            legs[r.pair.index(con_id)] += shares if r.kind == 'open' else -shares
        else:
            for pair, legs in self.open.items():          # a sold option bought back alone: oldest spread first
                take = min(legs[0], shares) if pair[0] == con_id else 0
                legs[0] -= take
                shares -= take
        return True

    def working_closes(self, exclude=None):
        """(rec, {con_id: contracts it may still execute}) for every close that may: the rest of its size while it
        works, the rest of what IBKR says it filled once it is done (executions may come after the final status)."""
        for oid, r in self.recs.items():
            if r.kind == 'close' and oid != exclude:
                target = r.filled if r.done else r.qty
                rest = {c: target - r.executed.get(c, 0) for c in r.legs()}
                if any(q > 0 for q in rest.values()):
                    yield r, rest

    def closable(self, exclude=None):
        """({(sold, bought): spreads that may still be closed whole}, {sold: options that may still be bought back}),
        once every working close has executed in full.  exclude: an order id left out (an order being changed)."""
        left = {p: list(q) for p, q in self.open.items()}
        sold = {}
        for r, rest in self.working_closes(exclude):
            if r.pair:
                legs = left.setdefault(r.pair, [0, 0])
                legs[0] -= rest[r.pair[0]]
                legs[1] -= rest[r.pair[1]]
            else:
                sold[r.short] = sold.get(r.short, 0) - rest[r.short]
        for (s, _), (qs, _) in left.items():
            sold[s] = sold.get(s, 0) + qs
        return {p: min(qs, qb, sold[p[0]]) for p, (qs, qb) in left.items()}, sold

    def committed(self, exclude=None) -> float:
        """Maximum loss of today's opens in dollars: working ones at full size, finished ones at what filled."""
        return sum(r.loss_unit * (r.filled if r.done else r.qty)
                   for oid, r in self.recs.items() if r.kind == 'open' and oid != exclude)
