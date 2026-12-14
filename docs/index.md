---
hide:
  - navigation
---

# Paradex Python SDK

!!! warning
    **Experimental SDK, library API is subject to change**

::: paradex_py.paradex.Paradex
    handler: python
    options:
      show_source: false
      show_root_heading: true

## L2-Only Authentication (Subkeys)

For users who only have L2 credentials (subkeys) and don't need L1 onboarding:

::: paradex_py.paradex_subkey.ParadexSubkey
    handler: python
    options:
      show_source: false
      show_root_heading: true

### Usage Examples

**L1 + L2 Authentication (Traditional):**
```python
from paradex_py import Paradex
from paradex_py.environment import Environment

# Requires both L1 and L2 credentials
paradex = Paradex(
    env=Environment.TESTNET,
    l1_address="0x...",
    l1_private_key="0x..."
)
```

**L2-Only Authentication (Subkeys):**
```python
from paradex_py import ParadexSubkey
from paradex_py.environment import Environment

# Only requires L2 credentials - no L1 needed
paradex = ParadexSubkey(
    env=Environment.TESTNET,
    l2_private_key="0x...",
    l2_address="0x..."
)

# Use exactly like regular Paradex
await paradex.init_account()  # Already initialized
markets = await paradex.api_client.get_markets()
```

**WebSocket Usage:**

The WebSocket clients connect with SBE binary encoding by default, which the Paradex endpoints
require; frames are decoded to dicts before your callback runs.

```python
async def on_message(ws_channel, message):
    print(ws_channel, message)

await paradex.ws_client.connect()
await paradex.ws_client.subscribe(ParadexWebsocketChannel.MARKETS_SUMMARY, callback=on_message)
```

### When to Use Each Approach

**Use `Paradex` (L1 + L2) when:**
- You have both L1 (Ethereum) and L2 (Starknet) credentials
- You have never logged in to Paradex using this account before
- You need to perform on-chain operations (transfers, withdrawals)

**Use `ParadexSubkey` (L2-only) when:**
- You only have L2 credentials
- The account has already been onboarded (You have logged in to Paradex before)
- You do not need on-chain operations (withdrawals, transfers)

### Key Differences

| Feature | `Paradex` | `ParadexSubkey` |
|---------|-----------|-----------------|
| **Authentication** | L1 + L2 | L2-only |
| **Onboarding** | ✅ Supported | ❌ Blocked |
| **On-chain Operations** | ✅ Supported | ❌ Blocked |
| **API Access** | ✅ Full access | ✅ Full access |
| **WebSocket** | ✅ Supported | ✅ Supported |
| **Order Management** | ✅ Supported | ✅ Supported |

## Session Keys (Experimental)

!!! warning
    **Experimental.** The session endpoints are live, but this SDK API may still change.

An account owner signs one `SessionGrant` that lets a scoped, expiring Stark session key trade the
anchor account and any listed sub-accounts. A session can never withdraw. `register_session` takes
an EVM (EIP-712) owner signature; `SessionGrant` also renders SNIP-12 typed data for Stark-key owners,
but the SDK does not register those yet. Paradex enables sessions per account: until it does,
`register_session` raises `SESSIONS_DISABLED` (only once the owner's signature verifies). `SessionAccounts` then keeps a JWT (at most 15 minutes, never past the session's expiry),
a REST client and a websocket per account, routes calls by account, and drops every account at once
when the session expires or is revoked. `session.revoke()` also cancels the session's resting orders,
TWAPs and untriggered stops. With `revoke(cancel_orders=False)`, a grant with no builder signs out and
its orders keep working, and the revoked key can no longer cancel them; a builder grant still has its
TWAPs and untriggered stops cancelled and keeps only its resting orders.

Every grant states each limit: a positive decimal, or `"none"` for no cap from this session.
`markets` lists symbols or patterns, or is `["*"]` for every permitted market. Empty values are
refused before signing. `Limits()`, the default, states no caps: every limit `"none"` and markets
`["*"]`. While the server enforces no session limits, that is the only form it accepts, for grants
that approve a builder too. A grant that approves a builder can't include `trade:block` or
`account:settings`. `Limits.caps` can refuse limits
above your own ceilings before signing; there are none by default, and the server enforces its own.

When you show a grant to the owner before they sign, describe its risk in plain words.
`Limits.loss_wording()` gives "Cannot withdraw; can lose up to <maxLoss> USD by trading", or, when
`maxLoss` is `"none"`, "Cannot withdraw; trading losses are not capped by this session".

A wallet with no Paradex account can open one with its first grant, so one signature both onboards
and starts the session. Name the account the wallet would onboard to
(`fetch_onboarding({"account_signer_type": "eip191", "eth_address": wallet})["address"]`) and list no
sub-accounts. Only an EOA can do this, and the account is deployed when it is first funded.
`register_session` takes the onboarding fields `referral_code`, `marketing_code` and `utm`, which the
owner does not sign, and a `privy_access_token`; they are used only when the grant opens an account.
Such a request can also be refused with the onboarding errors, such as
`INSUFFICIENT_MIN_CHAIN_BALANCE`, `PARENT_ADDRESS_ALREADY_ONBOARDED`, or HTTP 429 `ONBOARDING_RATE_LIMITED`
(raised as `Rate limit exceeded: ONBOARDING_RATE_LIMITED`).

