#!/usr/bin/env python3
"""
kraken_portfolio.py
--------------------
Fetches current portfolio data from Kraken including:
- Account balances
- Open positions
- Open orders
- Recent trade history
- P&L summary

Usage:
    python kraken_portfolio.py
    python kraken_portfolio.py --save          # saves output to portfolio_data.json
    python kraken_portfolio.py --verbose       # prints full detail
"""

import os
import sys
import json
import time
import hmac
import base64
import hashlib
import urllib.parse
import argparse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from dotenv import load_dotenv

# ── Project root (one level up from scripts/) ───────────────────────────────
PROJECT_ROOT = Path(__file__).resolve().parent.parent

# Load environment variables
load_dotenv(PROJECT_ROOT / ".env")

API_KEY    = os.getenv("KRAKEN_API_KEY", "")
API_SECRET = os.getenv("KRAKEN_API_SECRET", "")
BASE_CURRENCY = os.getenv("BASE_CURRENCY", "GBP")
BASE_URL   = "https://api.kraken.com"

# ── Colour helpers ────────────────────────────────────────────────────────────
GREEN  = "\033[92m"
RED    = "\033[91m"
YELLOW = "\033[93m"
CYAN   = "\033[96m"
BOLD   = "\033[1m"
RESET  = "\033[0m"
DIM    = "\033[2m"

def c(text, colour): return f"{colour}{text}{RESET}"
def header(title): print(f"\n{BOLD}{CYAN}{'─'*60}\n  {title}\n{'─'*60}{RESET}")

# ── Kraken auth ───────────────────────────────────────────────────────────────
def _sign(urlpath: str, data: dict, secret: str) -> str:
    postdata = urllib.parse.urlencode(data)
    encoded  = (str(data["nonce"]) + postdata).encode()
    msg      = urlpath.encode() + hashlib.sha256(encoded).digest()
    mac      = hmac.new(base64.b64decode(secret), msg, hashlib.sha512)
    return base64.b64encode(mac.digest()).decode()

def kraken_private(endpoint: str, params: dict | None = None, retries: int = 3) -> dict:
    """Call a private Kraken REST endpoint with retry on transient errors."""
    if not API_KEY or not API_SECRET:
        print(c("ERROR: KRAKEN_API_KEY / KRAKEN_API_SECRET not set in .env", RED))
        sys.exit(1)
    last_err = None
    for attempt in range(retries):
        urlpath = f"/0/private/{endpoint}"
        # Fresh nonce each attempt (nonce must always increase)
        data    = {"nonce": str(int(time.time() * 1000))}
        if params:
            data.update(params)
        headers = {
            "API-Key":  API_KEY,
            "API-Sign": _sign(urlpath, data, API_SECRET),
            "Content-Type": "application/x-www-form-urlencoded",
        }
        body = urllib.parse.urlencode(data).encode()
        try:
            req = urllib.request.Request(BASE_URL + urlpath, data=body, headers=headers)
            with urllib.request.urlopen(req, timeout=15) as resp:
                result = json.loads(resp.read().decode())
            errs = result.get("error", [])
            if errs and any("Rate" in str(e) or "Busy" in str(e) or "nonce" in str(e).lower() for e in errs):
                last_err = errs
                # Kraken Starter tier replenishes at ~0.33 pts/s; TradesHistory costs 2 pts.
                # Need at least 10s between retries to ensure recovery.
                wait = 10 * (2 ** attempt)
                time.sleep(wait)
                continue
            if errs:
                raise RuntimeError(f"Kraken API error: {errs}")
            return result["result"]
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            last_err = e
            if attempt < retries - 1:
                time.sleep(2 ** attempt)
    raise RuntimeError(f"Kraken private API failed after {retries} attempts: {last_err}")

def kraken_public(endpoint: str, params: dict | None = None, retries: int = 3) -> dict:
    """Call a public Kraken REST endpoint with retry on transient errors."""
    url = f"{BASE_URL}/0/public/{endpoint}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    last_err = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "kraken-portfolio/1.0"})
            with urllib.request.urlopen(req, timeout=15) as resp:
                result = json.loads(resp.read().decode())
            errs = result.get("error", [])
            if errs and any("Rate" in str(e) or "Busy" in str(e) for e in errs):
                time.sleep(2 ** attempt)
                continue
            if errs:
                raise RuntimeError(f"Kraken API error: {errs}")
            return result["result"]
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            last_err = e
            if attempt < retries - 1:
                time.sleep(2 ** attempt)
    raise RuntimeError(f"Kraken public API failed after {retries} attempts: {last_err}")

