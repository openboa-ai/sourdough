"""Read-only market quote providers for the Trading Domain plugin (zero API keys)."""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from time import time_ns
from typing import Protocol

from ....errors import DomainRefused

_INSTRUMENT_RE = re.compile(r"^[A-Z0-9][A-Z0-9._/-]{1,31}$")
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost"})
_MINOR_SCALE = Decimal("100")
USD_QUOTE_ASSETS = frozenset({"USD", "USDT", "USDC", "FDUSD", "BUSD", "TUSD"})
_KNOWN_QUOTE_SUFFIXES = (
    "USDT",
    "USDC",
    "FDUSD",
    "BUSD",
    "TUSD",
    "USD",
    "BTC",
    "ETH",
    "BNB",
    "EUR",
    "GBP",
    "JPY",
)

BINANCE_PUBLIC_TICKER_ENDPOINTS: dict[str, str] = {
    "spot": "https://api.binance.com/api/v3/ticker/price",
    "usdm_futures": "https://fapi.binance.com/fapi/v1/ticker/price",
}


class QuoteRefused(DomainRefused):
    """A market quote request or observation failed validation."""


def normalize_instrument_id(raw: str) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise QuoteRefused("instrument_id must be a non-empty string")
    cleaned = raw.strip().upper()
    if _INSTRUMENT_RE.fullmatch(cleaned) is None:
        raise QuoteRefused(f"Invalid instrument_id '{raw}'")
    return cleaned


def to_venue_symbol(instrument_id: str) -> str:
    norm = normalize_instrument_id(instrument_id)
    symbol = norm.replace("-", "").replace("/", "").replace("_", "")
    if not symbol.isalnum() or len(symbol) < 4:
        raise QuoteRefused(f"Cannot derive venue symbol from '{instrument_id}'")
    return symbol


def instrument_quote_asset(instrument_id: str) -> str | None:
    """Extract the quote currency/asset from an instrument identifier (e.g. 'ETH-BTC' -> 'BTC')."""
    norm = normalize_instrument_id(instrument_id)
    for sep in ("-", "/", "_"):
        if sep in norm:
            base, quote = norm.split(sep, 1)
            if base and quote:
                return quote
    for suffix in _KNOWN_QUOTE_SUFFIXES:
        if norm.endswith(suffix) and len(norm) > len(suffix):
            return suffix
    return None


def assert_instrument_compatible_with_currency(
    instrument_id: str, book_currency: str
) -> str:
    """Ensure the instrument's quote asset matches the trading book's denomination currency."""
    clean_currency = (book_currency or "USD").strip().upper()
    quote_asset = instrument_quote_asset(instrument_id)
    if quote_asset is None:
        raise QuoteRefused(
            f"Cannot determine quote asset for instrument '{instrument_id}'; "
            f"use an explicit pair matching book currency '{clean_currency}' (e.g. BTC-USDT)"
        )
    if clean_currency == "USD":
        if quote_asset not in USD_QUOTE_ASSETS:
            raise QuoteRefused(
                f"Instrument '{instrument_id}' quote asset '{quote_asset}' is not USD-denominated "
                f"and cannot trade on a USD book"
            )
    elif quote_asset != clean_currency:
        raise QuoteRefused(
            f"Instrument '{instrument_id}' quote asset '{quote_asset}' does not match "
            f"book currency '{clean_currency}'"
        )
    return quote_asset


