"""The v2 markets endpoints and the expansion of a /v2/markets body into one dict per market."""

import httpx
import pytest

from paradex_py.api.api_client import ParadexApiClient
from paradex_py.api.http_client import HttpClient
from paradex_py.api.markets_v2 import expand_markets_v2
from paradex_py.environment import TESTNET

BTC_PERP_CONFIG = {
    "asset_kind": "PERP",
    "base_currency": "BTC",
    "settlement_currency": "USDC",
    "order_size_increment": "0.0001",
    "price_tick_size": "0.1",
    "max_open_orders": 100,
    "funding_period_hours": 8,
    "delta1_cross_margin_params": {"imf_base": "0.02", "mmf_factor": "0.5"},
}


def _perp_row(symbol: str, **extra):
    return {
        "symbol": symbol,
        "asset_kind": "PERP",
        "base_currency": "BTC",
        "quote_currency": "USD",
        "open_at": 0,
        "tags": [],
        "trading_mode": "STANDARD",
        **extra,
    }


class TestExpandMarketsV2:
    def test_a_market_has_its_configs_fields_and_its_own(self):
        (market,) = expand_markets_v2({"configs": [BTC_PERP_CONFIG], "results": [_perp_row("BTC-USD-PERP")]})

        assert market == {**BTC_PERP_CONFIG, **_perp_row("BTC-USD-PERP")}

    def test_overrides_replace_the_configs_fields_and_none_removes_one(self):
        row = _perp_row(
            "BTC-USD-PERP",
            overrides={"max_open_orders": 20, "funding_period_hours": None, "min_notional": "10"},
        )

        (market,) = expand_markets_v2({"configs": [BTC_PERP_CONFIG], "results": [row]})

        assert market["max_open_orders"] == 20
        assert market["min_notional"] == "10"
        assert "funding_period_hours" not in market
        assert "overrides" not in market
        assert market["price_tick_size"] == "0.1"

    def test_an_override_reaches_only_its_own_market(self):
        rows = [_perp_row("BTC-USD-PERP", overrides={"max_open_orders": 20}), _perp_row("BTC-USD-PERP-2")]

        first, second = expand_markets_v2({"configs": [BTC_PERP_CONFIG], "results": rows})

        assert first["max_open_orders"] == 20
        assert second["max_open_orders"] == 100
        assert BTC_PERP_CONFIG["max_open_orders"] == 100

    def test_a_config_is_matched_by_asset_kind_and_base_currency(self):
        option_config = {"asset_kind": "OPTION", "base_currency": "BTC", "price_tick_size": "5"}
        eth_config = {**BTC_PERP_CONFIG, "base_currency": "ETH", "price_tick_size": "0.01"}
        option_row = {"symbol": "BTC-USD-26DEC26-90000-C", "asset_kind": "OPTION", "base_currency": "BTC"}
        eth_row = {**_perp_row("ETH-USD-PERP"), "base_currency": "ETH"}
        body = {"configs": [BTC_PERP_CONFIG, option_config, eth_config], "results": [eth_row, option_row]}

        eth, option = expand_markets_v2(body)

        assert (eth["symbol"], eth["price_tick_size"]) == ("ETH-USD-PERP", "0.01")
        assert (option["symbol"], option["price_tick_size"]) == ("BTC-USD-26DEC26-90000-C", "5")

    def test_a_row_without_its_config_keeps_its_own_fields(self):
        row = {**_perp_row("SOL-USD-PERP"), "base_currency": "SOL"}

        assert expand_markets_v2({"configs": [BTC_PERP_CONFIG], "results": [row]}) == [row]

    def test_an_empty_body_has_no_markets(self):
        assert expand_markets_v2({}) == []
        assert expand_markets_v2({"configs": None, "results": None}) == []


class TestMarketsV2Endpoints:
    """The v2 markets calls, against a mock transport."""

    def _client(self, enable_compression: bool = True) -> ParadexApiClient:
        self.requests: list[httpx.Request] = []

        def respond(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            return httpx.Response(200, json={"results": []})

        transport = httpx.Client(transport=httpx.MockTransport(respond))
        return ParadexApiClient(
            env=TESTNET, http_client=HttpClient(http_client=transport, enable_compression=enable_compression)
        )

    @pytest.mark.parametrize(
        ("call", "url"),
        [
            (
                lambda c: c.fetch_markets_v2({"asset_kind": "PERP,OPTION", "base_asset": "BTC"}),
                "https://api.testnet.paradex.trade/v2/markets?asset_kind=PERP%2COPTION&base_asset=BTC",
            ),
            (
                lambda c: c.fetch_markets_summary_v2({"symbol": "BTC-USD-PERP,USDC"}),
                "https://api.testnet.paradex.trade/v2/markets/summary?symbol=BTC-USD-PERP%2CUSDC",
            ),
            (
                lambda c: c.fetch_markets_summary_underlyings({"base_asset": "BTC,ETH"}),
                "https://api.testnet.paradex.trade/v2/markets/summary/underlyings?base_asset=BTC%2CETH",
            ),
            (lambda c: c.fetch_markets_v2(), "https://api.testnet.paradex.trade/v2/markets"),
        ],
    )
    def test_each_call_reads_its_v2_endpoint(self, call, url):
        assert call(self._client()) == {"results": []}

        (request,) = self.requests
        assert (request.method, str(request.url)) == ("GET", url)

    @pytest.mark.parametrize("enable_compression", [True, False])
    def test_the_v2_calls_ask_for_gzip_whatever_the_clients_compression(self, enable_compression):
        client = self._client(enable_compression=enable_compression)

        client.fetch_markets_v2()
        client.fetch_markets_summary_v2({"asset_kind": "PERP"})
        client.fetch_markets_summary_underlyings()
        client.fetch_markets()

        *v2, v1 = self.requests
        assert [r.headers.get_list("Accept-Encoding") for r in v2] == [["gzip"]] * 3
        assert (v1.headers["Accept-Encoding"] == "identity") is (not enable_compression)
        assert all(r.headers["User-Agent"] == v1.headers["User-Agent"] for r in v2)
