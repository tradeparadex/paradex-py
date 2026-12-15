"""fetch_margin_config builds the backtester's margin config from the v2 markets listing."""

import pytest

from paradex_py.margin.config import fetch_margin_config

IMF = {"long_itm": "0.2", "premium_multiplier": "1", "short_itm": "0.15", "short_otm": "0.1", "short_put_cap": "0.5"}
MMF = {
    "long_itm": "0.1",
    "premium_multiplier": "0.5",
    "short_itm": "0.075",
    "short_otm": "0.05",
    "short_put_cap": "0.5",
}

MARKETS_V2 = {
    "configs": [
        {
            "asset_kind": "PERP",
            "base_currency": "BTC",
            "delta1_cross_margin_params": {"imf_base": "0.02", "mmf_factor": "0.5"},
            "fee_config": {"api_fee": {"taker_fee": {"fee": "0.0003"}}},
        },
        {
            "asset_kind": "OPTION",
            "base_currency": "BTC",
            "option_cross_margin_params": {"imf": IMF, "mmf": MMF},
            "fee_config": {"api_fee": {"taker_fee": {"fee": "0.0005"}}},
        },
    ],
    "results": [
        {"symbol": "BTC-USD-PERP", "asset_kind": "PERP", "base_currency": "BTC"},
        {"symbol": "BTC-USD-26DEC26-90000-C", "asset_kind": "OPTION", "base_currency": "BTC"},
        {
            "symbol": "BTC-USD-26DEC26-95000-C",
            "asset_kind": "OPTION",
            "base_currency": "BTC",
            "overrides": {"option_cross_margin_params": {"imf": {**IMF, "long_itm": "0.3"}, "mmf": MMF}},
        },
    ],
}


class _Client:
    def fetch_markets_v2(self):
        return MARKETS_V2

    def fetch_portfolio_margin_config(self):
        return {"results": []}


def test_each_markets_params_come_from_its_config_or_its_overrides():
    config = fetch_margin_config(_Client(), "BTC")

    assert config["mode"] == "XM"
    assert config["perp_params"] == {"BTC-USD-PERP": {"imf_base": 0.02, "mmf_factor": 0.5}}
    options = config["option_params"]
    assert set(options) == {"BTC-USD-26DEC26-90000-C", "BTC-USD-26DEC26-95000-C"}
    assert options["BTC-USD-26DEC26-90000-C"]["imf"]["long_itm"] == 0.2
    assert options["BTC-USD-26DEC26-95000-C"]["imf"]["long_itm"] == 0.3
    assert options["BTC-USD-26DEC26-95000-C"]["mmf"]["short_otm"] == 0.05
    assert config["fee_rate"] == 0.0005


def test_a_client_without_the_v2_method_raises():
    class V1Client:
        def fetch_markets(self):
            return {"results": []}

    with pytest.raises(AttributeError, match="fetch_markets_v2"):
        fetch_margin_config(V1Client(), "BTC")


def test_a_failed_markets_fetch_is_logged_and_returns_the_empty_config():
    class FailingClient(_Client):
        def fetch_markets_v2(self):
            raise ConnectionError("down")

    logged = []
    config = fetch_margin_config(FailingClient(), "BTC", log=logged.append)

    assert config == {"mode": "XM", "perp_params": {}, "option_params": {}, "pm_config": None}
    assert logged == ["  Markets fetch failed: down"]