A grant can list the owner wallet's own EVM sub-accounts: `fetch_evm_subaccounts(eth_address)` lists
them without a login, and the owner creates one with `create_evm_subaccount()` from its own `ParadexEvm`
login. Paradex enables EVM sub-accounts per account. Before the owner signs, `register_session` refuses
any listed sub-account that is not among them, which the server would refuse with
`ACCOUNT_NOT_ELIGIBLE`. It needs the owner's address for that: `LocalOwnerSigner` has one; for another
signer, pass `owner_address`. Without the address, or when the listing cannot be read, the check is
skipped and the server refuses such a grant after the owner signs.

RFQ create, execute and drafts accept a session only when its grant includes `trade:rfq`, caps nothing
(`Limits()`), approves no builder, and Paradex has enabled RFQ sessions for the account. Otherwise they
answer HTTP 403 `REQUEST_NOT_ALLOWED`. An account not yet deployed on chain gets 400 `NOT_ONBOARDED`
from every RFQ route. A 403 is a refused action, never a revocation signal, so it does not drop the
session.

A session can deposit into its own account: `POST /v1/deposit-addresses`, and Layerswap swaps into
Paradex with `use_deposit_address` (no `source_address`). A swap out of Paradex gets HTTP 403.

A passkey registered for the Paradex app (no builder) may grant `trade`, `trade:rfq` and
`account:settings`; a builder's passkey grants `trade` only.

```python
from paradex_py import SessionAccounts
from paradex_py.message.session import SessionGrant
from paradex_py.session_accounts import LocalOwnerSigner, new_session_key, register_session

session_private_key, session_public_key = new_session_key()
grant = SessionGrant.new(
    paradex_chain="PRIVATE_SN_PARACLEAR_TESTNET",
    environment="testnet",
    account="0x<main-account>",
    subaccounts=["0x<sub-account>"],
    session_key=session_public_key,
    label="my bot",
    scopes=["trade"],
    ttl_seconds=7 * 24 * 3600,
)
# Any OwnerSigner works here, e.g. an MPC service that signs the EIP-712 typed data itself.
grant_id = register_session("testnet", grant, LocalOwnerSigner("0x<owner-eth-key>"))["grant_id"]
# The grant id is the grant's hash, so a restart needs this exact grant: keep grant.to_message() and
# grant_id with the session key, and rebuild with SessionGrant.from_message(saved_message).
saved_message = grant.to_message()

session = SessionAccounts(
    env="testnet", grant=grant, session_private_key=session_private_key, grant_id=grant_id
)
session.submit_order("0x<sub-account>", order)
await session.connect_ws()
```

::: paradex_py.session_accounts.SessionAccounts
    handler: python
    options:
      show_source: false
      show_root_heading: true

::: paradex_py.api.protocols.OwnerSigner
    handler: python
    options:
      show_source: false
      show_root_heading: true

::: paradex_py.message.session.SessionGrant
    handler: python
    options:
      show_source: false
      show_root_heading: true

### Builder approvals

An EVM owner can approve a builder's fee without opening a session: `BuilderApproval` names the
builder, its `max_fee_rate` (above 0 and at most 8 decimal places; the server sets the highest rate) and a required
`expires_at` at most 180 days out, and `register_builder_approval` has the owner sign it with
EIP-712 and sends it to `POST /v2/builders/approvals`, which needs no JWT. The server refuses an
`issuedAt` in its future, so take it from the server's clock. The owner revokes the approval with
`DELETE /v2/builders/approvals/{builder_account}`.

```python
from paradex_py.api.api_client import ParadexApiClient
from paradex_py.message.session import Builder, BuilderApproval
from paradex_py.session_accounts import LocalOwnerSigner, register_builder_approval

server_time = int(ParadexApiClient(env="testnet").fetch_system_time()["server_time"]) // 1000
approval = BuilderApproval.new(
    server_time=server_time,
    ttl_seconds=30 * 24 * 3600,
    paradex_chain="PRIVATE_SN_PARACLEAR_TESTNET",
    environment="testnet",
    account="0x<main-account>",
    builder=Builder("0x<builder-account>", "0.0005"),
)
register_builder_approval("testnet", approval, LocalOwnerSigner("0x<owner-eth-key>"))
```

::: paradex_py.message.session.BuilderApproval
    handler: python
    options:
      show_source: false
      show_root_heading: true

