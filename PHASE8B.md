# Phase 8B · Independent market valuation

**Finding.** Quainance has an observable WQI/WQUAI market. The observed USDT route and legacy pool do not provide usable corroboration. The deployed WQI token has evidence of a working mint path and a specified nominal unit mapping. Active redemption, aggregate backing and execution costs still need verification for a native-QI payout comparison. The dashboard reports **INSUFFICIENT DATA** for payout advice.

## Verified sources

| Source | Observed behavior |
| --- | --- |
| [Quai conversion docs](https://docs.qu.ai/learn/tokenomics/token-dynamics/conversions) | Describe protocol pricing and conversion mechanics. The advisor's existing authoritative endpoint remains [Cyprus-1 public RPC](https://rpc.quai.network/cyprus1), using `quai_getMiningInfo`, `quai_getBlockByNumber` and same-head `quai_qiToQuai`. |
| [Explorer home](https://explorer.qu.ai/) and [current price API](https://explorer.qu.ai/api/price/current) | The Explorer's published app reads `quai.usd` and `qi.usd` directly from this endpoint. On 2026-11-22 at 12:58:30 UTC it returned $0.006814 QUAI from `mexc` and $0.770906274932 QI from `derived:protocol-rate`. The quotient is 113.13563 QUAI/QI. Explorer QI is protocol-implied. |
| [Explorer API docs](https://explorer.qu.ai/api-docs), [Mining](https://explorer.qu.ai/stats/mining), [Quai ↔ Qi](https://explorer.qu.ai/stats/quai-qi) | The published docs list [mining summary](https://explorer.qu.ai/api/mining/summary), [asset stats](https://explorer.qu.ai/api/stats/assets), [TVL](https://explorer.qu.ai/api/stats/tvl) and contract details. These returned JSON. The published stats code also references `/api/convert/quote` with `direction` and `amount`, plus optional `slip`. The advisor continues to use the official RPC for reward and conversion data. |
| [Supply Tracker Qi dashboard](https://supply.qu.ai/dashboard/qi) and [observed daily API request](https://supply.qu.ai/api/qi?period=day&from=2026-11-19&to=2026-11-22) | The published client requests `/api/qi?period=day&from=…&to=…`. Its partial 22 November row returned quote block 11261281, 113.047299706633269124 QUAI per native QI, and a 0.006821 QUAI/USDT close from MEXC. The page describes its Qi price as implied from the protocol quote and QUAI market data. |
| [GeckoTerminal API docs](https://api.geckoterminal.com/docs/index.html) and [Quai network listing](https://www.geckoterminal.com/quai-network/pools) | Network ID `quai-network`. Verified `GET /api/v2/networks/quai-network/pools/{address}`, [the four-pool batch request](https://api.geckoterminal.com/api/v2/networks/quai-network/pools/multi/0x00602f12ea0491f02865aa6c418815319e2a645b,0x007b1b56ef119cdeac383eacbcccd9dadfa7e322,0x001f91029df78af6d13cbffa8724f1b2718da3f1,0x0021f5cc862ebb0252ba209266f2fabbc7592e83), and `GET /api/v2/networks/quai-network/pools/{address}/trades`. The active pool's trade endpoint initially returned HTTP 429 and later returned trade data. |
| [Explorer TVL API](https://explorer.qu.ai/api/stats/tvl) | Reports Quainance reserves, estimated fee rate of 30 bps, and source freshness. Its source is the Quainance subgraph for factory `0x0018a110b6ca369dcf5ab062c72f049e93b9ede2`. The sampled data watermark was 11261035 and 12:48:30 UTC. |
| [Quai contract reads](https://rpc.quai.network/cyprus1) | `eth_chainId` returned 9. `quai_call` with selectors `0x313ce567`, `0x0dfe1681`, `0xd21220a7`, and `0x0902f1ac` returned token decimals, token0, token1 and V2 reserves respectively. The three candidate pools all held the expected token contracts. The observed latest-state reads were separate from the GeckoTerminal snapshot. |

## Tokens and redemption

| Asset | Contract or ledger | Decimals |
| --- | --- | ---: |
| WQI | `0x002b2596ecf05c93a31ff916e8b456df6c77c750` | 18 |
| WQUAI | `0x006c3e2aaae5db1bcd11a1a097ce572312eaddbb` | 18 |
| USDT on Quai | `0x0049f7cbca3556c2dfae62aafa7015f99de1b8f5` | 6 |
| Native QI | Quai UTXO ledger | 3 |

The [Rust SDK wrapper adapter](https://docs.rs/crate/quai-sdk/0.1.0-alpha.9/source/src/wrappers.rs) names the same WQI and WQUAI deployments. It specifies `10^15` WQI atoms per Qit, or a nominal 1 WQI per native QI with the independently read 18 decimals and 1,000 Qits per QI. It describes native wrapping into protocol backing followed by `claimDeposit()`, and `unwrapQi(address,uint256,uint64)` for redemption. The [Quainance tutorial](https://www.youtube.com/watch?v=qxR42fAdDsI) demonstrates a redemption flow. The [node release notes](https://github.com/dominant-strategies/go-quai/releases) describe a 10-zone-block lock on newly unwrapped outputs after activation.

The [Explorer WQI contract record](https://explorer.qu.ai/api/contract/0x002b2596ecf05c93a31ff916e8b456df6c77c750) records a canonical deployment but flags its source as unverified and exposes a standard ERC-20 ABI. [The published WQI address history](https://explorer.qu.ai/api/address/0x002b2596ecf05c93a31ff916e8b456df6c77c750/transactions?limit=50&excludeCoinbase=true) yielded 25 `claimDeposit()` calls and 25 approvals when checked with `quai_getTransactionByHash`. At block 11261337 the [successful claim receipt](https://explorer.qu.ai/tx/0x00620063348bec737fbe7ab0fcb7ff28e05aa3197162ea8019723eff1b5d40ee) had a WQI mint from the zero address of 2.5 × 10^18 atoms and a second contract event containing 2,500. The receipt cost about 1.366 QUAI in gas for the claim alone. The block-pinned `quai_getCode` response contains dispatch selectors `0x29d07a51` for claim and `0xbc35bafe` for unwrap. A `quai_getLogs` scan of the 50,000 blocks ending at 11261337 yielded no WQI transfers to the zero address, so the investigation has no independently traced burn-to-settled-QI receipt. The recorded mint and known nominal ratio leave aggregate solvency, size limits and ongoing redemption reliability open.

At that same block, WQUAI's `totalSupply()` in 18-decimal atoms equaled its native QUAI contract balance from `quai_getBalance`. This supports using WQUAI as a QUAI quote unit at the sampled block. WQI `totalSupply()` was readable but the independent aggregate native-QI collateral was not reconciled.

## Pool observations

GeckoTerminal snapshot at approximately **2026-11-22 13:13 UTC**. Liquidity and volume are provider-reported USD metrics. The native-QI valuation gate remains closed for every row.

| Pool | Wrapped spot | Liquidity | 24h volume / trades | Latest trade and quality |
| --- | ---: | ---: | ---: | --- |
| [Quainance WQI/WQUAI](https://api.geckoterminal.com/api/v2/networks/quai-network/pools/0x00602f12ea0491f02865aa6c418815319e2a645b) | 133.1335 WQUAI/WQI | $55,003 | $125.32 / 64 | 13:07:41 UTC. Passed the preliminary spot checks. An earlier sample around 13:03 UTC counted two unique traders, so the trade count overstates breadth. |
| [Quainance WQI/USDT](https://api.geckoterminal.com/api/v2/networks/quai-network/pools/0x007b1b56ef119cdeac383eacbcccd9dadfa7e322) | 0.917679 USDT/WQI | $11,496 | $0 / 0 | No trades in 24 hours. The on-chain reserve ratio was 0.913736 USDT/WQI and the reserve timestamp was 2026-11-21 09:11:46 UTC. |
| [Legacy QuaiSwap WQI/WQUAI](https://api.geckoterminal.com/api/v2/networks/quai-network/pools/0x001f91029df78af6d13cbffa8724f1b2718da3f1) | 137.6942 WQUAI/WQI | $86.89 | $0 / 0 | No trades in 24 hours. The reserve timestamp was 2026-11-13 20:47:54 UTC. Excluded for liquidity and inactivity. |
| [Quainance USDT/WQUAI](https://api.geckoterminal.com/api/v2/networks/quai-network/pools/0x0021f5cc862ebb0252ba209266f2fabbc7592e83) | 145.5174 WQUAI/USDT | $20,260 | $117.57 / 7 | 10:26:23 UTC. Excluded for trade age, so the USDT route lacked two eligible legs. |

The RPC reserve ratio for the direct Quainance pool was **133.15539 WQUAI/WQI** near the 13:00:28 UTC reserve update. For an illustrative **100 WQI** sale, a constant-product quote with the Explorer's estimated 30 bps Quainance fee was **0.63%** below reserve spot for WQI/WQUAI and **1.86%** below spot for the first leg of WQI/USDT. The shallow legacy pool was **68.02%** below spot from reserve impact alone, before fees. These figures use the observed reserves and `amountOut = reserveOut × amountInAfterFee / (reserveIn + amountInAfterFee)`. They exclude wrap/claim fees, gas, route changes, bridge costs and settlement delays. Live size-based execution quotes remain a blocker for advice.

## Implementation and interpretation

- The advisor collects a bounded public pool batch and verifies trade times for pools that pass the minimum activity checks. It uses request timeouts, bounded JSON responses, and HTTP 429 backoff with `Retry-After`. Market observations stay in memory. Reward collection and SQLite history use the existing Phase 8 paths.
- The initial research thresholds are a five-minute fetch age, a one-hour trade age, $5,000 reported liquidity, $100 reported 24-hour volume and five 24-hour trades. Both legs must qualify for a WQI → USDT → WQUAI path. When eligible paths differ by more than 5%, the comparison is withheld. Eligible paths are selected by hop count and then liquidity.
- The direct WQUAI quote, or the product of both USDT route quotes, provides a wrapped spot rate. The potential gross comparison uses QUAI as numéraire. The QUAI reward is valued at one QUAI per QUAI and the QI reward is multiplied by WQI per native QI and WQUAI per WQI, conditional on verified wrapper equivalence. A separate same-head protocol reference multiplies the QI reward by protocol QUAI/QI. Neither calculation uses network difficulty as a market price.
- The dashboard shows source, recent trade time, liquidity, the protocol reference and the reason for any withheld comparison. Advanced includes the observation time, activity, pool and token identifiers, and endpoint provenance. The research feed has no path to payout alerts. Production native-QI estimates remain gated.
- Evidence for future manual advice remains insufficient. Review backing and redemption, independent market depth and activity over time, and end-to-end QUAI and native-QI liquidation costs at realistic payout sizes. Treat payout preference and reward difficulty independently from market price divergence.

## Historical verification

301 Python tests and 12 JavaScript tests passed. The verification run used temporary test state and ephemeral loopback sockets. A live integration check at approximately 13:37 UTC used a separate temporary database and no listening socket. It recorded one verified reward sample, showed 133.08978 WQUAI/WQI alongside a same-head protocol quote of 113.03143 QUAI/QI, withheld the native-QI gross estimate and returned INSUFFICIENT DATA.
