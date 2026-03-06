"""
Polymarket BTC 5-Minute Up/Down Trading Bot
============================================
Strategy: Place limit BUY orders on both UP and DOWN at $0.36 at the start
of each 5-minute round. If one fills within 60s, cancel the other and place
a SELL limit at $0.56. Global stop-loss at $75 equity (25% drawdown from $100).

Dependencies:
    pip install py-clob-client python-dotenv requests

Configuration:
    Copy .env.example to .env and fill in your API credentials.

Run:
    python polymarket_bot.py
"""

import os
import time
import logging
import sys
from decimal import Decimal
from datetime import datetime, timezone
from typing import Optional
from dotenv import load_dotenv

from py_clob_client.client import ClobClient
from py_clob_client.clob_types import (
    OrderArgs,
    OrderType,
    TradeParams,
    OpenOrderParams,
    BookParams,
)
from py_clob_client.constants import POLYGON

# ---------------------------------------------------------------------------
# Logging setup
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler("bot.log", encoding="utf-8"),
    ],
)
log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
load_dotenv()

API_KEY        = os.getenv("POLY_API_KEY", "")
API_SECRET     = os.getenv("POLY_API_SECRET", "")
API_PASSPHRASE = os.getenv("POLY_API_PASSPHRASE", "")
PRIVATE_KEY    = os.getenv("POLY_PRIVATE_KEY", "")  # wallet private key (hex)
CHAIN_ID       = int(os.getenv("POLY_CHAIN_ID", str(int(POLYGON))))

# Market token IDs – fill these in from the Polymarket UI or API.
# Each 5-min BTC round has two outcome tokens: UP and DOWN.
# These IDs change every round; see fetch_current_round() below.
BTC_MARKET_SLUG = os.getenv("BTC_MARKET_SLUG", "btc-up-or-down-5-minute")

# Strategy constants
STARTING_CAPITAL  = Decimal("20.00")
STOP_LOSS_EQUITY  = Decimal("15.00")  # 25% drawdown from $20
BUY_PRICE         = Decimal("0.36")
SELL_PRICE        = Decimal("0.56")
ORDER_SHARES      = Decimal("13")
FILL_WINDOW_SECS  = 60       # monitor fills for this many seconds per round
POLL_INTERVAL     = 2        # seconds between fill-check polls
ROUND_DURATION    = 300      # seconds in a 5-minute round
POST_ROUND_BUFFER = 10       # extra seconds to wait after a round closes

# ---------------------------------------------------------------------------
# Bot state
# ---------------------------------------------------------------------------
class BotState:
    def __init__(self):
        self.equity: Decimal = STARTING_CAPITAL
        self.realized_pnl: Decimal = Decimal("0")
        self.total_trades: int = 0
        self.total_wins: int = 0

    def update_equity(self, delta: Decimal):
        self.equity += delta
        self.realized_pnl += delta
        log.info(
            "Equity update: delta=%s  equity=%s  realized_pnl=%s",
            delta, self.equity, self.realized_pnl,
        )

    def check_stop_loss(self) -> bool:
        return self.equity <= STOP_LOSS_EQUITY

# ---------------------------------------------------------------------------
# Polymarket client helpers
# ---------------------------------------------------------------------------
def build_client() -> ClobClient:
    """Build and authenticate the CLOB client."""
    if not PRIVATE_KEY:
        raise ValueError("POLY_PRIVATE_KEY is not set in .env")
    client = ClobClient(
        host="https://clob.polymarket.com",
        chain_id=CHAIN_ID,
        key=PRIVATE_KEY,
        signature_type=0,   # EOA signing
        funder=None,
    )
    if API_KEY and API_SECRET and API_PASSPHRASE:
        client.set_api_creds(
            api_key=API_KEY,
            api_secret=API_SECRET,
            api_passphrase=API_PASSPHRASE,
        )
    else:
        # Derive credentials from private key on first run
        creds = client.derive_api_key()
        log.info("Derived API creds: %s", creds)
    return client


