"""python -m cisp_ibkr_proxy [run|check]

run    keep the gateway connection up, serve the strategy server, cancel opens outside the windows (the container's
       command)
check  connect once, print the account, the rebuilt book and today's limits, and exit (places nothing)
"""
import asyncio
import datetime
import json
import os
import sys

import ib_async as ia
from ib_async.ib import StartupFetch

from .config import Config
from .proxy import ET, Proxy
from .server import serve

RETRY = 10          # seconds between gateway connection attempts
FETCH = StartupFetch.POSITIONS | StartupFetch.ORDERS_OPEN | StartupFetch.ACCOUNT_UPDATES | StartupFetch.EXECUTIONS
TEXT = 200          # characters of one text in the log
ROTATE = 50 << 20   # bytes of log file before it is rotated


def short(x):
    """A log value with every text cut to TEXT characters (a log line cannot grow with what the strategy sends)."""
    if isinstance(x, dict):
        return {short(k): short(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [short(v) for v in x[:TEXT]]
    if isinstance(x, (bool, int, float)) or x is None:
        return x
    x = str(x)
    return x if len(x) <= TEXT else x[:TEXT] + '...'


def make_log(path):
    """log(event, **fields): one JSON line to the file and to stdout.  The file is rotated at ROTATE bytes (one old
    file is kept).  Logging never raises: a full disk must not stop the proxy from cancelling."""
    def log(event, **fields):
        try:
            line = json.dumps(short({'t': datetime.datetime.now(ET).isoformat(timespec='milliseconds'),
                                     'event': event, **fields}))
            print(line, flush=True)
            if os.path.exists(path) and os.path.getsize(path) > ROTATE:
                os.replace(path, path + '.1')
            with open(path, 'a') as f:
                f.write(line + '\n')
        except Exception as e:
            print(f'log failed: {e!r}', file=sys.stderr, flush=True)
    return log


async def connect(cfg, ib, proxy, log):
    if not ib.isConnected():
        await ib.connectAsync(cfg.ib_host, cfg.ib_port, cfg.client_id, timeout=20, account=cfg.account,
                              raiseSyncErrors=True, fetchFields=FETCH)   # a start-up request that times out must
                                                                          # not leave the book empty
    if cfg.account not in ib.client.getAccounts():
        ib.disconnect()
        raise RuntimeError(f'the gateway login does not hold account {cfg.account}')
    await proxy.rebuild()
    log('gateway_connected', server_version=ib.client.serverVersion())


async def run(cfg, log):
    ib = ia.IB()
    proxy = Proxy(cfg, ib, log)
    ib.disconnectedEvent += proxy.gateway_lost
    server = await serve(proxy, cfg, log)
    log('started', account=cfg.account, port=cfg.listen_port, windows=[f'{a}-{b}' for a, b in cfg.windows],
        day_cap=cfg.day_cap, max_contracts=cfg.max_contracts, loss_budget=cfg.loss_budget)
    ticker = asyncio.create_task(tick(proxy, ib, log))
    async with server:
        try:
            while True:
                if not proxy.ready():              # not connected, or the book not rebuilt (or not trusted) yet
                    try:
                        await connect(cfg, ib, proxy, log)
                    except Exception as e:
                        log('gateway_connect_failed', error=f'{type(e).__name__}: {e}')
                        await asyncio.sleep(RETRY)
                        continue
                await asyncio.sleep(1)
        finally:
            ticker.cancel()


async def tick(proxy, ib, log):
    """Once a second while the gateway is connected, also while the book is not trusted: opens still working outside
    the windows are cancelled."""
    while True:
        await asyncio.sleep(1)
        if ib.isConnected():
            try:
                proxy.tick()
            except Exception as e:
                log('tick_failed', error=f'{type(e).__name__}: {e}')


async def check(cfg, log):
    ib = ia.IB()
    proxy = Proxy(cfg, ib, log)
    try:
        await connect(cfg, ib, proxy, log)
    except OSError as e:                  # timed out or refused: no gateway yet, or the client id is taken
        sys.exit(f'check failed ({type(e).__name__}: {e}). The gateway needs about a minute to log in, and a running '
                 f'proxy holds the same client id: stop it first with  docker compose stop proxy')
    except RuntimeError as e:             # the wrong account, or positions the proxy's orders do not explain
        sys.exit(f'check failed: {e}')
    lim = proxy.limits()
    log('check', accounts=ib.client.getAccounts(), net_liquidation=proxy.nlv(), day_cap_dollars=round(lim.day_cap),
        opening_allowed_now=lim.opening_allowed, orders_today=len(proxy.book.recs),
        spreads_open={str(k): v for k, v in proxy.book.open.items()})
    ib.disconnect()


def main(argv=sys.argv[1:]):
    cmd = argv[0] if argv else 'run'
    if cmd not in ('run', 'check'):
        sys.exit(__doc__)
    cfg = Config.from_env()
    asyncio.run((run if cmd == 'run' else check)(cfg, make_log(cfg.log_file)))


if __name__ == '__main__':
    main()