# ── Data fetchers ─────────────────────────────────────────────────────────────
def get_balances() -> dict:
    raw = kraken_private("Balance")
    # Filter out zero balances
    return {k: float(v) for k, v in raw.items() if float(v) > 0}

def get_trade_balance() -> dict:
    return kraken_private("TradeBalance", {"asset": "ZUSD"})

def get_open_orders() -> dict:
    return kraken_private("OpenOrders")

def get_open_positions() -> dict:
    return kraken_private("OpenPositions")

def get_closed_orders(count: int = 50) -> dict:
    return kraken_private("ClosedOrders", {"ofs": 0})

def get_trade_history(count: int = 50) -> dict:
    return kraken_private("TradesHistory", {"ofs": 0})


def get_ticker_prices(pairs: list[str]) -> dict:
    if not pairs:
        return {}
    return kraken_public("Ticker", {"pair": ",".join(pairs)})


# ── Asset name normalisation ──────────────────────────────────────────────────
ASSET_MAP = {
    "XXBT": "BTC", "XBT": "BTC", "XXRP": "XRP", "XETH": "ETH",
    "XLTC": "LTC", "XDOGE": "DOGE", "XXDG": "DOGE", "XXLM": "XLM", "XXMR": "XMR",
    "ZUSD": "USD", "ZGBP": "GBP", "ZEUR": "EUR", "ZCAD": "CAD",
    "SOL":  "SOL", "ADA": "ADA", "DOT": "DOT", "LINK": "LINK",
    "MATIC": "POL", "POL": "POL", "AVAX": "AVAX", "ATOM": "ATOM",
    "XETC": "ETC",
}

# Explicit pair overrides for assets whose Kraken pair symbol doesn't follow
# the standard {base}USD convention.
PAIR_OVERRIDES = {
    "DOGE": "XDGUSD",
    "ETC":  "XETCZUSD",
    "ETH":  "XETHZUSD",
    "BTC":  "XBTUSD",
    # BABY and LUNA may not be listed on Kraken — set to "" to skip pricing.
    # Update these once you confirm the correct Kraken symbols.
    "BABY": "",
    "LUNA": "",
}

# Assets to skip when pricing (no valid Kraken pair available)
SKIP_PRICING = {"BABY", "LUNA"}

def clean_asset(asset: str) -> str:
    return ASSET_MAP.get(asset, asset)

def asset_to_pair(asset: str, quote: str = "USD") -> str:
    """Convert asset name to Kraken pair string."""
    clean = clean_asset(asset)
    if clean in ("USD", "GBP", "EUR", "CAD") or clean in SKIP_PRICING:
        return ""
    if clean in PAIR_OVERRIDES:
        return PAIR_OVERRIDES[clean]
    return f"{clean}{quote}"