def get_or_create_api_key(client: ClobClient):
    """Derive API key if not configured and log it for the user to save."""
    try:
        resp = client.get_api_keys()
        if resp and len(resp.get("data", [])) > 0:
            return
    except Exception:
        pass
    creds = client.derive_api_key()
    log.warning(
        "IMPORTANT – save these credentials to your .env:\n"
        "  POLY_API_KEY=%s\n  POLY_API_SECRET=%s\n  POLY_API_PASSPHRASE=%s",
        creds.api_key, creds.api_secret, creds.api_passphrase,
    )


# ---------------------------------------------------------------------------
# Market / round helpers
# ---------------------------------------------------------------------------
def fetch_current_round(client: ClobClient) -> Optional[dict]:
    """
    Fetch the active BTC 5-minute Up/Down market round.
    Returns a dict with keys: market_id, up_token_id, down_token_id,
    end_time (Unix timestamp), or None if unavailable.

    NOTE: Polymarket's CLOB API does not expose a dedicated "get current round"
    endpoint for event-style markets.  The recommended approach is to query the
    Gamma Markets REST API which indexes all Polymarket events.
    """
    import requests
    try:
        # Gamma Markets REST API (public, no auth required)
        url = "https://gamma-api.polymarket.com/markets"
        params = {
            "slug": BTC_MARKET_SLUG,
            "active": "true",
            "closed": "false",
            "limit": 1,
        }
        resp = requests.get(url, params=params, timeout=10)
        resp.raise_for_status()
        markets = resp.json()
        if not markets:
            log.warning("No active BTC 5-min market found via Gamma API.")
            return None
        m = markets[0]
        tokens = m.get("tokens", [])
        up_token   = next((t for t in tokens if "up"   in t["outcome"].lower()), None)
        down_token = next((t for t in tokens if "down" in t["outcome"].lower()), None)
        if not up_token or not down_token:
            log.warning("Could not identify UP/DOWN tokens in market: %s", m)
            return None
        end_ts = int(
            datetime.fromisoformat(
                m["endDate"].replace("Z", "+00:00")
            ).timestamp()
        )
        return {
            "market_id":    m["conditionId"],
            "up_token_id":  up_token["token_id"],
            "down_token_id": down_token["token_id"],
            "end_time":     end_ts,
            "question":     m.get("question", ""),
        }
    except Exception as exc:
        log.error("fetch_current_round error: %s", exc)
        return None


def seconds_until_next_round(current_round: dict) -> float:
    """Seconds remaining until the current round ends."""
    now = time.time()
    return max(0.0, current_round["end_time"] - now)


# ---------------------------------------------------------------------------
# Order management
# ---------------------------------------------------------------------------
def place_limit_buy(
    client: ClobClient,
    token_id: str,
    price: Decimal,
    size: Decimal,
    label: str,
) -> Optional[str]:
    """Place a GTC limit BUY order. Returns order_id or None on failure."""
    args = OrderArgs(
        token_id=token_id,
        price=float(price),
        size=float(size),
        side="BUY",
    )
    for attempt in range(1, 4):
        try:
            resp = client.create_and_post_order(args)
            order_id = resp.get("orderID") or resp.get("order_id")
            log.info("BUY %s placed [%s]: id=%s price=%s size=%s",
                     label, attempt, order_id, price, size)
            return order_id
        except Exception as exc:
            log.warning("BUY %s attempt %d failed: %s", label, attempt, exc)
            time.sleep(2 ** attempt)
    return None


def place_limit_sell(
    client: ClobClient,
    token_id: str,
    price: Decimal,
    size: Decimal,
    label: str,
) -> Optional[str]:
    """Place a GTC limit SELL order. Returns order_id or None on failure."""
    args = OrderArgs(
        token_id=token_id,
        price=float(price),
        size=float(size),
        side="SELL",
    )
    for attempt in range(1, 4):
        try:
            resp = client.create_and_post_order(args)
            order_id = resp.get("orderID") or resp.get("order_id")
            log.info("SELL %s placed [%s]: id=%s price=%s size=%s",
                     label, attempt, order_id, price, size)
            return order_id
        except Exception as exc:
            log.warning("SELL %s attempt %d failed: %s", label, attempt, exc)
            time.sleep(2 ** attempt)
    return None


