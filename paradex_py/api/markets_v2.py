"""Read a ``GET /v2/markets`` body back into one dict of fields per market."""

from collections.abc import Mapping
from typing import Any


def expand_markets_v2(body: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Return each market of a ``GET /v2/markets`` body with all its fields, as ``/v1/markets`` lists them.

    A v2 row holds a market's own fields. The fields the markets of an asset kind and base currency
    share are sent once for them, in ``configs``, and a row's ``overrides`` holds those where the market
    differs from its config, ``None`` for a field the market leaves out. A market here is its config's
    fields, then its own, then its overrides, in the order of ``results``. A row whose config the body
    lacks keeps its own fields alone.

    Fields ``/v1/markets`` lists on every market are left out where they mean nothing:
    ``expiry_at`` on a market that does not expire (``/v1/markets`` sends 0), and the funding fields
    (``interest_rate``, ``clamp_rate``, ``funding_multiplier``, ``funding_period_hours``,
    ``max_funding_rate_change``) on markets other than perpetuals and perpetual options, which accrue
    no funding.

    Args:
        body: The response of :meth:`paradex_py.api.api_client.ParadexApiClient.fetch_markets_v2`.

    Returns:
        One dict per market, without ``overrides``.
    """
    configs = {(config.get("asset_kind"), config.get("base_currency")): config for config in body.get("configs") or []}
    markets = []
    for row in body.get("results") or []:
        market = dict(configs.get((row.get("asset_kind"), row.get("base_currency")), {}))
        market.update((name, value) for name, value in row.items() if name != "overrides")
        for name, value in (row.get("overrides") or {}).items():
            if value is None:
                market.pop(name, None)
            else:
                market[name] = value
        markets.append(market)
    return markets
