"""Pure declarative Trading Domain plugin package."""

from .plugin import TradingDomain
from .quotes import (
    BinancePublicQuoteProvider,
    MarketQuote,
    MarketQuoteProvider,
    StaticQuoteProvider,
    build_quote_provider_from_spec,
    default_static_quotes,
)
from .schema import TRADING_SCHEMA_PACK, TRADING_TABLE_OWNERS

__all__ = [
    "BinancePublicQuoteProvider",
    "MarketQuote",
    "MarketQuoteProvider",
    "StaticQuoteProvider",
    "TRADING_SCHEMA_PACK",
    "TRADING_TABLE_OWNERS",
    "TradingDomain",
    "build_quote_provider_from_spec",
    "default_static_quotes",
]
