"""python tests/serve_stack.py CERT_DIR: a fake gateway and the proxy in their own process, for the synchronous test.
Prints the proxy's port, then serves until killed.  Every new order fills in full 50 ms after it is placed."""
import asyncio
import sys

from cisp_ibkr_proxy import server
from fake import Stack


async def main(tmp):
    s = Stack(tmp)
    await s.start_proxy()
    place = s.gw.placeOrder

    def place_and_fill(oid, contract, order):
        new = oid not in s.ex.orders
        place(oid, contract, order)
        if new:
            asyncio.get_running_loop().call_later(0.05, s.gw.fill, oid, int(order.totalQuantity), order.lmtPrice)

    s.gw.placeOrder = place_and_fill
    srv = await server.serve(s.proxy, s.cfg, s.log, host='127.0.0.1')
    print(srv.sockets[0].getsockname()[1], flush=True)
    await asyncio.Event().wait()


if __name__ == '__main__':
    asyncio.run(main(sys.argv[1]))
