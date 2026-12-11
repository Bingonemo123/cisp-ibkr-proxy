"""The wire format between the strategy server and the proxy: one JSON object per line, over mutual TLS.

    strategy -> proxy   {"op": "hello", "version": 1, "client_id": 45}
                        {"op": "<ib_async Client request name>", "args": [...]}      only the names in OPS
    proxy -> strategy   {"hello": {...}}                                             answer to hello
                        {"cb": [["<ib_async Wrapper callback name>", [...]], ...]}   only the names in CALLBACKS;
                                                                                     one list = one burst from IBKR

ib_async objects travel as {"__t": "<class name>", "f": {<all dataclass fields>}}; only the classes in CLASSES are
accepted.  Both sides use this file.
"""
import dataclasses
import datetime
import json
import math

import ib_async as ia

VERSION = 1
MAX_LINE = 1 << 20          # one message is at most 1 MiB

# The requests the strategy server may make.  Everything else is refused (and RemoteClient never sends it).
OPS = frozenset({
    'placeOrder', 'cancelOrder',
    'reqExecutions', 'reqPositions', 'reqOpenOrders', 'reqAllOpenOrders', 'reqCompletedOrders',
    'reqAccountUpdates', 'reqAccountUpdatesMulti', 'cancelAccountUpdatesMulti', 'reqContractDetails', 'reqCurrentTime',
})

# The IBKR callbacks the proxy passes back unchanged.  No market data is ever requested or passed.
CALLBACKS = frozenset({
    'openOrder', 'openOrderEnd', 'orderStatus', 'completedOrder', 'completedOrdersEnd',
    'execDetails', 'execDetailsEnd', 'commissionReport', 'position', 'positionEnd',
    'updateAccountValue', 'updatePortfolio', 'updateAccountTime', 'accountDownloadEnd',
    'accountUpdateMulti', 'accountUpdateMultiEnd', 'contractDetails', 'contractDetailsEnd', 'error', 'currentTime',
})

CLASSES = {c.__name__: c for c in (
    ia.Contract, ia.ComboLeg, ia.DeltaNeutralContract, ia.ContractDetails, ia.TagValue, ia.Order, ia.OrderState,
    ia.OrderComboLeg, ia.SoftDollarTier, ia.Execution, ia.ExecutionFilter, ia.CommissionReport)}


def _wire_class(x):
    """The accepted class an object travels as: its own, or its nearest accepted base (Option -> Contract)."""
    for c in type(x).__mro__:
        if CLASSES.get(c.__name__) is c:
            return c.__name__
    raise TypeError(f'{type(x).__name__} cannot be sent')


def _fields(cls):
    """Field names of an accepted class: a dataclass, or a NamedTuple (TagValue)."""
    return cls._fields if hasattr(cls, '_fields') else [f.name for f in dataclasses.fields(cls)]


def enc(x):
    if x is None or isinstance(x, (bool, int, str)):
        return x
    if isinstance(x, float):
        return x if math.isfinite(x) else {'__f': repr(x)}
    if isinstance(x, datetime.datetime):
        return {'__dt': x.isoformat()}
    if (dataclasses.is_dataclass(x) and not isinstance(x, type)) or hasattr(x, '_fields'):
        return {'__t': _wire_class(x), 'f': {k: enc(getattr(x, k)) for k in _fields(type(x))}}
    if isinstance(x, (list, tuple)):
        return [enc(v) for v in x]
    raise TypeError(f'{type(x).__name__} cannot be sent')


def dec(x):
    if isinstance(x, str) and '\x00' in x:
        raise ValueError('a text field holds a NUL character')        # it would cut IBKR's message into other fields
    if isinstance(x, list):
        return [dec(v) for v in x]
    if not isinstance(x, dict):
        return x
    if '__f' in x:
        return float(x['__f'])
    if '__dt' in x:
        return datetime.datetime.fromisoformat(x['__dt'])
    cls = CLASSES.get(x.get('__t'))
    if cls is None:
        raise ValueError(f'unknown type {x.get("__t")!r}')
    known = set(_fields(cls))
    return cls(**{k: dec(v) for k, v in x['f'].items() if k in known})


def dumps(msg: dict) -> bytes:
    return json.dumps(msg, allow_nan=False, separators=(',', ':')).encode() + b'\n'


def loads(line: bytes) -> dict:
    if len(line) > MAX_LINE:
        raise ValueError('message too long')
    msg = json.loads(line)
    if not isinstance(msg, dict):
        raise ValueError('message is not an object')
    return msg