# ── Portfolio display ─────────────────────────────────────────────────────────
def display_portfolio(verbose: bool = False) -> dict:
    timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    print(f"\n{BOLD}{'='*60}")
    print(f"  🪙  KRAKEN PORTFOLIO SNAPSHOT")
    print(f"  {DIM}{timestamp}{RESET}{BOLD}")
    print(f"{'='*60}{RESET}")

    # ── Balances ──────────────────────────────────────────────────────────────
    header("💼 ACCOUNT BALANCES")
    balances = get_balances()

    # Get prices for non-fiat assets
    non_fiat = [a for a in balances if clean_asset(a) not in ("USD","GBP","EUR","CAD")]

    # Build map: queried_pair → clean_asset_name for reverse-lookup
    pair_to_clean = {}
    for a in non_fiat:
        p = asset_to_pair(a)
        if p:
            pair_to_clean[p] = clean_asset(a)
    pairs = list(pair_to_clean.keys())

    # asset_prices keyed by clean asset name (not pair string)
    # This avoids the Kraken ticker key mismatch problem where e.g.
    # querying "XBTUSD" returns a response keyed as "XXBTZUSD".
    asset_prices = {}
    if pairs:
        try:
            ticker_data = get_ticker_prices(pairs)
            for pair_key, data in ticker_data.items():
                price_val = float(data["c"][0])
                # Direct match
                if pair_key in pair_to_clean:
                    asset_prices[pair_to_clean[pair_key]] = price_val
                    continue
                # Fuzzy match: Kraken canonical key may differ from queried pair
                # e.g. query "XBTUSD" → response "XXBTZUSD"
                for qp, cn in pair_to_clean.items():
                    if qp in pair_key or pair_key in qp:
                        asset_prices[cn] = price_val
                        break

            # Fallback: individually fetch any assets still missing a price
            for qp, cn in pair_to_clean.items():
                if cn not in asset_prices:
                    try:
                        single = get_ticker_prices([qp])
                        for d in single.values():
                            asset_prices[cn] = float(d["c"][0])
                    except Exception:
                        pass
        except Exception as e:
            print(c(f"  ⚠ Could not fetch prices: {e}", YELLOW))

    # Fiat→USD rates so GBP/EUR cash isn't valued at $0 in the total
    fiat_usd_rates = {"USD": 1.0}
    fiat_pairs = {"GBP": "GBPUSD", "EUR": "EURUSD", "CAD": "USDCAD"}
    held_fiat = {clean_asset(a) for a in balances} & set(fiat_pairs)
    for fiat in held_fiat:
        try:
            tdata = get_ticker_prices([fiat_pairs[fiat]])
            rate = float(next(iter(tdata.values()))["c"][0])
            fiat_usd_rates[fiat] = (1.0 / rate) if fiat == "CAD" else rate
        except Exception:
            pass  # leave unpriced rather than guess

    total_usd   = 0.0
    balance_out = []
    for asset, amount in sorted(balances.items()):
        clean = clean_asset(asset)
        pair  = asset_to_pair(asset)
        price = asset_prices.get(clean, 0.0) or fiat_usd_rates.get(clean, 0.0)
        usd_val = amount * price
        total_usd += usd_val
        balance_out.append({
            "asset": clean, "raw_asset": asset, "amount": amount,
            "price_usd": price, "value_usd": usd_val
        })
        val_str = f"  ~${usd_val:>10,.2f}" if usd_val else ""
        price_str = f"@ ${price:,.4f}" if price else ""
        print(f"  {c(clean, BOLD):<8}  {amount:>18.8f}  {c(price_str, DIM)}{c(val_str, GREEN)}")

    print(f"\n  {BOLD}Total Portfolio Value:  {c(f'~${total_usd:,.2f} USD', GREEN)}{RESET}")

    # ── Trade balance ─────────────────────────────────────────────────────────
    header("📊 MARGIN / TRADE BALANCE")
    try:
        tb = get_trade_balance()
        fields = {
            "eb": "Equivalent Balance (USD)",
            "tb": "Trade Balance (USD)",
            "m":  "Margin Amount",
            "n":  "Unrealised P&L",
            "c":  "Cost Basis",
            "v":  "Floating Valuation",
            "e":  "Equity",
            "mf": "Free Margin",
            "ml": "Margin Level %",
        }
        for key, label in fields.items():
            val = tb.get(key)
            if val is not None:
                fval = float(val)
                colour = GREEN if fval >= 0 else RED
                print(f"  {label:<35} {c(f'${fval:,.2f}', colour)}")
    except Exception as e:
        print(c(f"  ⚠ Could not fetch trade balance: {e}", YELLOW))

    # ── Open Orders ───────────────────────────────────────────────────────────
    header("📋 OPEN ORDERS")
    orders_out = []
    try:
        open_orders = get_open_orders()
        orders = open_orders.get("open", {})
        if not orders:
            print(c("  No open orders.", DIM))
        else:
            for oid, o in orders.items():
                desc  = o.get("descr", {})
                order_type = desc.get("type", "?").upper()
                pair  = desc.get("pair", "?")
                price = desc.get("price", "0")
                vol   = o.get("vol", "0")
                # Kraken returns `opentm` (unix seconds) — when the order was
                # placed. Dropping it made "did I set this up before or after
                # that buy?" unanswerable from the saved data, so keep it.
                try:
                    opened_ts = float(o.get("opentm", 0) or 0)
                except (TypeError, ValueError):
                    opened_ts = 0.0
                opened_at = (datetime.fromtimestamp(opened_ts, tz=timezone.utc)
                             .strftime("%Y-%m-%d %H:%M:%S UTC") if opened_ts else None)
                age_days = round((time.time() - opened_ts) / 86400, 1) if opened_ts else None
                # vol_exec: a partially filled order still shows its full vol,
                # which reads as more coverage than the order actually still has.
                try:
                    vol_exec = float(o.get("vol_exec", 0) or 0)
                except (TypeError, ValueError):
                    vol_exec = 0.0
                colour = GREEN if order_type == "BUY" else RED
                age_str = f"  {c(f'placed {opened_at[:10]} ({age_days:.0f}d ago)', DIM)}" if opened_at else ""
                print(f"  {c(order_type, colour):<6}  {pair:<12}  vol={float(vol):.6f}  @ ${float(price):,.4f}  [{oid[:8]}...]{age_str}")
                orders_out.append({
                    "id": oid, "type": order_type, "pair": pair,
                    "price": float(price), "volume": float(vol),
                    "volume_executed": vol_exec,
                    "volume_remaining": max(0.0, float(vol) - vol_exec),
                    "opened_ts": opened_ts or None,
                    "opened_at": opened_at,
                    "age_days": age_days,
                })
    except Exception as e:
        print(c(f"  ⚠ Could not fetch open orders: {e}", YELLOW))

    # ── Open Positions ────────────────────────────────────────────────────────
    header("📈 OPEN POSITIONS (Margin Trading)")
    try:
        positions = get_open_positions()
        if not positions:
            print(c("  No open margin positions.", DIM))
        else:
            for pid, p in positions.items():
                pair   = p.get("pair", "?")
                ptype  = p.get("type", "?").upper()
                vol    = float(p.get("vol", 0))
                cost   = float(p.get("cost", 0))
                net    = float(p.get("net", 0))
                colour = GREEN if net >= 0 else RED
                print(f"  {c(ptype, colour):<6}  {pair:<12}  vol={vol:.6f}  cost=${cost:,.2f}  net={c(f'${net:,.2f}', colour)}")
    except Exception as e:
        print(c(f"  ⚠ Could not fetch positions: {e}", YELLOW))

    # ── Recent Trades ─────────────────────────────────────────────────────────
    header("🔁 RECENT TRADE HISTORY (last 20)")
    try:
        trades_result = get_trade_history()
        trades        = trades_result.get("trades", {})
        recent        = sorted(trades.items(), key=lambda x: x[1]["time"], reverse=True)[:20]
        if not recent:
            print(c("  No trade history found.", DIM))
        else:
            total_fees = 0.0
            for tid, t in recent:
                ts       = datetime.fromtimestamp(t["time"], tz=timezone.utc).strftime("%Y-%m-%d %H:%M")
                ttype    = t.get("type", "?").upper()
                pair     = t.get("pair", "?")
                price    = float(t.get("price", 0))
                vol      = float(t.get("vol", 0))
                cost     = float(t.get("cost", 0))
                fee      = float(t.get("fee", 0))
                total_fees += fee
                colour   = GREEN if ttype == "BUY" else RED
                print(f"  {c(ttype, colour):<6}  {pair:<12}  {vol:.6f} @ ${price:,.4f}  cost=${cost:,.2f}  fee=${fee:.4f}  {DIM}{ts}{RESET}")
            if verbose:
                print(f"\n  {DIM}Total fees in shown trades: ${total_fees:.4f}{RESET}")
    except Exception as e:
        print(c(f"  ⚠ Could not fetch trade history: {e}", YELLOW))

    print(f"\n{BOLD}{'='*60}{RESET}\n")

    # Return structured data for saving
    return {
        "timestamp": timestamp,
        "balances": balance_out,
        "total_value_usd": total_usd,
        "open_orders": orders_out,
    }


# ── Entry point ───────────────────────────────────────────────────────────────
def main():
    parser = argparse.ArgumentParser(description="Fetch Kraken portfolio data")
    parser.add_argument("--save",        action="store_true", help="Save output to portfolio_data.json")
    parser.add_argument("--verbose",     action="store_true", help="Show additional detail")
    parser.add_argument("--json",        action="store_true", help="Print JSON output only (for piping)")
    args = parser.parse_args()

    try:
        data = display_portfolio(verbose=args.verbose)

        if args.save or args.json:
            # Full structured save
            full_data = {
                "timestamp": data["timestamp"],
                "balances":  data["balances"],
                "total_value_usd": data["total_value_usd"],
                "open_orders": data["open_orders"],
            }
            if args.save:
                path = PROJECT_ROOT / "data" / "portfolio_data.json"
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps(full_data, indent=2))
                print(f"  ✅ Portfolio data saved → {path.resolve()}\n")

            if args.json:
                print(json.dumps(full_data, indent=2))
    except KeyboardInterrupt:
        print("\nAborted.")
    except Exception as e:
        print(c(f"\nFATAL ERROR: {e}", RED))
        sys.exit(1)


if __name__ == "__main__":
    main()
