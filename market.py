import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import re
import time

from transport import ApiError, request


PORTALS_ERRORS = {
    "PARTNER_INVALID_KEY",
    "PARTNER_KEY_DISABLED",
    "PARTNER_USER_BANNED",
    "PARTNER_SUBSCRIPTION_REQUIRED",
    "PARTNER_SUBSCRIPTION_EXPIRED",
    "RATE_LIMITED",
    "MARKET_FEED_UNAVAILABLE",
}


def describe_market_error(error):
    if not isinstance(error, ApiError):
        return "неожиданный формат ответа"
    if error.code in PORTALS_ERRORS:
        return f"{error} · {error.code}"
    if error.status in (401, 403):
        detail = ("JSON без известного кода Portals" if error.response_format == "JSON"
                  else error.response_format or "код Portals не получен")
        return f"{error} · {detail}"
    return str(error)


class Portals:
    def __init__(self, token, rate):
        self.headers = {"Authorization": f"partners {token}"}
        self.key_looks_complete = not any(character.isspace() for character in token) and not any(
            marker in token for marker in ("…", "...", "*"))
        self.interval = 1.05 / rate
        self.next_request = 0
        self.rate_lock = asyncio.Lock()

    async def get(self, path, *, authenticated=True, **params):
        async with self.rate_lock:
            await asyncio.sleep(max(0, self.next_request - time.monotonic()))
            self.next_request = time.monotonic() + self.interval
        return await request("https://portal-market.com/partners" + path,
                             params=params, headers=self.headers if authenticated else None)

    async def diagnostics(self):
        feed = "/market/actions/after"
        checks = (
            ("Поиск", "/nfts/search", {"limit": 1}),
            ("Лента", feed, {"after": now_cursor()}),
            ("Запрос бота", feed, feed_parameters(now_cursor())),
            ("Контроль без ключа", feed, {"after": now_cursor(), "authenticated": False}),
        )
        lines = ["Проверка Portals из Bothost"]
        if not self.key_looks_complete:
            lines.append("Проверьте PORTALS_API_KEY: в значении есть пробелы или символы маскировки.")
        for label, path, params in checks:
            try:
                await self.get(path, **params)
            except ApiError as error:
                status = describe_market_error(error)
            else:
                status = "HTTP 200"
            lines.append(f"{label}: {status}")
        return "\n".join(lines)

    async def cheapest(self, collection, backdrop=None):
        params = dict(collection_id=collection, status="listed",
                      sort_by="price asc", limit=2)
        if backdrop:
            params["filter_by_backdrops"] = backdrop
        return (await self.get("/nfts/search", **params))["results"]


def amount(value):
    try:
        price = Decimal(str(value))
        if price.is_finite() and price > 0:
            return price
    except InvalidOperation:
        pass
    return None


def format_amount(value):
    whole, _, fraction = format(value, "f").partition(".")
    fraction = fraction.rstrip("0")
    return f"{whole}.{fraction}" if fraction else whole


def backdrop_name(gift):
    return next((attr["value"] for attr in gift.get("attributes") or []
                 if attr.get("type") == "backdrop" and attr.get("value")), "")


@dataclass
class Deal:
    gift: dict
    mode: str
    price: Decimal
    floor: Decimal

    def message(self):
        gift = self.gift
        suffix = f" #{gift['external_collection_number']}" if gift.get("external_collection_number") else ""
        name = f"{gift.get('name') or 'Подарок'}{suffix}"
        backdrop = backdrop_name(gift)
        black = self.mode == "black"
        label = f"⬛ Чёрный фон · {backdrop}" if black else "🎁 Флор коллекции"
        discount = (1 - self.price / self.floor) * 100
        return (f"{label}\n{name}\n"
                f"Цена: {format_amount(self.price)} GRAM\n"
                f"Флор: {format_amount(self.floor)} GRAM\n"
                f"Ниже флора на {discount:.1f}%")


def compare(gift_id, expected_price, listings, mode):
    candidate = next((gift for gift in listings if gift.get("id") == gift_id), None)
    if not candidate or amount(candidate.get("price")) != expected_price:
        return None
    other_prices = [price for gift in listings
                    if gift.get("id") and gift["id"] != gift_id
                    if (price := amount(gift.get("price"))) is not None]
    if other_prices and expected_price * 10 <= min(other_prices) * 9:
        return Deal(candidate, mode, expected_price, min(other_prices))
    return None


def market_link(gift_id):
    if re.fullmatch(r"[a-fA-F0-9-]{36}", gift_id):
        return f"https://t.me/portals/market?startapp=gift_{gift_id}"
    return "https://t.me/portals/market"


def now_cursor():
    return datetime.now(timezone.utc).isoformat()


def feed_parameters(after):
    return {"after": after, "action_types": "listing,price_update", "limit": 100}


async def market_page(portals, after, black_names):
    try:
        page = await portals.get("/market/actions/after", **feed_parameters(after))
    except ApiError as error:
        if error.code == "MARKET_CURSOR_EXPIRED":
            return now_cursor(), [], False, True
        raise

    events = {}
    for action in page["actions"]:
        gift = action.get("nft") or {}
        price = amount(action.get("amount"))
        if gift.get("id") and gift.get("collection_id") and price is not None:
            events[gift["id"]] = (gift, price, action["created_at"])

    cheapest = {}
    found = []
    for gift, price, listed_at in events.values():
        collection = gift["collection_id"]
        backdrop = backdrop_name(gift)
        collection_floor = amount(gift.get("floor_price"))
        scopes = []
        # A gift priced above the reported collection minimum cannot be its cheapest listing.
        if collection_floor is None or price <= collection_floor:
            scopes.append(("general", None))
        if backdrop.casefold() in black_names:
            scopes.append(("black", backdrop))
        for mode, scope in scopes:
            key = (collection, scope)
            if key not in cheapest:
                cheapest[key] = await portals.cheapest(collection, scope)
            listings = cheapest[key]
            if scope:
                listings = [item for item in listings if backdrop_name(item).casefold() == scope.casefold()]
            deal = compare(gift["id"], price, listings, mode)
            if deal:
                found.append((listed_at, deal))

    last = page["actions"][-1]["created_at"] if page["actions"] else None
    more = bool(last and datetime.fromisoformat(page["next"]) == datetime.fromisoformat(last)
                and datetime.fromisoformat(page["next"]) > datetime.fromisoformat(after))
    return page["next"], found, more, False
