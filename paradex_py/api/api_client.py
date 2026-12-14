import base64
import json
import logging
import re
import time
from collections.abc import Callable
from decimal import Decimal, InvalidOperation, localcontext
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import quote

import httpx

from paradex_py.account.account import ParadexAccount
from paradex_py.api.block_trades_api import BlockTradesMixin
from paradex_py.api.http_client import HttpClient, HttpMethod
from paradex_py.api.models import (
    AccountMmpConfigs,
    AccountMmpConfigsSchema,
    AccountMmpReset,
    AccountMmpResetSchema,
    AccountSummary,
    AccountSummarySchema,
    AuthSchema,
    MmpConfig,
    MmpConfigSchema,
    SystemConfig,
    SystemConfigSchema,
)
from paradex_py.api.protocols import AuthProvider, RetryStrategy, Signer
from paradex_py.common.order import Order, builder_address
from paradex_py.constants import (
    MMP_LIMIT_MIN_INCREMENT,
    MMP_MAX_FROZEN_TIME_MS,
    MMP_MAX_INTERVAL_MS,
    MMP_MIN_FROZEN_TIME_MS,
    MMP_MIN_INTERVAL_MS,
)
from paradex_py.environment import Environment
from paradex_py.utils import raise_value_error

if TYPE_CHECKING:
    from paradex_py.account.evm_account import EvmAccount

_REFRESH_BUFFER_SECONDS = 30  # refresh 30s before JWT expiry to avoid race conditions
_OPAQUE_TOKEN_LIFETIME_SECONDS = 4 * 60  # assumed lifetime for tokens without an exp claim


def _jwt_exp(token: str) -> float | None:
    """Decode JWT payload and return the ``exp`` claim, or ``None`` if unavailable."""
    try:
        payload_b64 = token.split(".")[1]
        payload_b64 += "=" * (4 - len(payload_b64) % 4)
        payload = json.loads(base64.urlsafe_b64decode(payload_b64))
    except Exception:
        return None
    else:
        exp = payload.get("exp")
        return float(exp) if exp is not None else None


def _mmp_limit(value: Decimal | str | int | None) -> str | None:
    """Render an MMP limit as a plain decimal string, or None if it is not a number.

    ``None`` and ``""`` are "0", the disabled limit the server reads an empty
    one as. Exponent notation is rejected by the server, so ``1E+3`` is sent as
    ``1000``. Infinity and NaN are numbers Decimal accepts but the server does
    not, and they would pass the increment check, so they are not rendered.
    """
    if value is None or value == "":
        return "0"
    try:
        limit = Decimal(str(value))
    except InvalidOperation:
        return None
    if not limit.is_finite():
        return None
    return f"{limit:f}"


def _mmp_base_asset(base_asset: str) -> str:
    """Quote a base asset for the MMP config path, rejecting what cannot be one.

    `account/mmp/{base_asset}` sits next to the static `account/mmp/reset`, so a
    base asset of "reset" would post a config to the reset route and clear every
    freeze the account has. Quoting stops a slash reaching a different route.
    """
    if not base_asset or base_asset == "reset":
        raise_value_error(f"ParadexApiClient: invalid base_asset {base_asset!r}")
    return quote(base_asset, safe="")


def _off_increment(limit: str) -> bool:
    """Whether a limit is finer than the smallest increment the server accepts.

    The modulo runs in a wider context because the default 28 digits raise
    InvalidOperation on an absurd value, and such a value is the server's to
    reject as too large rather than this check's to misreport.
    """
    try:
        with localcontext() as ctx:
            ctx.prec = 60
            return Decimal(limit) % MMP_LIMIT_MIN_INCREMENT != 0
    except InvalidOperation:
        return False