def cancel_order(client: ClobClient, order_id: str, label: str = "") -> bool:
    """Cancel a single order by ID. Returns True on success."""
    for attempt in range(1, 4):
        try:
            client.cancel(order_id=order_id)
            log.info("Cancelled order %s (%s)", order_id, label)
            return True
        except Exception as exc:
            log.warning("Cancel %s attempt %d failed: %s", order_id, attempt, exc)
            time.sleep(2 ** attempt)
    return False


def cancel_all_open_orders(client: ClobClient) -> None:
    """Cancel every open order on the account."""
    try:
        client.cancel_all()
        log.info("Cancelled ALL open orders.")
    except Exception as exc:
        log.error("cancel_all failed: %s", exc)


def get_order_status(client: ClobClient, order_id: str) -> Optional[dict]:
    """Return order dict or None."""
    try:
        return client.get_order(order_id)
    except Exception as exc:
        log.debug("get_order(%s) error: %s", order_id, exc)
        return None


def is_filled(order: dict) -> bool:
    """Return True if the order is fully filled."""
    status = (order.get("status") or "").upper()
    size_matched = Decimal(str(order.get("size_matched", "0")))
    size         = Decimal(str(order.get("size", "1")))
    return status == "MATCHED" or (size > 0 and size_matched >= size)


# ---------------------------------------------------------------------------
# Core trading logic for one round
# ---------------------------------------------------------------------------
def run_round(client: ClobClient, state: BotState, round_info: dict) -> None:
    """
    Execute the strategy for a single 5-minute BTC round.
    """
    log.info("=== NEW ROUND === %s | equity=%.2f", round_info["question"], state.equity)

    up_token   = round_info["up_token_id"]
    down_token = round_info["down_token_id"]

    # Place both limit BUY orders
    up_order_id   = place_limit_buy(client, up_token,   BUY_PRICE, ORDER_SHARES, "UP")
    down_order_id = place_limit_buy(client, down_token, BUY_PRICE, ORDER_SHARES, "DOWN")

    if not up_order_id and not down_order_id:
        log.error("Both BUY orders failed to place. Skipping round.")
        return

    # Monitor fills for up to FILL_WINDOW_SECS
    deadline = time.time() + FILL_WINDOW_SECS
    filled_side  = None   # "UP" or "DOWN"
    sell_order_id = None

    while time.time() < deadline:
        time.sleep(POLL_INTERVAL)

        # Check UP fill
        if up_order_id and filled_side is None:
            up_order = get_order_status(client, up_order_id)
            if up_order and is_filled(up_order):
                log.info("UP order FILLED! Cancelling DOWN and placing SELL.")
                filled_side = "UP"
                if down_order_id:
                    cancel_order(client, down_order_id, "DOWN (cancel after UP fill)")
                sell_order_id = place_limit_sell(
                    client, up_token, SELL_PRICE, ORDER_SHARES, "UP"
                )
                break

        # Check DOWN fill
        if down_order_id and filled_side is None:
            down_order = get_order_status(client, down_order_id)
            if down_order and is_filled(down_order):
                log.info("DOWN order FILLED! Cancelling UP and placing SELL.")
                filled_side = "DOWN"
                if up_order_id:
                    cancel_order(client, up_order_id, "UP (cancel after DOWN fill)")
                sell_order_id = place_limit_sell(
                    client, down_token, SELL_PRICE, ORDER_SHARES, "DOWN"
                )
                break

    # Neither filled in 60s – cancel both
    if filled_side is None:
        log.info("No fill within %ds. Cancelling both orders.", FILL_WINDOW_SECS)
        if up_order_id:
            cancel_order(client, up_order_id, "UP (timeout)")
        if down_order_id:
            cancel_order(client, down_order_id, "DOWN (timeout)")
        return

    # Wait for SELL to fill (or round to expire)
    round_end = round_info["end_time"]
    log.info("Waiting for SELL %s order to fill...", filled_side)

    while time.time() < round_end + POST_ROUND_BUFFER:
        time.sleep(POLL_INTERVAL)
        if not sell_order_id:
            break
        sell_order = get_order_status(client, sell_order_id)
        if sell_order and is_filled(sell_order):
            # Calculate P&L: bought at 0.36, sold at 0.56 → +$0.20/share
            gross_profit = (SELL_PRICE - BUY_PRICE) * ORDER_SHARES
            # Approx fee: Polymarket charges ~2% of notional on maker fills
            fee = SELL_PRICE * ORDER_SHARES * Decimal("0.02")
            net_profit = gross_profit - fee
            state.update_equity(net_profit)
            state.total_trades += 1
            state.total_wins   += 1
            log.info(
                "SELL filled! gross=+%.2f  fee=%.2f  net=+%.2f  equity=%.2f",
                gross_profit, fee, net_profit, state.equity,
            )
            return

    # SELL did not fill – position still open at round end
    # The token will resolve to $1.00 (win) or $0.00 (loss) at settlement
    log.warning(
        "SELL order for %s did NOT fill before round end. "
        "Position will settle at market resolution.",
        filled_side,
    )
    # Conservative worst-case: assume the position settles at $0 (loss)
    loss = BUY_PRICE * ORDER_SHARES
    state.update_equity(-loss)
    state.total_trades += 1
    log.warning(
        "Assumed worst-case loss: -%.2f  equity=%.2f", loss, state.equity
    )


