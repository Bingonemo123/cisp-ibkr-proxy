"""The proxy's listening side: mutual TLS, one strategy session at a time (a new login replaces the old one)."""
import asyncio

from . import client, wire

HELLO_TIMEOUT = 10
MAX_BUFFER = 8 * wire.MAX_LINE      # a strategy that stops reading is cut off instead of filling the proxy's memory
RATE, BURST = 10, 60                # requests per second the strategy may make on average, and at once, over all
                                    # its sessions.  ib_async sends at most 45 messages a second to the gateway and
                                    # queues the rest: a flood must not delay the proxy's own cancels.  An order
                                    # counts 3 (it may need 2 lookups), a login 10.
LOGIN = 10


class Pace:
    """A token bucket shared by all sessions: take() waits until the next request may go."""

    def __init__(self):
        loop = asyncio.get_running_loop()
        self.time, self.tokens, self.last = loop.time, BURST, loop.time()

    async def take(self, cost):
        now = self.time()
        self.tokens = min(BURST, self.tokens + (now - self.last) * RATE) - cost
        self.last = now
        if self.tokens < 0:
            await asyncio.sleep(-self.tokens / RATE)


class Link:
    """What the proxy sends to one strategy session through."""

    def __init__(self, writer):
        self.writer = writer

    def send(self, batch):
        self.write({'cb': batch})

    def write(self, msg):
        if self.writer.is_closing():
            return
        self.writer.write(wire.dumps(msg))
        if self.writer.transport.get_write_buffer_size() > MAX_BUFFER:
            self.close()

    def close(self):
        self.writer.close()


async def serve(proxy, cfg, log, host='0.0.0.0'):
    ctx = client.tls_context('server', cfg.tls_cert, cfg.tls_key, cfg.strategy_cert)
    pace = Pace()
    return await asyncio.start_server(lambda r, w: session(proxy, r, w, log, pace), host, cfg.listen_port, ssl=ctx,
                                      limit=wire.MAX_LINE + 1)


async def session(proxy, reader, writer, log, pace):
    peer = writer.get_extra_info('peername')
    link, why, pinger = None, 'the strategy closed the connection', None
    try:
        await pace.take(LOGIN)
        hello = wire.loads(await asyncio.wait_for(reader.readline(), HELLO_TIMEOUT))
        if hello.get('op') != 'hello':
            raise ValueError('the first message must be hello')
        link = Link(writer)
        try:
            info = proxy.attach(link, hello)
        except ValueError:
            link = None
            raise
        link.write({'hello': info})
        log('session', peer=str(peer), session=info['session'])
        pinger = asyncio.create_task(_ping(link))
        while not writer.is_closing():
            line = await asyncio.wait_for(reader.readline(), client.IDLE)
            if not line:
                break
            msg = wire.loads(line)
            if msg.get('op') == 'ping':
                continue
            await pace.take(3 if msg.get('op') == 'placeOrder' else 1)
            await proxy.handle(msg.get('op'), wire.dec(msg.get('args', [])))
        else:
            why = 'closed by the proxy'
    except TimeoutError:
        why = f'nothing from the strategy for {client.IDLE} s'
    except Exception as e:
        why = f'{type(e).__name__}: {e}'
        if link is None and not writer.is_closing():
            writer.write(wire.dumps({'refused': why}))
            log('login_refused', peer=str(peer), why=why)
    finally:
        if pinger:
            pinger.cancel()
        if link is not None:
            proxy.detach(link, why)
        writer.close()


async def _ping(link):
    while True:
        await asyncio.sleep(client.PING)
        link.write({'ping': 1})