class ParadexApiClient(BlockTradesMixin, HttpClient):
    """Class to interact with Paradex REST API.
        Initialized along with `Paradex` class.

    After any REST call, rate limit info from the last response is available as
    :attr:`last_rate_limit` (limit, remaining, reset, window from x-ratelimit-*
    headers). Use it to back off before hitting 429 or to wait after one.

    Args:
        env (Environment): Environment
        logger (logging.Logger, optional): Logger. Defaults to None.
        http_client (HttpClient, optional): Custom HTTP client for injection. Defaults to None.
        api_base_url (str, optional): Custom base URL override. Defaults to None.
        auto_auth (bool, optional): Whether to automatically handle onboarding/auth. Defaults to True.
        auth_provider (AuthProvider, optional): Custom authentication provider. Defaults to None.
        signer (Signer, optional): Custom order signer for submit/modify/batch operations. Defaults to None.
        on_token_expired (Callable[[], str | None], optional): Called when a manually-injected token
            (set via ``set_token()``) expires. Expiry is detected from the JWT ``exp`` claim when
            present; falls back to a 4-minute window for opaque tokens. Should return a fresh token
            string, or None if unavailable. Only meaningful when ``auto_auth=False``. Defaults to None.
        auth_params (dict, optional): Extra query parameters sent with every ``/auth`` request
            (initial and refresh). For example, ``{"token_usage": "interactive"}`` to obtain a
            0-fee JWT token. Defaults to None.

    Examples:
        >>> from paradex_py import Paradex
        >>> from paradex_py.environment import Environment
        >>> paradex = Paradex(env=Environment.TESTNET)
    """

    classname: str = "ParadexApiClient"

    def __init__(
        self,
        env: Environment,
        logger: logging.Logger | None = None,
        http_client: HttpClient | None = None,
        api_base_url: str | None = None,
        auto_auth: bool = True,
        auth_provider: AuthProvider | None = None,
        signer: Signer | None = None,
        retry_strategy: RetryStrategy | None = None,
        on_token_expired: Callable[[], str | None] | None = None,
        auth_params: dict | None = None,
    ):
        self.env = env
        self.logger = logger or logging.getLogger(__name__)

        # Initialize parent with optional HTTP client injection
        if http_client is not None:
            # Extract the underlying httpx.Client if it's wrapped in HttpClient
            if hasattr(http_client, "client"):
                # http_client is another HttpClient instance, extract the underlying client
                underlying_client = http_client.client
            else:
                # http_client is already an httpx.Client, cast to ensure type safety
                underlying_client = cast(httpx.Client, http_client)
            super().__init__(http_client=underlying_client, retry_strategy=retry_strategy)
        else:
            super().__init__(retry_strategy=retry_strategy)

        # Use custom base URL if provided, otherwise use default
        if api_base_url is not None:
            self.api_url = api_base_url
            self._v2_api_url = api_base_url.replace("/v1", "/v2")
        else:
            self.api_url = f"https://api.{self.env}.paradex.trade/v1"
            self._v2_api_url = f"https://api.{self.env}.paradex.trade/v2"

        # Auth configuration
        self.auto_auth = auto_auth
        self.auth_provider = auth_provider
        self.auth_params = auth_params
        self._manual_token: str | None = None
        self._token_exp: float | None = None
        self.on_token_expired: Callable[[], str | None] | None = on_token_expired
        self.account: ParadexAccount | None = None
        self._evm_account: EvmAccount | None = None
        self.auth_timestamp = 0

        # Signing configuration
        self.signer = signer

        # EVM account flag (set by init_account_evm)
        self._is_evm_account = False

    def init_account(self, account: ParadexAccount):
        self.account = account
        if not self.auto_auth:
            return
        is_onboarded = getattr(account, "is_onboarded", None)
        if is_onboarded is True:
            # Server precheck confirmed account is onboarded — skip POST /onboarding.
            self.auth(params=self.auth_params)
        elif is_onboarded is False:
            # Server precheck confirmed account is NOT onboarded — POST first, then auth.
            self.onboarding()
            self.auth(params=self.auth_params)
        else:
            # No precheck ran (local-derivation path) — fall back to the retry-on-error dance.
            try:
                self.auth(params=self.auth_params)
            except ValueError as e:
                if "NOT_ONBOARDED" in str(e):
                    self.onboarding()
                    self.auth(params=self.auth_params)
                else:
                    raise

    def fetch_onboarding(self, params: dict | None = None) -> dict:
        """Check whether an account has been onboarded.

        Public endpoint — no authentication required.

        Args:
            params: Query parameters. One of the following forms:

                Starknet account (``account_signer_type="starknet"``)::

                    {"account_signer_type": "starknet", "public_key": "0x<l2_pubkey>"}

                EVM account (``account_signer_type="eip191"``)::

                    {"account_signer_type": "eip191", "eth_address": "0x<evm_address>"}

                Note: ``public_key`` is ignored by the server for EIP-191 accounts.

                EIP-191 accounts additionally accept ``vault_operator_index`` (int) to
                resolve the address and existence of the N-th EVM vault operator
                sub-account of that eth key's main account (0-based; requires the
                server's EVM vault operators feature flag)::

                    {"account_signer_type": "eip191", "eth_address": "0x<evm_address>",
                     "vault_operator_index": 0}

        Returns:
            dict with ``address``, ``exists`` (bool), ``account_signer_type``, and
            ``derivation_info``.
        """
        return self.get(api_url=self.api_url, path="onboarding", params=params)

    def fetch_evm_subaccounts(self, eth_address: str) -> dict:
        """List the sub-accounts of the EVM-owned (EIP-191) main account of a wallet.

        .. warning::
            Experimental: this SDK API may still change.

        ``GET /v2/onboarding/subaccounts``. Public endpoint, no authentication required, so a client
        can list these sub-accounts in a session grant before it holds a JWT. Sub-accounts the owner
        archived are left out, and a wallet with no Paradex account has none.

        Args:
            eth_address: The owner wallet's Ethereum address.

        Returns:
            dict with ``results``: a list of ``{"address", "index"}``, lowest index first.
        """
        return self.get(api_url=self._v2_api_url, path="onboarding/subaccounts", params={"eth_address": eth_address})

    def create_evm_subaccount(self) -> dict:
        """Create the next sub-account of the logged-in EVM-owned (EIP-191) main account.

        .. warning::
            Experimental: this SDK API may still change. Paradex enables EVM sub-accounts per
            account; until it does, the server answers 403 ``REQUEST_NOT_ALLOWED``.

        ``POST /v2/account/subaccounts``. Needs the owner's own login (``ParadexEvm``'s SIWE JWT); a
        session or subkey JWT is refused. The server picks the index and derives the address. A
        session that should trade the new sub-account needs a new grant listing it.

        Returns:
            dict with the new sub-account's ``address`` and ``index``.
        """
        self._validate_auth()
        return self.post(api_url=self._v2_api_url, path="account/subaccounts")

    def fetch_builder_approvals(self, include_inactive: bool = False) -> dict:
        """List the builders the logged-in account has approved (Builder Codes).

        .. warning::
            Experimental: this SDK API may still change.

        ``GET /v2/builders/approvals``. Needs the account owner's main-key login; a session or subkey
        JWT is refused, and so is an account Paradex has not enabled sessions for (403). Live approvals
        are listed newest first.

        Args:
            include_inactive: Also list revoked and expired approvals, for the approval history.

        Returns:
            dict with ``results``: a list of approvals, each with ``builder`` (``account``, ``name``),
            ``status`` (``active``, ``revoked`` or ``expired``), ``max_fee_rate``, and ``expires_at``,
            ``approved_at`` and ``revoked_at`` in milliseconds (``revoked_at`` is 0 while not revoked).
        """
        self._validate_auth()
        params = {"include_inactive": "true"} if include_inactive else None
        return self.get(api_url=self._v2_api_url, path="builders/approvals", params=params)

    def revoke_builder_approval(self, builder_account: str) -> None:
        """Revoke the logged-in account's approval of a builder (Builder Codes).

        .. warning::
            Experimental: this SDK API may still change.

        ``DELETE /v2/builders/approvals/{builder_account}``. Needs the account owner's main-key login.
        New orders naming the builder are refused at once, on the account and its sub-accounts, and
        the resting orders naming it on them are cancelled. The server answers 404 when the account has no live approval of the builder.

        Args:
            builder_account: The builder's account address.
        """
        self._validate_auth()
        self.delete(
            api_url=self._v2_api_url, path=f"builders/approvals/{builder_address(builder_account, 'builder_account')}"
        )

    def fetch_builder_stats(self, builder_account: str) -> dict:
        """Fetch a builder's Builder Codes stats. Public endpoint.

        .. warning::
            Experimental: this SDK API may still change.

        ``GET /v1/builders/{builder_account}/stats``: one row per window (``24h``, ``7d``, ``30d``,
        ``all``). ``fees_paid`` is what traders paid the builder in USDC, before any protocol share. A
        window with no paid fill, or with too few paying users, is zeros, and stats lag the fills they
        count. The server answers 404 for a builder it has no stats for (none recorded yet), and
        while it has no stats to serve at all.

        Args:
            builder_account: The builder's account address.

        Returns:
            dict with ``results``: rows with ``builder`` (``account``, ``name``), ``window``,
            ``fees_paid``, ``volume``, ``users``, ``fills`` and ``as_of`` (milliseconds).
        """
        return self._get(path=f"builders/{builder_address(builder_account, 'builder_account')}/stats")

    def fetch_builder_leaderboard(self, window: str | None = None) -> dict:
        """Fetch builders ranked by the builder fees traders paid them. Public endpoint.

        .. warning::
            Experimental: this SDK API may still change.

        ``GET /v1/builders/leaderboard``, ranked by ``fees_paid`` and then by volume. The server
        answers 404 while it has no stats to serve.

        Args:
            window: ``24h``, ``7d``, ``30d`` or ``all``; the server's default is ``7d``, and it answers
                400 for any other value.

        Returns:
            dict with ``results``: rows as :meth:`fetch_builder_stats` returns them, each with a
            ``rank`` (1 for the builder paid the most).
        """
        return self._get(path="builders/leaderboard", params={"window": window} if window else None)

    def onboarding(self):
        if self.account is None:
            raise ValueError("Account not initialized")
        headers = self.account.onboarding_headers()
        payload = {"public_key": hex(self.account.l2_public_key)}
        self.post(api_url=self.api_url, path="onboarding", headers=headers, payload=payload)
        # The account exists now, so calling onboarding again sends no parent link proof.
        self.account.is_onboarded = True

    def auth(self, params: dict | None = None):
        if self.account is None:
            raise ValueError("Account not initialized")
        headers = self.account.auth_headers()
        res = self.post(
            api_url=self.api_url, path=f"auth/{hex(self.account.l2_public_key)}", headers=headers, params=params
        )
        data = AuthSchema().load(res, unknown="exclude")
        self.auth_timestamp = int(time.time())
        self._token_exp = _jwt_exp(data.jwt_token)
        self.account.set_jwt_token(data.jwt_token)
        self.client.headers.update({"Authorization": f"Bearer {data.jwt_token}"})

    def init_account_evm(self, account: "EvmAccount"):
        """Initialize an EVM account and run the v2 onboarding/auth flow."""
        self._evm_account = account
        self._is_evm_account = True
        if not self.auto_auth:
            return
        is_onboarded = getattr(account, "is_onboarded", None)
        if is_onboarded is True:
            self.auth_evm(params=self.auth_params)
        elif is_onboarded is False:
            self.onboarding_evm()
            self.auth_evm(params=self.auth_params)
        else:
            try:
                self.auth_evm(params=self.auth_params)
            except ValueError as e:
                if "NOT_ONBOARDED" in str(e):
                    self.onboarding_evm()
                    self.auth_evm(params=self.auth_params)
                else:
                    raise

    def onboarding_evm(self):
        """Onboard an EVM account via POST /v2/onboarding (SIWE)."""
        if self._evm_account is None:
            raise ValueError("EVM account not initialized")
        headers = self._evm_account.onboarding_headers()
        payload = {"public_key": self._evm_account.evm_public_key_uncompressed}
        self.post(api_url=self._v2_api_url, path="onboarding", headers=headers, payload=payload)

    def auth_evm(self, params: dict | None = None):
        """Obtain a JWT for an EVM account via POST /v2/auth (SIWE)."""
        if self._evm_account is None:
            raise ValueError("EVM account not initialized")
        headers = self._evm_account.auth_headers()
        res = self.post(api_url=self._v2_api_url, path="auth", headers=headers, params=params)
        data = AuthSchema().load(res, unknown="exclude")
        self.auth_timestamp = int(time.time())
        self._token_exp = _jwt_exp(data.jwt_token)
        self._evm_account.set_jwt_token(data.jwt_token)
        self.client.headers.update({"Authorization": f"Bearer {data.jwt_token}"})

    def set_token(self, jwt: str) -> None:
        """Inject a JWT token directly, bypassing the standard onboarding/auth flow.

        Used by ``ParadexApiKey`` to supply a pre-generated token, and also useful
        for testing/simulation scenarios.

        Args:
            jwt: JWT token string
        """
        self._manual_token = jwt
        self.auth_timestamp = int(time.time())
        self._token_exp = _jwt_exp(jwt)
        self.client.headers.update({"Authorization": f"Bearer {jwt}"})
        if self.account:
            self.account.set_jwt_token(jwt)

    def _is_token_expired(self) -> bool:
        """Return True if the current token should be refreshed."""
        exp = self._token_exp
        if exp is not None:
            return time.time() > exp - _REFRESH_BUFFER_SECONDS
        # assumed lifetime for opaque (non-JWT) tokens that have no exp claim
        return time.time() - self.auth_timestamp > _OPAQUE_TOKEN_LIFETIME_SECONDS

    def _refresh_manual_token(self) -> None:
        """Refresh a manually-injected token via the on_token_expired callback if expired."""
        if self.on_token_expired and self._is_token_expired():
            new_token = self.on_token_expired()
            if new_token:
                self.set_token(new_token)
            else:
                self.logger.warning(f"{self.classname}: on_token_expired callback returned None; reusing expired token")

    def _apply_provider_token(self, token: str) -> None:
        """Apply a token obtained from the auth provider to the HTTP client and account."""
        self.client.headers.update({"Authorization": f"Bearer {token}"})
        if self.account:
            self.account.set_jwt_token(token)

    def _validate_auth(self):
        # Precedence: manual token > auth_provider > account-based auth.
        # If both _manual_token and auth_provider are set, auth_provider is bypassed with a warning.
        # For manually-injected tokens (auto_auth disabled): check expiry and refresh via callback
        if not self.auto_auth and self._manual_token:
            if self.auth_provider:
                self.logger.warning(
                    f"{self.classname}: both _manual_token and auth_provider are set; auth_provider is ignored"
                )
            self._refresh_manual_token()
            return

        # Use custom auth provider if available
        if self.auth_provider:
            token = self.auth_provider.refresh_if_needed()
            if token:
                self._apply_provider_token(token)
                return

        # Fall back to standard account-based auth
        if self.account is None and self._evm_account is None:
            if not self.auto_auth:
                return  # Skip auth if disabled and no account
            raise_value_error(f"{self.classname}: Account not found")

        # Refresh JWT if expired
        if self._is_token_expired():
            if self.auto_auth:
                if self._is_evm_account:
                    self.auth_evm(params=self.auth_params)
                else:
                    self.auth(params=self.auth_params)
            else:
                self.logger.warning(f"{self.classname}: JWT expired but auto_auth disabled")

    def _signature_headers(self) -> dict[str, Any]:
        """Take the account's headers for its last signature, as keyword arguments for the request.

        Callers take them before the request runs, so an auth refresh inside it signs with nothing pending.
        """
        headers = self.account.take_request_headers() if self.account is not None else {}
        return {"headers": headers} if headers else {}

    def _get(self, path: str, params: dict | None = None) -> dict:
        return self.get(api_url=self.api_url, path=path, params=params)

    def _get_authorized(self, path: str, params: dict | None = None) -> dict:
        self._validate_auth()
        return self._get(path=path, params=params)

    def _post_authorized(
        self,
        path: str,
        payload: dict[str, Any] | list[dict[str, Any]] | None = None,
        params: dict | None = None,
        headers: dict | None = None,
    ) -> dict:
        self._validate_auth()
        return self.post(api_url=self.api_url, path=path, payload=payload, params=params, headers=headers)

    def _put_authorized(
        self,
        path: str,
        payload: dict[str, Any] | list[dict[str, Any]] | None = None,
        params: dict | None = None,
        headers: dict | None = None,
    ) -> dict:
        self._validate_auth()
        return self.put(api_url=self.api_url, path=path, payload=payload, params=params, headers=headers)

    def _delete_authorized(self, path: str, params: dict | None = None, payload: dict | None = None) -> dict:
        self._validate_auth()
        return self.delete(api_url=self.api_url, path=path, params=params, payload=payload)

    # PRIVATE GET METHODS
    def fetch_orders(self, params: dict | None = None) -> dict:
        """Fetch open orders for the account.
            Private endpoint requires authorization.

        Args:
            params:
                `market`: Market for the order\n

        Returns:
            results (list): Orders list
        """
        return self._get_authorized(path="orders", params=params)

    def fetch_orders_history(self, params: dict | None = None) -> dict:
        """Fetch history of orders for the account.
            Private endpoint requires authorization.

        Args:
            params:
                `client_id`: Unique ID of client generating the order\n
                `cursor`: Returns the `next` paginated page\n
                `end_at`: End Time (unix time millisecond)\n
                `market`: Market for the order\n
                `page_size`: Limit the number of responses in the page\n
                `side`: Order side\n
                `start_at`: Start Time (unix time millisecond)\n
                `status`: Order status\n
                `type`: Order type\n

        Returns:
            next (str): The pointer to fetch next set of records (null if there are no records left)
            prev (str): The pointer to fetch previous set of records (null if there are no records left)
            results (list): List of Orders
        """
        return self._get_authorized(path="orders-history", params=params)

    def fetch_order(self, order_id: str) -> dict:
        """Fetch a state of specific order sent from this account.
            Private endpoint requires authorization.

        Args:
            order_id: order's id as assigned by Paradex.
        """
        return self._get_authorized(path=f"orders/{order_id}")

    def fetch_order_by_client_id(self, client_id: str) -> dict:
        """Fetch a state of specific order sent from this account.
            Private endpoint requires authorization.

        Args:
            client_id: order's client_id as assigned by a trader.
        """
        return self._get_authorized(path=f"orders/by_client_id/{client_id}")

    def fetch_fills(self, params: dict | None = None) -> dict:
        """Fetch history of fills for this account.
            Private endpoint requires authorization.

        Args:
            params:
                `cursor`: Returns the `next` paginated page\n
                `end_at`: End Time (unix time millisecond)\n
                `market`: Market for the fills\n
                `page_size`: Limit the number of responses in the page\n
                `start_at`: Start Time (unix time millisecond)\n

        Returns:
            next (str): The pointer to fetch next set of records (null if there are no records left)
            prev (str): The pointer to fetch previous set of records (null if there are no records left)
            results (list): List of Fills
        """
        return self._get_authorized(path="fills", params=params)

    def fetch_tradebusts(self, params: dict | None = None) -> dict:
        """Fetch history of tradebusts for this account.

        Args:
            params:
                `cursor`: Returns the `next` paginated page\n
                `end_at`: End Time (unix time millisecond)\n
                `page_size`: Limit the number of responses in the page\n
                `start_at`: Start Time (unix time millisecond)\n

        Returns:
            next (str): The pointer to fetch next set of records (null if there are no records left)
            prev (str): The pointer to fetch previous set of records (null if there are no records left)
            results (list): List of Tradebusts
        """
        return self._get_authorized(path="tradebusts", params=params)

    def fetch_funding_payments(self, params: dict | None = None) -> dict:
        """Fetch history of funding payments for this account.
            Private endpoint requires authorization.

        Args:
            params:
                `cursor`: Returns the `next` paginated page\n
                `end_at`: End Time (unix time millisecond)\n
                `market`: Market for which funding payments are queried\n
                `page_size`: Limit the number of responses in the page\n
                `start_at`: Start Time (unix time millisecond)\n

        Returns:
            next (str): The pointer to fetch next set of records (null if there are no records left)
            prev (str): The pointer to fetch previous set of records (null if there are no records left)
            results (list): List of Funding Payments
        """
        return self._get_authorized(path="funding/payments", params=params)

    def fetch_funding_data(self, params: dict | None = None) -> dict:
        """List historical funding data by market

        Args:
            params:
                `cursor`: Returns the `next` paginated page\n
                `end_at`: End Time (unix time millisecond)\n
                `market`: Market for which funding payments are queried\n
                `page_size`: Limit the number of responses in the page\n
                `start_at`: Start Time (unix time millisecond)\n

        Returns:
            next (str): The pointer to fetch next set of records (null if there are no records left)
            prev (str): The pointer to fetch previous set of records (null if there are no records left)
            results (list): List of Funding Payments
        """
        return self._get(path="funding/data", params=params)

    def fetch_transactions(self, params: dict | None = None) -> dict:
        """Fetch history of transactions initiated by this account.
            Private endpoint requires authorization.

        Args:
            params:
                `cursor`: Returns the `next` paginated page\n
                `end_at`: End Time (unix time millisecond)\n
                `page_size`: Limit the number of responses in the page\n
                `start_at`: Start Time (unix time millisecond)\n

        Returns:
            next (str): The pointer to fetch next set of records (null if there are no records left)
            prev (str): The pointer to fetch previous set of records (null if there are no records left)
            results (list): List of Transactions
        """
        return self._get_authorized(path="transactions", params=params)

    def fetch_transfers(self, params: dict | None = None) -> dict:
        """Fetch history of transfers initiated by this account.
            Private endpoint requires authorization.

        Args:
            params:
                `cursor`: Returns the `next` paginated page\n
                `end_at`: End Time (unix time millisecond)\n
                `page_size`: Limit the number of responses in the page\n
                `start_at`: Start Time (unix time millisecond)\n
                `status`: none\n

        Returns:
            next (str): The pointer to fetch next set of records (null if there are no records left)
            prev (str): The pointer to fetch previous set of records (null if there are no records left)
            results (list): List of Transfers
        """
        return self._get_authorized(path="transfers", params=params)

    def fetch_account_summary(self) -> AccountSummary:
        """Fetch current summary for this account.
        Private endpoint requires authorization.
        """
        res = self._get_authorized(path="account")
        return AccountSummarySchema().load(res, unknown="exclude")

    def fetch_account_profile(self) -> dict:
        """Fetch profile for this account.
        Private endpoint requires authorization.
        """
        return self._get_authorized(path="account/profile")

    def fetch_balances(self) -> dict:
        """Fetch all coin balances for this account.
            Private endpoint requires authorization.

        Returns:
            results (list): List of Balances
        """
        return self._get_authorized(path="balance")

    def fetch_positions(self) -> dict:
        """Fetch all derivatives positions for this account.
            Private endpoint requires authorization.

        Returns:
            next (str): The pointer to fetch next set of records (null if there are no records left)
            prev (str): The pointer to fetch previous set of records (null if there are no records left)
            results (list): List of Positions
        """
        return self._get_authorized(path="positions")

    def fetch_points_data(self, market: str, program: str) -> dict:
        """Fetch points program data for specific market.
            Private endpoint requires authorization.

        Args:
            market: Market Name
            program: Program Name - example: Maker, Fee

        Returns:
            results (list): List of points data
        """
        return self._get_authorized(path=f"points_data/{market}/{program}")

    def fetch_liquidations(self, params: dict | None = None) -> dict:
        """Fetch history of liquidations for this account.
            Private endpoint requires authorization.

        Args:
            params:
                `start` (int): start time in milliseconds since epoch.
                `end` (int): end time in milliseconds since epoch.

        Returns:
            results (list): List of Liquidations
        """
        return self._get_authorized(path="liquidations", params=params)

    def fetch_trades(self, params: dict) -> dict:
        """Fetch Paradex exchange trades for specific market.

        Args:
            params:
                `market`: Market Name\n

        Returns:
            next (str): The pointer to fetch next set of records (null if there are no records left)
            prev (str): The pointer to fetch previous set of records (null if there are no records left)
            results (list): List of Trades
        """
        if "market" not in params:
            raise_value_error(f"{self.classname}: Market is required to fetch trades")
        return self._get(path="trades", params=params)

    def fetch_subaccounts(self) -> dict:
        """Fetch list of sub-accounts for this account.
        Private endpoint requires authorization.
        """
        return self._get_authorized(path="account/subaccounts")

    def fetch_account_info(self) -> dict:
        """Fetch profile for this account.
        Private endpoint requires authorization.
        """
        return self._get_authorized(path="account/info")

    # MARKET MAKER PROTECTION

    def fetch_mmp_configs(self, params: dict | None = None) -> AccountMmpConfigs:
        """Fetch Market Maker Protection configs for this account, one per base asset.
        Private endpoint requires authorization.

        Available whether or not MMP is enabled for the account: when
        `enabled` is False the configs listed are still enforced, and can only
        be removed.

        Args:
            params:
                `base_asset`: Only return the config for this base asset\n

        Returns:
            AccountMmpConfigs with `account`, `enabled` and `results`
        """
        res = self._get_authorized(path="account/mmp", params=params)
        return AccountMmpConfigsSchema().load(res, unknown="exclude")

    def set_mmp_config(
        self,
        base_asset: str,
        interval_ms: int,
        frozen_time_ms: int,
        size_limit: Decimal | str | int | None = None,
        delta_limit: Decimal | str | int | None = None,
        vega_limit: Decimal | str | int | None = None,
        protect_block_trades: bool | None = None,
    ) -> MmpConfig:
        """Replace the Market Maker Protection config for a base asset.
            Private endpoint requires authorization.

        This is a full replacement, not a patch: an omitted limit is sent as 0,
        which disables that check. At least one limit must be greater than 0.
        The base asset must have dated option or perpetual markets, and MMP must
        be enabled for the account (otherwise the server answers 403
        `MMP_NOT_ENABLED`). Use `delete_mmp_config` to turn MMP off for a base
        asset; there is no interval that removes a config.

        Args:
            base_asset: Base asset the config applies to, e.g. "BTC". It covers
                every dated option and the perpetual on that asset.
            interval_ms: Sliding window length in milliseconds, between
                `MMP_MIN_INTERVAL_MS` and `MMP_MAX_INTERVAL_MS`.
            frozen_time_ms: How long a trip freezes MMP orders, in milliseconds,
                between `MMP_MIN_FROZEN_TIME_MS` and `MMP_MAX_FROZEN_TIME_MS`.
                0 does not mean "no freeze": it freezes until `reset_mmp` is
                called.
            size_limit: Trips when the sum of fill sizes in the window exceeds
                it, in base asset units. 0 disables it.
            delta_limit: Trips when the absolute net delta of fills in the window
                exceeds it, in base asset units. 0 disables it.
            vega_limit: Trips when the absolute net vega of fills in the window
                exceeds it, in USD. 0 disables it. It counts dated option fills
                only, so it cannot be the only limit on a base asset with no
                dated option markets.
            protect_block_trades: Opt this base asset's block trade legs, RFQ
                executions included, into MMP -- only the legs where the account
                is the maker. Unlike the limits, this is not replaced when
                omitted: leaving it None keeps whatever is stored, and only
                sending False turns protection off. The flag is stamped when a
                block trade is created, so turning it off applies to blocks
                created afterwards.

        Every limit must be a multiple of `MMP_LIMIT_MIN_INCREMENT` (0.0001).

        Returns:
            MmpConfig as stored
        """
        if not MMP_MIN_INTERVAL_MS <= interval_ms <= MMP_MAX_INTERVAL_MS:
            raise_value_error(
                f"{self.classname}: interval_ms must be between {MMP_MIN_INTERVAL_MS} and {MMP_MAX_INTERVAL_MS}"
            )
        if not MMP_MIN_FROZEN_TIME_MS <= frozen_time_ms <= MMP_MAX_FROZEN_TIME_MS:
            raise_value_error(
                f"{self.classname}: frozen_time_ms must be between"
                f" {MMP_MIN_FROZEN_TIME_MS} and {MMP_MAX_FROZEN_TIME_MS}"
            )
        limits = {}
        for name, value in (
            ("size_limit", size_limit),
            ("delta_limit", delta_limit),
            ("vega_limit", vega_limit),
        ):
            rendered = _mmp_limit(value)
            if rendered is None:
                raise_value_error(f"{self.classname}: {name} must be a decimal number")
            limits[name] = rendered
        for name, limit in limits.items():
            if Decimal(limit) < 0:
                raise_value_error(f"{self.classname}: {name} must not be negative")
            if _off_increment(limit):
                raise_value_error(f"{self.classname}: {name} must be a multiple of {MMP_LIMIT_MIN_INCREMENT}")
        if all(Decimal(limit) == 0 for limit in limits.values()):
            raise_value_error(
                f"{self.classname}: at least one of size_limit, delta_limit and vega_limit must be greater than 0"
            )

        payload: dict[str, Any] = {"interval_ms": interval_ms, "frozen_time_ms": frozen_time_ms, **limits}
        if protect_block_trades is not None:
            payload["protect_block_trades"] = protect_block_trades
        res = self._post_authorized(path=f"account/mmp/{_mmp_base_asset(base_asset)}", payload=payload)
        return MmpConfigSchema().load(res, unknown="exclude")

    def delete_mmp_config(self, base_asset: str) -> None:
        """Remove the Market Maker Protection config for a base asset, turning MMP
            off for it. Succeeds when there is no config.
            Private endpoint requires authorization.

        Stays available when MMP is not enabled for the account, so a config that
        is still enforced can be removed.

        Args:
            base_asset: Base asset of the config to remove, e.g. "BTC".
        """
        self._delete_authorized(path=f"account/mmp/{_mmp_base_asset(base_asset)}")

    def reset_mmp(self, base_asset: str | None = None) -> AccountMmpReset:
        """Clear a Market Maker Protection freeze and its window.
            Private endpoint requires authorization.

        The only way to lift a freeze without deleting the config, and the only
        way out of one configured with `frozen_time_ms=0`.

        A reset within the first second of a freeze is refused with 400
        `MMP_MIN_FREEZE_NOT_ELAPSED`, so the cancel sweep can catch up. When no
        base asset is given, that refusal is partial: the server names the base
        assets it refused and those it reset anyway. A failure here therefore
        does not mean nothing was reset, and retrying the whole reset spends the
        per-account reset limit on base assets already cleared. Those lists are
        only readable as text today, in the raised `ValueError`, because every
        non-2xx raises `ValueError(str(ApiError))`; reading them as data waits
        on a typed API error.

        Args:
            base_asset: Base asset to reset, e.g. "BTC". Every base asset with
                MMP enabled when omitted. An empty string is rejected rather
                than treated as omitted, since resetting every base asset is
                rarely what an unset variable was meant to do.

        Returns:
            AccountMmpReset with `results`, one entry per base asset reset
        """
        if base_asset is not None and not base_asset:
            raise_value_error(f"{self.classname}: base_asset must not be empty; omit it to reset every base asset")
        payload = {"base_asset": base_asset} if base_asset else {}
        res = self._post_authorized(path="account/mmp/reset", payload=payload)
        return AccountMmpResetSchema().load(res, unknown="exclude")

    # SUBKEY MANAGEMENT

    def fetch_subkeys(self, params: dict | None = None) -> dict:
        """List all subkeys for this account.
        Private endpoint requires authorization.

        Args:
            params:
                `include_revoked`: Include revoked subkeys in results\n

        Returns:
            results (list): List of Subkeys
        """
        return self._get_authorized(path="account/keys/subkeys", params=params)

    def create_subkey(self, payload: dict) -> None:
        """Register a new subkey for this account.
        Private endpoint requires authorization.

        The server requires the main key's approval of the new subkey: ``siwe_message`` and
        ``evm_signature`` for an EIP-191 (EVM) account, which
        ``EvmAccount.subkey_registration_fields`` builds, or ``signature``,
        ``signature_timestamp`` and ``signature_expiry`` for a Starknet account.

        Args:
            payload: CreateSubkey fields — name, public_key, state ('active' or 'pending'),
                     encrypted_key and eph_public_key (required when state='pending'), and the
                     main key's approval above.

        Returns:
            None (the server responds with 201 and no body on success)
        """
        self._post_authorized(path="account/keys/subkeys", payload=payload)

    def activate_subkey(self, payload: dict) -> dict:
        """Activate a pending subkey via Starknet signature.
        Private endpoint requires authorization.

        The signature must be [r, s] over pedersen(timestamp, eph_public_key),
        produced by the main account's Starknet key.

        Args:
            payload: ActivateSubkey fields — account_id, public_key, timestamp, signature, name.

        Returns:
            ActivateSubkeyResponse dict (may include encrypted_key)
        """
        return self._post_authorized(path="account/keys/subkeys/activate", payload=payload)

    def fetch_subkey(self, public_key: str) -> dict:
        """Fetch a specific subkey by its public key.
        Private endpoint requires authorization.

        Args:
            public_key: Public key of the subkey to fetch.
        """
        return self._get_authorized(path=f"account/keys/subkeys/{public_key}")

    def update_subkey(self, public_key: str, payload: dict) -> dict:
        """Update a subkey (e.g. rename it).
        Private endpoint requires authorization.

        Args:
            public_key: Public key of the subkey to update.
            payload: UpdateSubkey fields — name.
        """
        return self._put_authorized(path=f"account/keys/subkeys/{public_key}", payload=payload)

    def revoke_subkey(self, public_key: str) -> None:
        """Revoke a subkey permanently.
        Private endpoint requires authorization.

        Args:
            public_key: Public key of the subkey to revoke.
        """
        self._delete_authorized(path=f"account/keys/subkeys/{public_key}")

    def update_subkey_allowed_cidrs(self, public_key: str, allowed_cidrs: list[str]) -> dict:
        """Replace the IP CIDR allowlist for a subkey.
        Private endpoint requires authorization.

        Only callable with the main account; subkeys cannot widen their own allowlist.
        Pass an empty list to clear the allowlist (unrestricted).

        Args:
            public_key: Public key of the subkey to update.
            allowed_cidrs: Full replacement list of CIDR strings (e.g. ["203.0.113.0/24", "198.51.100.42/32"]).

        Returns:
            Updated Subkey dict.
        """
        return self._put_authorized(
            path=f"account/keys/subkeys/{public_key}/allowed-cidrs",
            payload={"allowed_cidrs": allowed_cidrs},
        )

    # TOKEN MANAGEMENT

    def fetch_tokens(self, params: dict | None = None) -> dict:
        """List authentication tokens for this account.
        Private endpoint requires authorization.

        Args:
            params:
                `kind`: Filter by token kind ('jwt' or 'api_key')\n

        Returns:
            results (list): List of ApiToken entries
        """
        return self._get_authorized(path="account/tokens", params=params)

    def create_token(self, payload: dict) -> dict:
        """Create a new authentication token (JWT or API key).
        Private endpoint requires authorization.

        Args:
            payload: CreateToken fields — name, token_type, expiry_duration (seconds).

        Returns:
            ApiToken response dict
        """
        return self._post_authorized(path="account/tokens", payload=payload)

    def revoke_token(self, lookup_id: str) -> None:
        """Revoke an authentication token by its lookup ID.
        Private endpoint requires authorization.

        Args:
            lookup_id: Lookup ID of the token to revoke.
        """
        self._delete_authorized(path=f"account/tokens/{lookup_id}")

    def submit_order(self, order: Order, signer: Signer | None = None) -> dict:
        """Send order to Paradex.
            Private endpoint requires authorization.

        Args:
            order: Order containing all required fields.
            signer: Optional custom signer. Uses instance signer or account signer if None.
        """
        # Use provided signer, instance signer, or account signer
        if signer is not None:
            order_data = order.dump_to_dict()
            signed_data = signer.sign_order(order_data)
            order_payload = signed_data
        elif self.signer is not None:
            order_data = order.dump_to_dict()
            signed_data = self.signer.sign_order(order_data)
            order_payload = signed_data
        else:
            # Fall back to account signing
            if self.account is None:
                raise ValueError("Account not initialized and no signer provided")
            order.signature = self.account.sign_order(order)
            signature_headers = self._signature_headers()
            return self._post_authorized(path="orders", payload=order.dump_to_dict(), **signature_headers)

        return self._post_authorized(path="orders", payload=order_payload)

    def submit_orders_batch(self, orders: list[Order], signer: Signer | None = None) -> dict:
        """Send batch of orders to Paradex.
            Private endpoint requires authorization.

        Args:
            orders: List of orders containing all required fields.
            signer: Optional custom signer. Uses instance signer or account signer if None.

        Returns:
            orders (list): List of Orders
            errors (list): List of Errors
        """
        # Use provided signer, instance signer, or account signer
        if signer is not None:
            order_data_list = [order.dump_to_dict() for order in orders]
            order_payloads = signer.sign_batch(order_data_list)
        elif self.signer is not None:
            order_data_list = [order.dump_to_dict() for order in orders]
            order_payloads = self.signer.sign_batch(order_data_list)
        else:
            # Fall back to account signing
            if self.account is None:
                raise ValueError("Account not initialized and no signer provided")
            order_payloads = []
            for order in orders:
                order.signature = self.account.sign_order(order)
                order_payloads.append(order.dump_to_dict())
            signature_headers = self._signature_headers()
            return self._post_authorized(path="orders/batch", payload=order_payloads, **signature_headers)

        return self._post_authorized(path="orders/batch", payload=order_payloads)

    def modify_order(self, order_id: str, order: Order, signer: Signer | None = None) -> dict:
        """Modify an open order previously sent to Paradex from this account.
            Private endpoint requires authorization.

        Args:
            order_id: Order Id
            order: Order update
            signer: Optional custom signer. Uses instance signer or account signer if None.
        """
        # Use provided signer, instance signer, or account signer
        if signer is not None:
            order_data = order.dump_to_dict()
            signed_data = signer.sign_order(order_data)
            order_payload = signed_data
        elif self.signer is not None:
            order_data = order.dump_to_dict()
            signed_data = self.signer.sign_order(order_data)
            order_payload = signed_data
        else:
            # Fall back to account signing
            if self.account is None:
                raise ValueError("Account not initialized and no signer provided")
            order.signature = self.account.sign_order(order)
            signature_headers = self._signature_headers()
            return self._put_authorized(path=f"orders/{order_id}", payload=order.dump_to_dict(), **signature_headers)

        return self._put_authorized(path=f"orders/{order_id}", payload=order_payload)

    def cancel_order(self, order_id: str) -> None:
        """Cancel open order previously sent to Paradex from this account.
            Private endpoint requires authorization.

        Args:
            order_id: Order Id
        """
        self._delete_authorized(path=f"orders/{order_id}")

    def cancel_order_by_client_id(self, client_id: str) -> None:
        """Cancel open order previously sent to Paradex from this account.
            Private endpoint requires authorization.

        Args:
            client_id: Order id as assigned by a trader.
        """
        self._delete_authorized(path=f"orders/by_client_id/{client_id}")

    def cancel_all_orders(self, params: dict | None = None) -> None:
        """Cancel all open orders for specific market or for all markets.
            Private endpoint requires authorization.

        Args:
            params:
                `market`: Market Name\n
        """
        self._delete_authorized(path="orders", params=params)

    def cancel_orders_batch(
        self, order_ids: list[str] | None = None, client_order_ids: list[str] | None = None
    ) -> dict:
        """Cancel batch of orders by order IDs or client order IDs.
            Private endpoint requires authorization.

        Args:
            order_ids: List of order IDs assigned by Paradex
            client_order_ids: List of client-assigned order IDs

        Returns:
            results (list): List of cancellation results for each order
        """
        if not order_ids and not client_order_ids:
            raise_value_error(f"{self.classname}: Must provide either order_ids or client_order_ids")

        payload = {}
        if order_ids:
            payload["order_ids"] = order_ids
        if client_order_ids:
            payload["client_order_ids"] = client_order_ids

        return self._delete_authorized(path="orders/batch", payload=payload)

    # PUBLIC GET METHODS
    def fetch_system_config(self) -> SystemConfig:
        """Fetch Paradex system config.

        Examples:
            >>> paradex.api_client.fetch_system_config()
            >>> { ..., "paraclear_decimals": 8, ... }
        """

        res = self.request(
            url=f"{self.api_url}/system/config",
            http_method=HttpMethod.GET,
        )
        # Extract base URL from full URL if not provided in response
        if "starknet_fullnode_rpc_base_url" not in res and "starknet_fullnode_rpc_url" in res:
            base_url = re.sub(r"/rpc/v\d+[._]\d+.*$", "", res["starknet_fullnode_rpc_url"])
            res["starknet_fullnode_rpc_base_url"] = base_url
        config = SystemConfigSchema().load(res, unknown="exclude")
        self.logger.info(f"{self.classname}: SystemConfig:{config}")
        return config

    def fetch_system_state(self) -> dict:
        """Fetch Paradex system status.

        Examples:
            >>> paradex.api_client.fetch_system_state()
            >>> { "status": "ok" }
        """
        return self._get(path="system/state")

    def fetch_system_time(self) -> dict:
        """Fetch Paradex system time.

        Examples:
            >>> paradex.api_client.fetch_system_time()
            >>> { "server_time": "1710956478221" }

        Returns:
            server_time: Paradex Server time
        """
        return self._get(path="system/time")

    def fetch_portfolio_margin_config(self, params: dict | None = None) -> dict:
        """Fetch Portfolio Margin configuration (per underlying).

        The response is the input expected by
        :func:`paradex_py.margin.compute` when
        ``margin_methodology="portfolio_margin"`` — it contains the live
        scenario set, vol-shock parameters, and hedged/unhedged margin factors
        that the engine refuses to default locally.

        Examples:
            >>> paradex.api_client.fetch_portfolio_margin_config()
            >>> { "results": [{"base_asset": "BTC", "scenarios": [...], ...}] }

        Returns:
            results (list): One entry per underlying.
        """
        return self._get(path="system/portfolio-margin-config", params=params)

    def fetch_markets(self, params: dict | None = None) -> dict:
        """Fetch all markets information.

        :meth:`fetch_markets_v2` lists the same markets in a smaller response.

        Args:
            params:
                `market`: Market Name\n

        Returns:
            results (list): List of Markets
        """
        return self._get(path="markets", params=params)

    def fetch_markets_summary(self, params: dict | None = None) -> dict:
        """Fetch ticker information for specific market.

        For current summaries, :meth:`fetch_markets_summary_v2` sends the same figures in a smaller
        response.

        Args:
            params:
                `end`: End Time (unix time millisecond)\n
                `market`: Name of the market for which summary is requested (for all available markets use ALL)\n
                `start`: Start Time (unix time millisecond)\n

        Returns:
            results (list): List of Market Summaries
        """
        return self._get(path="markets/summary", params=params)

    def fetch_markets_v2(self, params: dict | None = None) -> dict:
        """Fetch markets information, the fields markets share sent once for them.

        ``GET /v2/markets``. Public endpoint. Each row holds a market's own fields (symbol, asset kind,
        currencies, option type, strike, expiry, open time, tags, trading mode). The fields the markets of
        an asset kind and base currency share are sent once for them, in ``configs``, and a row's
        ``overrides`` holds those where it differs from its config. Use
        :func:`paradex_py.api.markets_v2.expand_markets_v2` for one dict of fields per market, as
        :meth:`fetch_markets` returns them.

        Args:
            params:
                `asset_kind`: Comma-separated asset kinds to list, out of PERP, PERP_OPTION, OPTION, SPOT and FUTURE\n
                `base_asset`: Comma-separated base assets to list\n
                `symbol`: Comma-separated symbols to list, at most 100\n

        Returns:
            configs (list): The shared fields of each asset kind and base currency listed
            results (list): One row per market
        """
        return self._get_v2_markets(path="markets", params=params)

    def fetch_markets_summary_v2(self, params: dict | None = None) -> dict:
        """Fetch the current summaries of markets.

        ``GET /v2/markets/summary``. Public endpoint. For dated options, the figures every option of a
        base asset shares (``underlying_price``, ``future_funding_rate``, ``risk_free_rate``) are sent once
        for the base, in ``underlyings``, rather than on each row; dated option rows have no
        ``funding_rate``. No row has the deprecated top-level ``delta``: an option's delta is in its
        ``greeks``. Summary history (``start`` and ``end``) stays on :meth:`fetch_markets_summary`.

        Args:
            params:
                `symbol`: Comma-separated symbols to list, at most 100, the settlement currency included\n
                `asset_kind`: Comma-separated asset kinds to list, out of PERP, PERP_OPTION, OPTION, SPOT and FUTURE. Required without `symbol`\n
                `base_asset`: Comma-separated base assets to list, of every asset kind listed. Required with OPTION and without `symbol`\n

        Returns:
            underlyings (list): The shared figures of each base asset whose dated options are listed
            results (list): One summary per market
        """
        return self._get_v2_markets(path="markets/summary", params=params)

    def fetch_markets_summary_underlyings(self, params: dict | None = None) -> dict:
        """Fetch the figures every dated option of a base asset shares, once per base.

        ``GET /v2/markets/summary/underlyings``. Public endpoint. These are the ``underlyings`` of
        :meth:`fetch_markets_summary_v2`, without the option rows.

        Args:
            params:
                `base_asset`: Comma-separated base assets to list\n

        Returns:
            results (list): One entry per base asset, with ``underlying_price``, ``future_funding_rate``,
            ``risk_free_rate``, the 24 hour volume of its dated calls and puts, and their open interest
        """
        return self._get_v2_markets(path="markets/summary/underlyings", params=params)

    def _get_v2_markets(self, path: str, params: dict | None) -> dict:
        # The /v2/markets endpoints answer gzip-encoded only (406 GZIP_REQUIRED otherwise), so these
        # requests ask for gzip even on a client built with enable_compression=False.
        headers = httpx.Headers(self.client.headers)
        headers["Accept-Encoding"] = "gzip"
        return self.request(
            url=f"{self._v2_api_url}/{path}", http_method=HttpMethod.GET, params=params, headers=headers
        )

    def fetch_klines(
        self, symbol: str, resolution: str, start_at: int, end_at: int, price_kind: str | None = None
    ) -> dict:
        """Fetch OHLCV candlestick data for a symbol.

        Args:
            symbol: Symbol of the market pair
            resolution: Resolution in minutes: 1, 3, 5, 15, 30, 60
            start_at: Start time for klines in milliseconds
            end_at: End time for klines in milliseconds
            price_kind: Which price to use for the klines (optional)

        Returns:
            List of OHLCV candlestick data
        """
        params = {
            "symbol": symbol,
            "resolution": resolution,
            "start_at": start_at,
            "end_at": end_at,
        }
        if price_kind:
            params["price_kind"] = price_kind
        return self._get(path="markets/klines", params=params)

    def fetch_orderbook(self, market: str, params: dict | None = None) -> dict:
        """Fetch order-book for specific market.

        Args:
            market: Market Name
            params:
                `depth`: Depth
        """
        return self._get(path=f"orderbook/{market}", params=params)

    def fetch_bbo(self, market: str) -> dict:
        """Fetch best bid/offer for specific market.

        Args:
            market: Market Name
        """
        return self._get(path=f"bbo/{market}")

    def fetch_insurance_fund(self) -> dict:
        """Fetch insurance fund information"""
        return self._get(path="insurance")

    # ALGO ORDERS
    def submit_algo_order(
        self,
        order: Order,
        algo_type: str,
        duration_seconds: int,
        frequency: int | None = None,
        signer: Signer | None = None,
    ) -> dict:
        """Submit an algo order (e.g. TWAP) to Paradex.
            Private endpoint requires authorization.

        Args:
            order: Order with type=MARKET, price=0, containing market/side/size, and no builder.
            algo_type: Algo type (e.g. "TWAP").
            duration_seconds: Duration in seconds (30-86400, multiple of 30).
            frequency: Interval in seconds between child orders (default: 30).
            signer: Optional custom signer. Uses instance signer or account signer if None.

        Returns:
            Algo order response dict.
        """
        if order.builder:
            raise ValueError("algo orders take no builder: Builder Codes are for single orders")
        signature_headers: dict[str, Any] = {}
        # Sign the order
        if signer is not None:
            order_data = order.dump_to_dict()
            signed_data = signer.sign_order(order_data)
            signature = signed_data["signature"]
            signature_timestamp = signed_data["signature_timestamp"]
        elif self.signer is not None:
            order_data = order.dump_to_dict()
            signed_data = self.signer.sign_order(order_data)
            signature = signed_data["signature"]
            signature_timestamp = signed_data["signature_timestamp"]
        else:
            if self.account is None:
                raise ValueError("Account not initialized and no signer provided")
            order.signature = self.account.sign_order(order)
            signature_headers = self._signature_headers()
            signature = order.signature
            signature_timestamp = order.signature_timestamp

        payload: dict[str, Any] = {
            "market": order.market,
            "side": order.order_side.value,
            "type": order.order_type.value,
            "size": str(order.size),
            "algo_type": algo_type,
            "duration_seconds": duration_seconds,
            "signature": signature,
            "signature_timestamp": signature_timestamp,
        }
        if frequency is not None:
            payload["frequency"] = frequency
        if order.recv_window is not None:
            payload["recv_window"] = order.recv_window

        return self._post_authorized(path="algo/orders", payload=payload, **signature_headers)

    def fetch_algo_orders(self, params: dict | None = None) -> dict:
        """Fetch algo orders for the account.
            Private endpoint requires authorization.

        Args:
            params:
                `market`: Market name\n
                `status`: Algo order status\n

        Returns:
            results (list): List of algo orders
        """
        return self._get_authorized(path="algo/orders", params=params)

    def cancel_algo_order(self, algo_order_id: str) -> None:
        """Cancel an algo order.
            Private endpoint requires authorization.

        Args:
            algo_order_id: Algo order ID
        """
        self._delete_authorized(path=f"algo/orders/{algo_order_id}")
