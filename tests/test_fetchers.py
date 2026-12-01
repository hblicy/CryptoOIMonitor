import unittest

from crypto_oi_monitor.sources import (
    ASTER_EXCHANGE_INFO_URL,
    ASTER_MARK_PRICE_URL,
    ASTER_OPEN_INTEREST_URL,
    BINANCE_EXCHANGE_INFO_URL,
    BINANCE_TICKERS_URL,
    BINANCE_MARK_PRICE_URL,
    BINANCE_OPEN_INTEREST_URL,
    BinanceInstrument,
    fetch_aster_open_interest,
    fetch_binance_open_interest,
    HYPERLIQUID_INFO_URL,
    KUCOIN_CONTRACTS_URL,
    MEXC_CONTRACTS_URL,
    MEXC_TICKERS_URL,
    fetch_binance_universe,
    fetch_hyperliquid_open_interest,
    fetch_kucoin_open_interest,
    fetch_mexc_open_interest,
)


class FakeHttpClient:
    def __init__(self) -> None:
        self.get_calls: list[tuple[str, dict[str, str] | None]] = []
        self.post_calls: list[tuple[str, dict[str, str]]] = []

    def get_json(self, url: str, params: dict[str, str] | None = None):
        self.get_calls.append((url, params))
        if url == BINANCE_EXCHANGE_INFO_URL:
            return {
                "symbols": [
                    {
                        "symbol": "ETHUSDT",
                        "baseAsset": "ETH",
                        "contractType": "PERPETUAL",
                        "quoteAsset": "USDT",
                        "status": "TRADING",
                    }
                ]
            }
        if url == BINANCE_TICKERS_URL:
            return [{"symbol": "ETHUSDT", "quoteVolume": "10000000"}]
        raise AssertionError(f"Unexpected GET: {url}")

    def post_json(self, url: str, payload: dict[str, str]):
        self.post_calls.append((url, payload))
        if url == HYPERLIQUID_INFO_URL:
            return [
                {"universe": [{"name": "ETH"}]},
                [{"openInterest": "5", "markPx": "3000"}],
            ]
        raise AssertionError(f"Unexpected POST: {url}")


class KucoinMexcClient:
    def __init__(self) -> None:
        self.get_calls: list[tuple[str, dict[str, str] | None]] = []

    def get_json(self, url: str, params: dict[str, str] | None = None):
        self.get_calls.append((url, params))
        if url == KUCOIN_CONTRACTS_URL:
            return {
                "data": [
                    {
                        "symbol": "ETHUSDTM",
                        "baseCurrency": "ETH",
                        "quoteCurrency": "USDT",
                        "settleCurrency": "USDT",
                        "status": "Open",
                        "isInverse": False,
                        "openInterest": "4",
                        "multiplier": "0.1",
                        "markPrice": "3000",
                    }
                ]
            }
        if url == MEXC_CONTRACTS_URL:
            return {
                "data": [
                    {
                        "symbol": "ETH_USDT",
                        "baseCoin": "ETH",
                        "quoteCoin": "USDT",
                        "settleCoin": "USDT",
                        "contractSize": "0.1",
                        "state": 0,
                    }
                ]
            }
        if url == MEXC_TICKERS_URL:
            return {
                "data": [
                    {"symbol": "ETH_USDT", "holdVol": "5", "fairPrice": "3000"}
                ]
            }
        raise AssertionError(f"Unexpected GET: {url}")


class BinanceFundingClient:
    def __init__(self, funding_rate):
        self.get_calls = []
        self.mark_price = {"symbol": "1000PEPEUSDT", "markPrice": "0.01"}
        if funding_rate is not None:
            self.mark_price["lastFundingRate"] = funding_rate

    def get_json(self, url, params=None):
        self.get_calls.append((url, params))
        if url == BINANCE_MARK_PRICE_URL:
            return [self.mark_price]
        if url == BINANCE_OPEN_INTEREST_URL and params == {"symbol": "1000PEPEUSDT"}:
            return {"openInterest": "200"}
        raise AssertionError(f"Unexpected GET: {url}")


