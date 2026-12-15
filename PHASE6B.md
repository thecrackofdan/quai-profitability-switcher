# Official Quai RPC and release readiness

A fresh dashboard workspace selects **Official · Quai Mainnet · Cyprus-1**. The setup wizard begins with payout addresses, discovery and policy. If the official connection cannot supply verified mining inputs, open **Advanced connection** and select a trusted Custom HTTPS RPC or a Local node you already operate. The service holds instead of silently switching providers. Starting with the official candidate does not require running a node.

## Network identity and capability

Profile version `go-quai-v0.57.1-cyprus-1` fixes the following values in the application.

| Field | Pinned value |
| --- | --- |
| Endpoint | `https://rpc.quai.network/cyprus1` |
| Chain ID | `9` |
| Current work-header location | `0x0000` |
| Height-zero work-header hash | `0xac81c28f1a72591b87b5f16c9793cdc0e87c45c6d426d1a364c3b8f6386b5b8b` |

The URL and chain ID are published in Quai integration materials. The hash comes from the independent v0.57.1 release, commit `6561a9f89a027fb5b76fbe75ecf48ffe93c8370d`. The Colosseum configuration selects ProgPoW, the genesis commit writes the work-object hash at height zero, and Quai RPC marshals that hash as `woHeader.hash`. The check also validates the live header location so a chain-wide genesis match alone cannot identify the zone. [Official viem integration](https://www.qu.ai/integrations/viem) [Release](https://github.com/dominant-strategies/go-quai/releases/tag/v0.57.1) [Genesis constant and Chain ID](https://github.com/dominant-strategies/go-quai/blob/v0.57.1/params/config.go#L27-L66) [Genesis selection](https://github.com/dominant-strategies/go-quai/blob/v0.57.1/cmd/utils/flags.go#L1634-L1645) [Canonical height-zero write](https://github.com/dominant-strategies/go-quai/blob/v0.57.1/core/genesis.go#L277-L297) [Work header hash and location](https://github.com/dominant-strategies/go-quai/blob/v0.57.1/core/types/wo.go#L1403-L1419)

The capability check requires a valid chain ID and genesis, a fresh canonical header, mining info describing that same head, and a block-pinned conversion that agrees with the existing Polaris consensus cross-check. A configured secondary must corroborate the same identity, header, continuity anchor and conversion. The report distinguishes connectivity from readiness and classifies missing, restricted, invalid-parameter, rate-limited, temporarily unavailable and malformed responses. Dependent checks remain unchecked if their prerequisites fail. Provider configuration changes invalidate old displayed results and reset the associated policy streak; the application keeps history.

Remote checks and sample operations use up to 3 seconds per call and a 12-second operation budget. Ready status is rechecked after 5 minutes. Failures back off exponentially from 30 seconds to 15 minutes. HTTP 429/503 retry instructions are honored up to one day. Successful remote samples and conversion quotes may be shared for up to 3 seconds using the anchor or head identity as appropriate. A different sampled head invalidates the quote cache. Browser status requests only read the shared state, and the explicit check action coalesces with the same provider's scheduler and backoff. The dispatcher still requires fresh coherent evidence.

### Actual public RPC probes

At **2026-11-20 16:21 UTC** in this development environment, `python3 -B -m rpc_health` reported **unavailable** with reason **RPC host name could not be resolved**. Bounded direct POSTs to the exact endpoint for chain ID, height-zero header and mining info independently returned curl code **6** and HTTP **000**. An earlier bounded conversion-method connectivity probe also failed at DNS. There was no HTTPS or JSON-RPC response, and no fresh head was obtained for a valid pinned conversion request. None of the public endpoint's method capabilities is confirmed by this run. This observation describes DNS in the execution environment, rather than an endpoint restriction or public outage.

Phase 6C uses the wire shapes reported from mining-host. The public adapter reads `quai_getBlockByNumber([tag, false])` and takes the canonical hash from the block object. It validates the nested header and uses the separate `woHeader` when present. For a conversion it sends `quai_qiToQuai(["0x3e8", block_hash])` and rechecks the sampled height. Normal advancement beyond that height is allowed while the sampled block remains canonical. A conflicting block at that height rejects the quote. The official chain, genesis and zone pins continue to apply. The standalone check needs no market data or local node. [Block response source](https://github.com/dominant-strategies/go-quai/blob/v0.57.1/internal/quaiapi/quai_api.go#L1078-L1085) [Hash-string selector](https://github.com/dominant-strategies/go-quai/blob/v0.57.1/rpc/types.go#L127-L181)

The corrected integrated check passed against sanitized response-shape fixtures, including the supplied hexadecimal conversion quantity. The live integrated attempt in this development environment at **17:23 UTC** still failed at DNS. The reported mining-host method results establish the individual wire behavior. Live readiness for the corrected integrated path awaits a `ready` result from the standalone command on mining-host.

When running from a connected host, the probe prints a UTC check timestamp, connection state, per-method statuses and a redacted explanation. A `ready` result exits zero and includes the tested head height, hash, timestamp and verified conversion amount. Any other result exits nonzero. Ready means data is compatible at the tested head. It says nothing about profitability actionability or hardware eligibility.

## Independent valuation findings

The conversion-based price remains informational. For the same-head gross comparison the QUAI market price cancels, and rounding can leave a small apparent edge. The dashboard returns **HOLD** for this signal. No independent valuation source is enabled.

| Candidate and usable direction | Depth, costs and size | Timing, data access and failure behavior | Independence and usability |
| --- | --- | --- | --- |
| **Quainance WQI sell** into native QUAI or Quai-bridged USDT. WQI is an EVM token representing wrapped QI, while a miner receives native QI UTXOs measured in qits, with 1 QI = 1,000 qits. Resolve the exact wrapper, token addresses and base-unit mapping on chain before comparing them. | Pool existence is documented. Executable depth, router and each hop's fee need verification at the miner's exit size. Account for native-to-wrapped costs, gas, minimum output, price impact, and any subsequent bridge or fiat exit. | A candidate implementation needs verified wrapper/router contracts, word-size and token metadata checks, and a block-pinned read-only sell quote with its height, timestamp and explicit expiration. Treat a missed or changed head, insufficient depth, failed wrapping route or excessive impact as unavailable. No verified production quote API, fee schedule or measured live depth was established here. | An executable WQI exit could provide an independent **proxy** for QI after wrapping costs, timing and settlement checks. An advertised route, TVL or reserve ratio is insufficient. [Quainance launch](https://www.qu.ai/blog/quainance-is-now-live) [Bridged USDT identity](https://www.qu.ai/bridge) [Wrap and unwrap handling](https://github.com/dominant-strategies/go-quai/blob/v0.57.1/core/state_processor.go#L447-L534) |
| **Native QUAI spot bids**, e.g. QUAI/USD on Kraken. Use bid-side **sell QUAI → USD** for a mined-QUAI exit. | Sum the bid levels for an explicit quantity. Apply the operator's trading fee tier and account for deposit availability and settlement costs. No current depth was measured. | Public order-book data provides levels and timestamps. Require a fresh book, relevant quote currency and verified asset identity. Reject insufficient depth, stale or inconsistent books, or unavailable deposits if treating them as realizable. | Independent QUAI leg only. It supplies no native-QI bid, and an unrelated `QI` ticker is not Quai QI. [Kraken listing](https://blog.kraken.com/product/asset-listings/quai-is-available-for-trading) [Order book API](https://docs.kraken.com/api-reference/market-data/get-order-book) |
| **Native QI spot or firm OTC sell** for QUAI or a common quote asset. | A qualifying quote needs verified QI UTXO settlement, executable bid size, fees, expiry and counterparty or contract guarantees. No verified native-QI venue or firm public bid was found in this review. | Require venue-specific read access and minimum depth, a short explicit expiry or valid on-chain fill conditions, asset identity, and verifiable settlement routing. A missing or expired firm quote produces HOLD. | Potentially independent if a genuine executable market becomes available. Unsupported here. |
| **Native QI-to-QUAI protocol conversion**, including the published supply tracker valuation. 1,000 qits are quoted in QUAI base units (its). | Protocol conversion is distinct from an order book. A realistic estimate needs execution-time conversion terms, gas, slippage and settlement/lock timing. The same-head gross quote used in this controller omits those costs. | Available through a compatible block-pinned RPC. The quote must match the fresh reward head. Missing, delayed or inconsistent data produces HOLD. The wallet documents deferred conversion and locked output. | A real conversion route, with a price derived from the same reward ratio. It provides no independent advantage for dispatch. [Quai FAQ](https://www.qu.ai/blog/quai-network-faqs) [Supply tracker](https://supply.qu.ai/dashboard/qi) [Consensus conversion](https://github.com/dominant-strategies/go-quai/blob/v0.57.1/consensus/misc/rewards.go#L59-L86) |

## Release blockers in priority order

1. **Qualify the public RPC from a network that can reach it.** Confirm all required methods, shape, continuity, freshness and sustained behavior under the service's limits. A compatible operator-approved HTTPS RPC is the standalone alternative. Local remains optional.
2. **Find an independently executable QI valuation.** Validate the actual asset, exit size, costs, depth and expiry against an independent QUAI leg. The present model holds even when the RPC is fully ready.
3. **Qualify hardware and mining upstream evidence.** Production Apply remains disabled. Stock AxeOS needs validated active-primary and post-authorization accepted-job proof, Avalon Q and DG Home need reversible firmware-specific write qualification, and NVIDIA needs a qualified controller-owned lifecycle. See [Phase 6 compatibility](PHASE6.md#hardware-compatibility-and-live-pilot-blockers).

## Read-only checks on mining-host

```sh
cd /path/to/quai-profitability-switcher
python3 -B -m unittest discover -q
node --check web/app.js
python3 -B -m rpc_health

public_state="$(mktemp -d /tmp/quai-phase6b-public.XXXXXX)"
./quai-dashboard --workspace "$public_state" --port 8765 \
  --controller-db ./data/controller.sqlite3
```

Open `http://127.0.0.1:8765/` and sign in with the generated password file. Open **Advanced connection** to inspect the capability report. The workspace starts Disabled with Official selected. Existing files are read only. Shadow can run with no selected miners, which avoids scheduled hardware probes. Exit with Ctrl-C. For a separate optional local comparison:

```sh
local_state="$(mktemp -d /tmp/quai-phase6b-local.XXXXXX)"
./quai-dashboard --workspace "$local_state" --port 8765 \
  --rpc-port 9200 --stats-port 3336 \
  --controller-db ./data/controller.sqlite3 --profiles ./nodes.json
```

The existing Local defaults are preserved for Phase 5B/6 dashboard workspace migrations. If Phase 6 used a Custom RPC via startup flags, run the same command once during migration so those options are saved in the new settings schema. Future restarts can omit those flags. An explicit startup override selects and persists the requested provider. The official endpoint is only the default for new workspaces.