The owner lists its approvals with `ParadexApiClient.fetch_builder_approvals()` (live ones, newest
first; `include_inactive=True` adds revoked and expired ones, for the history) and revokes one with
`revoke_builder_approval(builder_account)`, which also cancels the resting orders naming the builder on
the account and its sub-accounts. Both need the owner's main-key login; a session or subkey
JWT is refused, and listing is also refused for an account Paradex has not enabled sessions for. Each approval reports its `status` (`active`, `revoked` or `expired`), `max_fee_rate`
and its `expires_at`, `approved_at` and `revoked_at` times in milliseconds.

### Builder Codes stats

`fetch_builder_stats(builder_account)` and `fetch_builder_leaderboard(window)` are public. Stats come
per window (`24h`, `7d`, `30d`, `all`): `fees_paid` is what traders paid the builder in USDC, before
any protocol share, with `volume`, `users` and `fills`. The leaderboard ranks builders by `fees_paid`
over one window (`7d` by default). Stats lag the fills they count. The server answers 404 for a
builder with no recorded stats, and while it has none to serve at all.

```python
client = ParadexApiClient(env="testnet")
client.fetch_builder_stats("0x<builder-account>")["results"]
client.fetch_builder_leaderboard("30d")["results"][0]["rank"]  # 1
```

## Markets v2

`fetch_markets_v2()` lists markets with the fields the markets of an asset kind and base currency
share sent once for them, in `configs`, so its response is much smaller than `fetch_markets()`'s.
`expand_markets_v2()` turns it back into one dict per market. `fetch_markets_summary_v2()` serves the
current summaries, with the figures every dated option of a base asset shares sent once, in
`underlyings`; `fetch_markets_summary_underlyings()` lists those alone. All three are public, take
comma-separated filters, and are answered gzip-encoded.

```python
from paradex_py.api.markets_v2 import expand_markets_v2

client = ParadexApiClient(env="testnet")
markets = expand_markets_v2(client.fetch_markets_v2({"asset_kind": "PERP"}))
markets[0]["order_size_increment"]
client.fetch_markets_summary_v2({"symbol": "BTC-USD-PERP,ETH-USD-PERP"})["results"][0]["mark_price"]
```

::: paradex_py.api.markets_v2.expand_markets_v2
    handler: python
    options:
      show_source: false
      show_root_heading: true

## API Documentation Links

Full details for REST API & WebSocket JSON-RPC API can be found at the following links:

- [Environment - Testnet](https://docs.api.testnet.paradex.trade){:target="_blank"}
- [Environment - Prod](https://docs.api.prod.paradex.trade){:target="_blank"}

::: paradex_py.api.api_client.ParadexApiClient
    handler: python
    options:
      show_source: false
      show_root_heading: true

::: paradex_py.api.ws_client.ParadexWebsocketChannel
    handler: python
    options:
      show_source: false
      show_root_heading: true

::: paradex_py.api.ws_client.WsRpcError
    handler: python
    options:
      show_source: false
      show_root_heading: true

::: paradex_py.api.ws_client.ParadexWebsocketClient
    handler: python
    options:
      show_source: false
      show_root_heading: true

::: paradex_py.account.account.ParadexAccount
    handler: python
    options:
      show_source: false
      show_root_heading: true

::: paradex_py.account.subkey_account.SubkeyAccount
    handler: python
    options:
      show_source: false
      show_root_heading: true

## Signing with a Key Held Elsewhere

`ExternalSignerAccount` signs through an `ExternalSigner`, so the L2 private key never enters
this process. `HeaderSigner` is the signer for a signing proxy that sits between the client and
Paradex. For each signed request it sends the message hash, base64-encoded, in a header you name,
and puts a stand-in where the signature goes. The proxy signs the hash and swaps in the real signature.

The header carries only the hash. A proxy that needs to know what it is signing has to rebuild the
hash from the request body.

```python
from paradex_py.account import ExternalSignerAccount, HeaderSigner
from paradex_py.api.api_client import ParadexApiClient
from paradex_py.environment import TESTNET

client = ParadexApiClient(env=TESTNET, api_base_url="https://your-signing-proxy/v1")
account = ExternalSignerAccount(
    config=client.fetch_system_config(),
    l2_address="0x...",
    l2_public_key="0x...",
    signer=HeaderSigner(header="X-Sign-Hash", signature="PROXY_SIGNATURE"),
)
client.init_account(account)
client.submit_order(order)
```

The account must already be onboarded, and on-chain operations are not supported.

A signer that returns headers, such as `HeaderSigner`, has three more limits:

- It signs REST requests only. A WebSocket order has no headers, so the WebSocket client refuses it.
- Each request carries one signature. A batch of several orders, or an execute that accepts several
  offers, is refused before anything is sent.
- Share one account across threads only if they never sign and send at the same time.

::: paradex_py.account.external_signer_account.ExternalSignerAccount
    handler: python
    options:
      show_source: false
      show_root_heading: true

::: paradex_py.account.external_signer_account.HeaderSigner
    handler: python
    options:
      show_source: false
      show_root_heading: true