class FetcherTests(unittest.TestCase):
    def test_fetches_all_aster_contracts_for_the_same_asset(self):
        class AsterClient:
            def get_json(self, url, params=None):
                symbols = ("XUSDT", "1000XUSDT")
                if url == ASTER_EXCHANGE_INFO_URL:
                    return {"symbols": [
                        {"symbol": symbol, "baseAsset": symbol.removesuffix("USDT"),
                         "quoteAsset": "USDT", "contractType": "PERPETUAL", "status": "TRADING"}
                        for symbol in symbols
                    ]}
                if url == ASTER_MARK_PRICE_URL:
                    return [{"symbol": symbol, "markPrice": "2"} for symbol in symbols]
                if url == ASTER_OPEN_INTEREST_URL:
                    return {"symbol": params["symbol"], "openInterest": "3"}
                raise AssertionError(url)

        contracts = fetch_aster_open_interest(AsterClient(), {"X"})
        self.assertEqual({item.symbol for item in contracts}, {"XUSDT", "1000XUSDT"})
        self.assertEqual(sum(item.oi_usd for item in contracts), 12)

    def test_preserves_latest_binance_funding_from_the_existing_mark_price_request(self):
        client = BinanceFundingClient("-0.00012345")
        result = fetch_binance_open_interest(
            client, {"PEPE": BinanceInstrument("PEPE", "1000PEPEUSDT")},
        )
        self.assertEqual(result[0].oi_usd, 2)
        self.assertEqual(getattr(result[0], "funding_rate", None), -0.00012345)
        self.assertEqual(client.get_calls, [
            (BINANCE_MARK_PRICE_URL, None),
            (BINANCE_OPEN_INTEREST_URL, {"symbol": "1000PEPEUSDT"}),
        ])

    def test_missing_binance_funding_keeps_open_interest_available(self):
        for rate in (None, "", "  "):
            with self.subTest(rate=rate):
                result = fetch_binance_open_interest(
                    BinanceFundingClient(rate),
                    {"PEPE": BinanceInstrument("PEPE", "1000PEPEUSDT")},
                )
                self.assertEqual(result[0].oi_usd, 2)
                self.assertIsNone(result[0].funding_rate)

    def test_rejects_invalid_binance_funding_instead_of_silently_accepting_it(self):
        for rate in ("NaN", "Infinity", "-Infinity", "invalid"):
            with self.subTest(rate=rate):
                with self.assertRaises(ValueError):
                    fetch_binance_open_interest(
                        BinanceFundingClient(rate),
                        {"PEPE": BinanceInstrument("PEPE", "1000PEPEUSDT")},
                    )

    def test_fetches_binance_universe_from_the_two_public_market_endpoints(self) -> None:
        client = FakeHttpClient()

        universe = fetch_binance_universe(client, 5_000_000)

        self.assertEqual(tuple(universe), ("ETH",))
        self.assertEqual(
            client.get_calls,
            [(BINANCE_EXCHANGE_INFO_URL, None), (BINANCE_TICKERS_URL, None)],
        )

    def test_fetches_hyperliquid_asset_contexts_with_meta_request(self) -> None:
        client = FakeHttpClient()

        result = fetch_hyperliquid_open_interest(client, {"ETH"})

        self.assertEqual(result[0].oi_usd, 15_000)
        self.assertEqual(client.post_calls, [(HYPERLIQUID_INFO_URL, {"type": "metaAndAssetCtxs"})])

    def test_fetches_kucoin_contracts_from_one_public_endpoint(self) -> None:
        client = KucoinMexcClient()

        result = fetch_kucoin_open_interest(client, {"ETH"})

        self.assertEqual(result[0].oi_usd, 1_200)
        self.assertEqual(client.get_calls, [(KUCOIN_CONTRACTS_URL, None)])

    def test_fetches_mexc_contracts_and_tickers_from_public_endpoints(self) -> None:
        client = KucoinMexcClient()

        result = fetch_mexc_open_interest(client, {"ETH"})

        self.assertEqual(result[0].oi_usd, 1_500)
        self.assertEqual(
            client.get_calls,
            [(MEXC_CONTRACTS_URL, None), (MEXC_TICKERS_URL, None)],
        )


if __name__ == "__main__":
    unittest.main()