# ---------------------------------------------------------------------------
# Stop-loss shutdown
# ---------------------------------------------------------------------------
def emergency_shutdown(client: ClobClient, state: BotState) -> None:
    """Cancel all orders and log final state, then exit."""
    log.critical(
        "STOP-LOSS TRIGGERED! Equity=%.2f <= threshold=%.2f",
        state.equity, STOP_LOSS_EQUITY,
    )
    cancel_all_open_orders(client)
    log.critical(
        "Final stats | equity=%.2f | realized_pnl=%.2f | trades=%d | wins=%d",
        state.equity, state.realized_pnl, state.total_trades, state.total_wins,
    )
    sys.exit(1)


# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------
def main() -> None:
    log.info("Starting Polymarket BTC 5-min trading bot.")
    log.info("Starting capital: $%.2f | Stop-loss at: $%.2f",
             STARTING_CAPITAL, STOP_LOSS_EQUITY)

    client = build_client()
    get_or_create_api_key(client)
    state  = BotState()

    while True:
        # Check stop-loss before every round
        if state.check_stop_loss():
            emergency_shutdown(client, state)

        # Fetch current active round
        round_info = fetch_current_round(client)
        if round_info is None:
            log.warning("Could not fetch round info. Retrying in 30s...")
            time.sleep(30)
            continue

        remaining = seconds_until_next_round(round_info)

        # If the round has less than 90s left, wait for the next one
        if remaining < 90:
            wait = remaining + POST_ROUND_BUFFER
            log.info(
                "Round ends in %.0fs (< 90s). Waiting %.0fs for next round.",
                remaining, wait,
            )
            time.sleep(wait)
            continue

        # Run the strategy for this round
        try:
            run_round(client, state, round_info)
        except Exception as exc:
            log.error("Unexpected error in run_round: %s", exc, exc_info=True)
            cancel_all_open_orders(client)

        # Check stop-loss after the round
        if state.check_stop_loss():
            emergency_shutdown(client, state)

        # Wait for the current round to finish before starting the next
        remaining = seconds_until_next_round(round_info)
        if remaining > 0:
            log.info("Round ends in %.0fs. Waiting...", remaining)
            time.sleep(remaining + POST_ROUND_BUFFER)


if __name__ == "__main__":
    main()
