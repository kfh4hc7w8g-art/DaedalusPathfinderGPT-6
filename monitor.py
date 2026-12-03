import json
import os
import sys
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.error import URLError, HTTPError

from coinbase.rest import RESTClient

STATE_PATH = Path("state.json")
THRESHOLD = Decimal(os.getenv("ALERT_THRESHOLD", "0.10"))
REARM_BELOW = Decimal(os.getenv("REARM_BELOW", "0.05"))
QUOTE = os.getenv("QUOTE_CURRENCY", "USD")
NTFY_SERVER = os.getenv("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
TOPIC = os.getenv("NTFY_TOPIC", "").strip()


def field(obj, name, default=None):
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def as_dict(obj):
    if hasattr(obj, "to_dict"):
        return obj.to_dict()
    if isinstance(obj, dict):
        return obj
    return vars(obj)


def dec(value):
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return Decimal("0")


def notify(title, message):
    if not TOPIC:
        raise RuntimeError("Missing NTFY_TOPIC secret.")
    url = f"{NTFY_SERVER}/{TOPIC}"
    req = Request(
        url,
        data=message.encode("utf-8"),
        headers={
            "Title": title,
            "Priority": "5",
            "Tags": "chart_with_upwards_trend",
            "Content-Type": "text/plain; charset=utf-8",
        },
        method="POST",
    )
    with urlopen(req, timeout=20) as response:
        if response.status < 200 or response.status >= 300:
            raise RuntimeError(f"ntfy returned HTTP {response.status}")


def load_state():
    if not STATE_PATH.exists():
        return {"assets": {}}
    with STATE_PATH.open("r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict) or not isinstance(data.get("assets"), dict):
        raise RuntimeError("state.json is invalid; refusing to reset baselines.")
    return data


def get_accounts(client):
    result = []
    cursor = None
    for _ in range(20):
        kwargs = {"limit": 250}
        if cursor:
            kwargs["cursor"] = cursor
        page = client.get_accounts(**kwargs)
        result.extend(list(field(page, "accounts", []) or []))
        if not field(page, "has_next", False):
            break
        cursor = field(page, "cursor")
        if not cursor:
            break
    return result


def account_total(account):
    # Coinbase account balances are returned as decimal strings inside objects.
    available = field(account, "available_balance", {}) or {}
    hold = field(account, "hold", {}) or {}
    available_value = field(available, "value", 0)
    hold_value = field(hold, "value", 0)
    return dec(available_value) + dec(hold_value)


def main():
    api_key = os.getenv("COINBASE_API_KEY", "").strip()
    api_secret = os.getenv("COINBASE_API_SECRET", "").strip()
    if not api_key or not api_secret:
        raise RuntimeError("Missing Coinbase API credentials.")

    if os.getenv("SEND_TEST_NOTIFICATION", "").lower() == "true":
        notify("Coinbase monitor test", "Push notifications are connected. The 10-minute Coinbase monitor is ready to run.")

    client = RESTClient(api_key=api_key, api_secret=api_secret, timeout=20)
    accounts = get_accounts(client)

    # Aggregate balances by currency. Only assets with a live USD product are monitored.
    balances = {}
    for account in accounts:
        currency = str(field(account, "currency", "") or "").upper()
        if not currency or currency == QUOTE:
            continue
        amount = account_total(account)
        if amount > 0:
            balances[currency] = balances.get(currency, Decimal("0")) + amount

    state = load_state()
    old_assets = state["assets"]
    new_assets = {}
    alerts = []
    skipped = []

    for currency in sorted(balances):
        product_id = f"{currency}-{QUOTE}"
        try:
            product = client.get_product(product_id)
            price = dec(field(product, "price"))
            if price <= 0:
                skipped.append(currency)
                continue
        except Exception:
            # Unsupported, delisted, or non-USD-quoted assets are not guessed.
            skipped.append(currency)
            continue

        previous = old_assets.get(currency)
        if not previous:
            new_assets[currency] = {
                "baseline_price": str(price),
                "alerted": False,
            }
            continue

        baseline = dec(previous.get("baseline_price"))
        alerted = bool(previous.get("alerted", False))
        if baseline <= 0:
            baseline = price

        change = (price / baseline) - Decimal("1")
        if change >= THRESHOLD and not alerted:
            alerts.append((currency, price, baseline, change))
            alerted = True
        elif alerted and change < REARM_BELOW:
            alerted = False

        new_assets[currency] = {
            "baseline_price": str(baseline),
            "alerted": alerted,
        }

    # A first successful run establishes the baseline; it does not claim a gain.
    state["assets"] = new_assets
    STATE_PATH.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    if alerts:
        lines = []
        for currency, price, baseline, change in alerts:
            lines.append(
                f"{currency}: +{change * 100:.2f}% "
                f"(baseline ${baseline:,.8f} → now ${price:,.8f})"
            )
        notify("Coinbase holding +10% alert", "\n".join(lines))
        print("Alerts sent:\n" + "\n".join(lines))
    else:
        print(f"Checked {len(new_assets)} holdings; no new +{THRESHOLD * 100}% alerts.")
    if skipped:
        print("Skipped assets without a supported live USD product: " + ", ".join(skipped))


if __name__ == "__main__":
    try:
        main()
    except (HTTPError, URLError) as exc:
        print(f"Network/API error: {exc}", file=sys.stderr)
        raise
    except Exception as exc:
        print(f"Monitor failed: {exc}", file=sys.stderr)
        raise
