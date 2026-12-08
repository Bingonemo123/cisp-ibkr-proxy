"""The strategy side: an ib_async IB whose connection goes to the proxy instead of IB Gateway.

    ib = make_remote_ib('strategy.pem', 'strategy.key', 'proxy.pem')
    await ib.connectAsync('proxy.example.com', 8443, clientId=CLIENT_ID)     # then use ib as usual

RemoteClient replaces ib_async's Client.  The requests in wire.OPS go to the proxy as JSON; any other request raises,
so a strategy that asks for something the proxy does not offer fails loudly instead of waiting.  The proxy's callbacks
are fed into ib_async's own Wrapper, so trades, fills, positions and account values behave exactly as with a gateway.
"""
import asyncio
import logging
import ssl

import ib_async as ia

from . import wire

PING = 5            # seconds between pings
IDLE = 60           # seconds of silence after which the link counts as dead (a busy strategy may not read for a while)


def tls_context(purpose, cert, key, peer_cert) -> ssl.SSLContext:
    """Mutual TLS that trusts exactly one certificate: the other side's (self-signed, so no hostname check)."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT if purpose == 'client' else ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    ctx.load_cert_chain(cert, key)
    ctx.load_verify_locations(peer_cert)
    ctx.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_REQUIRED
    return ctx


class RemoteClient(ia.Client):
    def __init__(self, wrapper, ssl_context):
        super().__init__(wrapper)
        self.ssl_context = ssl_context
        self._logger = logging.getLogger('cisp_ibkr_proxy.client')
        self._writer = None
        self._tasks = []

    # ------------------------------------------------------------------ connection
    async def connectAsync(self, host, port, clientId, timeout=2.0):
        self.host, self.port, self.clientId = host, int(port), int(clientId)
        self.connState = ia.Client.CONNECTING
        try:
            reader, self._writer = await asyncio.wait_for(asyncio.open_connection(
                host, self.port, ssl=self.ssl_context, limit=wire.MAX_LINE + 1), timeout or None)
            self._write({'op': 'hello', 'version': wire.VERSION, 'client_id': self.clientId})
            line = await asyncio.wait_for(reader.readline(), timeout or None)
            if not line:            # TLS 1.3: a certificate the proxy does not trust shows only here
                raise ConnectionError('the proxy closed the connection without answering: does it trust this '
                                      'certificate, and do we have its current one?')
            answer = wire.loads(line)
            if 'hello' not in answer:
                raise ConnectionError(f'the proxy refused the login: {answer.get("refused", answer)}')
            hello = answer['hello']
            if hello['version'] != wire.VERSION:
                raise ConnectionError(f'the proxy speaks version {hello["version"]}, this client {wire.VERSION}')
            self._serverVersion = hello['server_version']
            self._accounts = list(hello['accounts'])
            self.updateReqId(hello['next_id'])
            self._hasReqId = self._apiReady = True
            self.connState = ia.Client.CONNECTED
            self.wrapper.managedAccounts(','.join(self._accounts))
            self._tasks = [asyncio.create_task(self._read(reader)), asyncio.create_task(self._ping())]
            self._logger.info(f'connected to the proxy at {host}:{port}, session {hello["session"]}')
            self.apiStart.emit()
        except BaseException as e:
            self.disconnect()
            self.apiError.emit(f'API connection failed: {e!r}')
            raise

    def disconnect(self):
        self.connState = ia.Client.DISCONNECTED
        self._close()
        self.reset()

    def _close(self):
        try:
            me = asyncio.current_task()
        except RuntimeError:                        # called from synchronous code: ib.disconnect() outside the loop
            me = None
        for t in self._tasks:
            if t is not me:
                t.cancel()
        self._tasks = []
        if self._writer is not None:
            self._writer.close()
            self._writer = None

    def _lost(self, why):
        """The link died (not a disconnect() of ours): ib_async's Client._onSocketDisconnected, with one difference.
        ib_async's wrapper.connectionClosed also emits its process-wide globalErrorEvent, which aborts whatever
        blocking call the strategy is in on ANY connection.  Here only this connection's own requests fail."""
        was_ready = self.isReady()
        self._logger.error(f'proxy link lost: {why}')
        self.apiError.emit(why)
        self._close()
        self.wrapper.setEventsDone()
        if was_ready:
            error = ConnectionError('Socket disconnect')
            for future in self.wrapper._futures.values():
                if not future.done():
                    future.set_exception(error)
            self.wrapper.reset()
        self.reset()
        if was_ready:
            self.apiEnd.emit()

    async def _read(self, reader):
        why = 'the proxy closed the connection'
        try:
            while True:
                line = await asyncio.wait_for(reader.readline(), IDLE)
                if not line:
                    break
                msg = wire.loads(line)
                self.wrapper.tcpDataArrived()               # as ib_async's Client does around each read
                for name, args in msg.get('cb', []):
                    if name not in wire.CALLBACKS:
                        raise ValueError(f'callback {name!r} is not allowed')
                    try:
                        getattr(self.wrapper, name)(*wire.dec(args))
                    except Exception:
                        self._logger.exception(f'error in callback {name}')   # as ib_async's Decoder does
                self.wrapper.tcpDataProcessed()
        except asyncio.CancelledError:
            raise
        except TimeoutError:
            why = f'nothing from the proxy for {IDLE} s'
        except Exception as e:
            why = f'{type(e).__name__}: {e}'
        self._lost(why)

    async def _ping(self):
        while True:
            await asyncio.sleep(PING)
            self._write({'op': 'ping'})

    def _write(self, msg):
        if self._writer is None or self._writer.is_closing():
            return                                  # a ping after the link died: nothing to do
        self._writer.write(wire.dumps(msg))

    # ------------------------------------------------------------------ requests
    def send(self, *fields, makeEmpty=True):
        raise PermissionError('this request is not offered by the proxy (only ' + ', '.join(sorted(wire.OPS)) + ')')

    def sendMsg(self, msg):
        self.send()


def _request(name):
    def request(self, *args):
        if self._writer is None or self._writer.is_closing():
            raise ConnectionError('Not connected')  # as ib_async's Client.send: fail at once, not after a timeout
        self._write({'op': name, 'args': wire.enc(list(args))})
    request.__name__ = name
    return request


for _name in wire.OPS:
    setattr(RemoteClient, _name, _request(_name))


def make_remote_ib(cert, key, proxy_cert) -> ia.IB:
    """An ib_async IB that connects to the proxy.  cert/key: this strategy server's; proxy_cert: the proxy's."""
    ib = ia.IB()
    ib.client = RemoteClient(ib.wrapper, tls_context('client', cert, key, proxy_cert))
    ib.client.apiEnd += ib.disconnectedEvent
    return ib
