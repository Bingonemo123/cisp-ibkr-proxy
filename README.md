# CISP IBKR proxy

The proxy runs next to IB Gateway on the account holder's server. It holds the only connection to the account and
lets through only the orders listed below. The CISP strategy server connects to the proxy over mutual TLS and never
holds the IBKR login.

```
CISP strategy server ──TLS (both sides show a certificate)──> proxy ──> IB Gateway ──> IBKR account
                       market data never travels this way
```

## What the proxy allows

- **Opening orders:** a credit spread on SPX weekly options (SPXW) that expire today. It must sell one option and buy
  one further from the money, of the same type and quantity, as a DAY limit order. It is also refused unless all of
  these hold:
  - the time is inside an opening window (default 13:29:30–13:32:00 and 13:59:30–14:02:00, New York time);
  - the closing-only switch is off;
  - the order is at most `MAX_CONTRACTS` contracts;
  - today's opens together could lose at most `DAY_CAP` (default 15 %) of the account's net liquidation value, and stay
    within the optional `LOSS_BUDGET`. The value is taken once a day, and again when the proxy reconnects to the
    gateway.

  An opening order still working at the end of a window is cancelled by the proxy (the cancel is sent again until
  IBKR confirms it).
- **Closing orders:** an order that reverses a spread the proxy let through, either the whole spread or a buy-back of
  the option it sold, paying at most the spread's width. The proxy allows these at any time, because refusing a close
  would leave a losing position open. A close is refused only when the account's positions in its options differ
  from what the proxy let through (someone traded them by hand): those are yours to close by hand.
- **Reading:** the account's positions and account values, the orders and executions of the proxy's own API client
  (not those of TWS or another program on the same login), and contract descriptions.

The proxy never forwards the strategy's order as it came. It sends a new order made only of the fields it checked:
action, quantity, limit price, DAY, the account, the legs and an order reference. Every other field of an IBKR order
keeps its default. An order that asks for something the proxy would drop (a what-if check, `transmit=False`, a parent
or OCA group, an algorithm, conditions, start or end times) is refused instead.

**Keep this account for the strategy.** At start-up the proxy rebuilds its book from IBKR's executions and open
orders, and it refuses to start while the account holds SPXW options expiring today that those do not explain. The
day cap is computed in USD from the account's net liquidation value; an account whose base currency is not USD
reports no USD value, and every opening order is then refused.

Everything else is refused. That includes other products, market orders, naked options, other accounts, market data,
and any other API request. IBKR's API cannot move money, so neither can the proxy.

The rules are in [cisp_ibkr_proxy/rules.py](cisp_ibkr_proxy/rules.py) (about 240 lines). [SECURITY.md](SECURITY.md) lists what
a compromised strategy server could still do, and the order in which to read the code.

## Setup (about 15 minutes)

You need Docker with the compose plugin, and TCP 8443 open to the strategy server's address only. Docker publishes
ports past the host's own firewall (ufw, firewalld), so a rule there does not protect the port. Use the cloud
provider's firewall, or Docker's `DOCKER-USER` chain:

```sh
sudo iptables -I DOCKER-USER -p tcp -m conntrack ! --ctorigsrc STRATEGY-SERVER-IP --ctorigdstport 8443 -j DROP
```

An iptables rule is gone after a reboot, while the containers start again by themselves, so the provider's firewall
is the safer choice.

1. Get the code:

   ```sh
   git clone https://github.com/bingonemo123/cisp-ibkr-proxy && cd cisp-ibkr-proxy
   ```

2. Make the proxy's certificate and send `certs/proxy.pem` to CISP. It is public, so email is fine. Keep
   `certs/proxy.key` on this server. Put the `strategy.pem` you receive from CISP into `certs/`. Certificates last two
   years; make and exchange new ones before that, or the strategy can no longer connect, not even to close.

   ```sh
   ./make-cert.sh proxy
   sudo chown 10001 certs/proxy.key
   ```

