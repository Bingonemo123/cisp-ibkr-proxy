# Security

## What a strategy server can and cannot do through the proxy

Assume the worst: the CISP strategy server, or its certificate key, is in someone else's hands. Through the proxy
they can only:

- **Open credit spreads** on SPXW options expiring today. This works only inside the opening windows, with the
  closing-only switch off, and within `MAX_CONTRACTS` per order. Together, the day's opens can lose at most `DAY_CAP`
  of the account's value, taken once a day and again when the proxy reconnects to the gateway. The worst they can do
  is lose up to that cap each day, until you notice. You can stop it at once with `sudo touch data/closing-only` or
  `docker compose down`.
- **Close spreads the proxy opened**, at any time. A close may pay at most the spread's width, the most the spread can
  be worth at expiry: a whole spread for its width, or the sold option alone for the narrowest width among the
  spreads that sold it. So a close can never cost more than the day cap already counted for the open (the width less
  the credit). A limit order fills at the market price or better. A close is refused when the account's positions in
  its options differ from the proxy's book, for example after you closed them by hand.
- **Change the price** of an order still working. A change is judged again like a new order. A finished order cannot
  be changed, and a change never lowers what an open counts against the day cap.
- **Cancel orders** that came through the proxy.
- **Read** the account's positions and account values, and the orders and executions of the proxy's own API client.

They cannot:

- trade anything else, or make any order other than a DAY limit order;
- sell an option the spread does not cover, trade another account, or change account settings;
- move money: the IBKR API has no such request;
- see the IBKR login. It is used only by IB Gateway, on this server;
- restart the gateway or run anything on this server. The script that restarts a hung gateway
  ([gateway-watchdog.sh](gateway-watchdog.sh)) runs inside the gateway's own container, takes no input from the
  network and has no access to Docker.

The proxy checks each order against IBKR's own description of every contract. It looks the contract up itself and
never trusts the order's own description. It then sends a new order built only from the fields it checked, so no
other field of the strategy's order reaches IBKR. Text fields must be short printable ASCII, and a NUL character
anywhere in a message ends the session.

## Reading the code

About 1,450 lines in all, with one dependency (ib_async); most of client.py runs only on the strategy side. In order
of importance:

1. [cisp_ibkr_proxy/rules.py](cisp_ibkr_proxy/rules.py): which orders are allowed. Pure functions.
2. [cisp_ibkr_proxy/book.py](cisp_ibkr_proxy/book.py): the spreads the proxy let through, kept from IBKR's fills.
3. [cisp_ibkr_proxy/proxy.py](cisp_ibkr_proxy/proxy.py): connects the rules to IB Gateway. The only place an order is sent
   is `place()`, and only after `rules.judge` has allowed it.
4. [cisp_ibkr_proxy/wire.py](cisp_ibkr_proxy/wire.py): the message format, with the lists of allowed requests (`OPS`) and
   callbacks.
5. [cisp_ibkr_proxy/server.py](cisp_ibkr_proxy/server.py) and [cisp_ibkr_proxy/client.py](cisp_ibkr_proxy/client.py): the TLS link.
   The strategy side uses `client.py`; your server uses only its TLS settings and timings.
6. [gateway-watchdog.sh](gateway-watchdog.sh), about 40 lines of shell: restarts a gateway whose login hangs. It runs
   in the gateway's container, where the IBKR password is also readable.

## Connection

- Mutual TLS 1.3. Each side trusts exactly one certificate: the other side's. You make the proxy's key on your
  server, and it never leaves it.
- Only port 8443 is published. Allow it from the strategy server's address only, in the cloud provider's firewall or
  Docker's `DOCKER-USER` chain (Docker publishes ports past ufw). The gateway's API port is reachable only from the
  proxy, inside the compose network.
- Only one strategy session is open at a time. A new login replaces the old one. All sessions together may make
  about 10 requests a second (a login counts 10), so a flood cannot delay the proxy's own cancels. Every order or
  request id may be at most 100 above the highest one used, so ids cannot be run up to IBKR's limit in less than
  weeks. Orders are judged one at a time.
- An order IBKR rejects is cancelled once by the proxy, so that it becomes final and frees what it held.
- If a start-up request to the gateway times out, or the account holds today's SPXW options the proxy's own orders
  do not explain, the proxy does not start serving; it retries every 10 seconds and logs why. It still cancels its
  own opening orders outside the windows meanwhile.

## Reporting a problem

Write to the CISP contact you have. A problem that could let an order through that the rules should refuse comes
first.
