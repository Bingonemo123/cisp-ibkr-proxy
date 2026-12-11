"""Settings, all from environment variables.  .env.example explains those to fill in; the others have defaults."""
import datetime
import os
from dataclasses import dataclass
from pathlib import Path


def windows(text: str):
    """'13:29:30-13:32:00,13:59:30-14:02:00' -> [(time, time), ...] (New York time)."""
    out = []
    for part in text.split(','):
        a, b = (datetime.time.fromisoformat(x.strip()) for x in part.split('-'))
        if not a < b:
            raise ValueError(f'window {part!r}: the start must be before the end')
        out.append((a, b))
    return out


@dataclass(frozen=True)
class Config:
    account: str
    ib_host: str
    ib_port: int
    client_id: int
    listen_port: int
    tls_cert: str
    tls_key: str
    strategy_cert: str
    day_cap: float              # fraction of the day's starting net liquidation value
    max_contracts: int
    loss_budget: float | None   # dollars; None = no budget
    start_equity: float | None  # dollars the budget is measured from
    windows: tuple
    switch_file: str
    log_file: str

    def switch_on(self) -> bool:
        return Path(self.switch_file).exists()

    @classmethod
    def from_env(cls, env=os.environ):
        def get(k, default=None):
            v = env.get(k, default)
            if v is None or v == '':
                raise ValueError(f'{k} is not set')
            return v
        budget = env.get('LOSS_BUDGET') or None
        cfg = cls(
            account=get('ACCOUNT'), ib_host=get('IB_HOST', 'ib-gateway'), ib_port=int(get('IB_PORT', '4004')),
            client_id=int(get('CLIENT_ID')), listen_port=int(get('LISTEN_PORT', '8443')),
            tls_cert=get('TLS_CERT', '/certs/proxy.pem'), tls_key=get('TLS_KEY', '/certs/proxy.key'),
            strategy_cert=get('STRATEGY_CERT', '/certs/strategy.pem'),
            day_cap=float(get('DAY_CAP', '0.15')), max_contracts=int(get('MAX_CONTRACTS')),
            loss_budget=float(budget) if budget else None,
            start_equity=float(get('START_EQUITY')) if budget else None,
            windows=tuple(windows(get('OPEN_WINDOWS', '13:29:30-13:32:00,13:59:30-14:02:00'))),
            switch_file=get('SWITCH_FILE', '/data/closing-only'), log_file=get('LOG_FILE', '/data/proxy.jsonl'))
        if not 0 < cfg.day_cap <= 1:
            raise ValueError('DAY_CAP must be above 0 and at most 1')
        if cfg.client_id < 1:           # 0 would also receive the orders typed by hand in TWS
            raise ValueError('CLIENT_ID must be at least 1')
        if cfg.max_contracts < 1:
            raise ValueError('MAX_CONTRACTS must be at least 1')
        if cfg.loss_budget is not None and cfg.loss_budget <= 0:
            raise ValueError('LOSS_BUDGET must be above 0')
        return cfg