3. Settings and password:

   ```sh
   cp .env.example .env          # fill in TWS_USERID, ACCOUNT, MAX_CONTRACTS (live: also TRADING_MODE=live, IB_PORT=4003)
   mkdir -p secrets data && sudo chown 10001 data
   read -rs PW && printf '%s' "$PW" > secrets/ib_password.txt && unset PW    # type the password, then Enter
   chmod 600 secrets/ib_password.txt && sudo chown 1000 secrets/ib_password.txt   # the gateway runs as uid 1000
   chmod 755 gateway-watchdog.sh                                                  # and must be able to read this
   ```

4. Check, then start. `check` connects once and prints the account, its net liquidation value and today's limits. It
   places nothing. It uses the proxy's client id, so run it while the proxy is stopped. A good check prints a line
   with `"event": "check"`, the account and `day_cap_dollars`; otherwise it says what failed.

   ```sh
   docker compose build                     # the proxy's image, from this checkout
   docker compose up -d ib-gateway          # then wait about a minute for the login
   docker compose run --rm proxy check
   docker compose up -d
   ```

   A live account asks for IBKR's two-factor approval on your phone at the first login and about once a week after
   that.

## If the gateway's login hangs

The gateway restarts itself every night at 23:59 New York time. Sometimes IBKR refuses its saved session, then or when
it reconnects about 15 minutes later, and the gateway waits on an error message.
[gateway-watchdog.sh](gateway-watchdog.sh) checks once a minute, inside the gateway's container, whether the gateway
is logged in. After 15 minutes without a login it restarts the container, and the gateway logs in anew. If that does
not help, it tries again after one more hour and a last time after four more, then stops, so that a wrong password is
not sent to IBKR over and over. Then look at `docker compose logs ib-gateway` and, once the cause is fixed, run
`docker compose up -d --force-recreate ib-gateway`.

On a live account a login with the password needs your approval on the phone. After such a restart the gateway stays
offline, and the phone asks again every few minutes, until you approve it.

`docker compose ps` shows the gateway as `healthy` while it is logged in, and `unhealthy` after about five minutes
without a login.

## Day to day

| What | How |
| --- | --- |
| See what the proxy did | `docker compose logs -f proxy`, or `data/proxy.jsonl` (one JSON line per event; every refused order is a `REFUSED` line with the reason) |
| Stop new positions, keep closes | `sudo touch data/closing-only` (`sudo rm data/closing-only` allows opens again) |
| Stop everything | `docker compose down`. Orders already working stay at IBKR; cancel them in TWS or the IBKR app if you want them gone. |
| Update | `git pull && docker compose build && docker compose up -d`, outside market hours. When the gateway's settings or its watchdog changed, also `docker compose up -d --force-recreate ib-gateway`; a live account then asks for your approval on the phone. |

## For CISP: connecting the strategy side

```python
from cisp_ibkr_proxy.client import make_remote_ib
ib = make_remote_ib('strategy.pem', 'strategy.key', 'proxy.pem')
await ib.connectAsync('proxy-host', 8443, clientId=45)   # the same CLIENT_ID as the proxy's .env
```

`ib` is an ordinary ib_async `IB`. Requests the proxy does not offer raise `PermissionError`. A refused new order
arrives as error 10901 (the trade is Cancelled). A refused change to a working order arrives as error 321, and the
order stays live. The strategy may make about 10 requests a second (bursts of 60, a login counts 10); faster
requests wait. Ids must follow one another as ib_async hands them out: each order or request id at most 100 above the
highest one used (a request the proxy does not offer raises after ib_async has taken its id, so avoid many of those).

## Tests

With Python 3.12:

```sh
pip install -r requirements.txt && pip install pytest hypothesis mutmut && pytest && mutmut run
```

The tests cover the rules, the book, the wire format, and the whole path: a real ib_async client, mutual TLS, the
proxy and a fake IB Gateway. A property test sends thousands of random order flows through the rules and the book.
Mutation testing (`mutmut`) changes the rules and the book one small edit at a time and checks that a test fails
each time.