def decimal_price_to_minor_units(price_str: str | Decimal) -> int:
    try:
        dec = price_str if isinstance(price_str, Decimal) else Decimal(str(price_str))
    except (InvalidOperation, ValueError) as exc:
        raise QuoteRefused(f"Invalid decimal quote price: {price_str!r}") from exc
    if not dec.is_finite() or dec <= 0:
        raise QuoteRefused(f"Quote price must be positive: {price_str!r}")
    scaled = int((dec * _MINOR_SCALE).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    if scaled <= 0:
        raise QuoteRefused(f"Quote price rounds to zero minor units: {price_str!r}")
    return scaled


@dataclass(frozen=True)
class MarketQuote:
    instrument_id: str
    price_minor_units: int
    observed_at_ns: int
    source: str

    def __post_init__(self) -> None:
        norm = normalize_instrument_id(self.instrument_id)
        if norm != self.instrument_id:
            object.__setattr__(self, "instrument_id", norm)
        if type(self.price_minor_units) is not int or self.price_minor_units <= 0:
            raise QuoteRefused("price_minor_units must be a positive integer")
        if type(self.observed_at_ns) is not int or self.observed_at_ns <= 0:
            raise QuoteRefused("observed_at_ns must be a positive integer")
        if not isinstance(self.source, str) or not self.source.strip():
            raise QuoteRefused("quote source must be non-empty")


class MarketQuoteProvider(Protocol):
    def latest_quote(self, instrument_id: str) -> MarketQuote | None: ...

    def latest_quotes(
        self, instrument_ids: Sequence[str]
    ) -> dict[str, MarketQuote]: ...


class StaticQuoteProvider:
    """Deterministic in-memory quote provider for offline tests."""

    def __init__(self, quotes: Mapping[str, MarketQuote]) -> None:
        self._by_id: dict[str, MarketQuote] = {}
        self._by_symbol: dict[str, MarketQuote] = {}
        for key, quote in quotes.items():
            norm = normalize_instrument_id(key)
            self._by_id[norm] = quote
            self._by_symbol[to_venue_symbol(norm)] = quote

    def set_quote(self, quote: MarketQuote) -> None:
        self._by_id[quote.instrument_id] = quote
        self._by_symbol[to_venue_symbol(quote.instrument_id)] = quote

    def latest_quote(self, instrument_id: str) -> MarketQuote | None:
        norm = normalize_instrument_id(instrument_id)
        hit = self._by_id.get(norm)
        if hit is not None:
            return hit
        sym_hit = self._by_symbol.get(to_venue_symbol(norm))
        if sym_hit is None:
            return None
        return MarketQuote(
            instrument_id=norm,
            price_minor_units=sym_hit.price_minor_units,
            observed_at_ns=sym_hit.observed_at_ns,
            source=sym_hit.source,
        )

    def latest_quotes(self, instrument_ids: Sequence[str]) -> dict[str, MarketQuote]:
        out: dict[str, MarketQuote] = {}
        for raw in instrument_ids:
            norm = normalize_instrument_id(raw)
            quote = self.latest_quote(norm)
            if quote is not None:
                out[norm] = quote
        return out


class BinancePublicQuoteProvider:
    """Read-only public price ticker provider for Binance Spot / USD-M Futures."""

    def __init__(
        self,
        *,
        market_kind: str = "spot",
        base_url_override: str | None = None,
        allow_loopback_override: bool = False,
        timeout_seconds: float = 5.0,
    ) -> None:
        if market_kind not in BINANCE_PUBLIC_TICKER_ENDPOINTS:
            raise QuoteRefused(f"Unsupported Binance market_kind: {market_kind}")
        if base_url_override is not None:
            if not allow_loopback_override:
                raise QuoteRefused(
                    "base_url_override requires allow_loopback_override=True"
                )
            parsed = urllib.parse.urlparse(base_url_override)
            if parsed.scheme not in ("http", "https") or (
                parsed.hostname not in _LOOPBACK_HOSTS
            ):
                raise QuoteRefused("base_url_override must target loopback only")
        self._market_kind = market_kind
        self._base_url_override = (
            base_url_override.rstrip("/") if base_url_override is not None else None
        )
        self._timeout_seconds = timeout_seconds

    @property
    def _ticker_url(self) -> str:
        if self._base_url_override is not None:
            suffix = (
                "/api/v3/ticker/price"
                if self._market_kind == "spot"
                else "/fapi/v1/ticker/price"
            )
            return f"{self._base_url_override}{suffix}"
        return BINANCE_PUBLIC_TICKER_ENDPOINTS[self._market_kind]

    def latest_quote(self, instrument_id: str) -> MarketQuote | None:
        norm = normalize_instrument_id(instrument_id)
        symbol = to_venue_symbol(norm)
        url = f"{self._ticker_url}?{urllib.parse.urlencode({'symbol': symbol})}"
        req = urllib.request.Request(
            url,
            headers={"Accept": "application/json", "User-Agent": "sourdough-quotes/1"},
            method="GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=self._timeout_seconds) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            return None
        if not isinstance(payload, dict) or "price" not in payload:
            return None
        try:
            price_minor = decimal_price_to_minor_units(str(payload["price"]))
        except QuoteRefused:
            return None
        return MarketQuote(
            instrument_id=norm,
            price_minor_units=price_minor,
            observed_at_ns=time_ns(),
            source=f"binance-public-{self._market_kind}",
        )

    def latest_quotes(self, instrument_ids: Sequence[str]) -> dict[str, MarketQuote]:
        out: dict[str, MarketQuote] = {}
        for raw in instrument_ids:
            norm = normalize_instrument_id(raw)
            quote = self.latest_quote(norm)
            if quote is not None:
                out[norm] = quote
        return out


def default_static_quotes() -> StaticQuoteProvider:
    now = time_ns()
    return StaticQuoteProvider(
        {
            "BTC-USDT": MarketQuote("BTC-USDT", 9_500_000, now, "static-sandbox"),
            "ETH-USDT": MarketQuote("ETH-USDT", 320_000, now, "static-sandbox"),
            "SOL-USDT": MarketQuote("SOL-USDT", 18_500, now, "static-sandbox"),
        }
    )


def build_quote_provider_from_spec(spec: str) -> MarketQuoteProvider:
    cleaned = (spec or "").strip().lower()
    if cleaned == "binance-spot":
        return BinancePublicQuoteProvider(market_kind="spot")
    if cleaned == "binance-futures":
        return BinancePublicQuoteProvider(market_kind="usdm_futures")
    if cleaned in ("", "static", "sandbox"):
        return default_static_quotes()
    raise QuoteRefused(f"Unsupported quote source '{spec}'")


__all__ = [
    "BinancePublicQuoteProvider",
    "MarketQuote",
    "MarketQuoteProvider",
    "QuoteRefused",
    "StaticQuoteProvider",
    "USD_QUOTE_ASSETS",
    "assert_instrument_compatible_with_currency",
    "build_quote_provider_from_spec",
    "decimal_price_to_minor_units",
    "default_static_quotes",
    "instrument_quote_asset",
    "normalize_instrument_id",
    "to_venue_symbol",
]
