# QUAI/QI payout controller

The dashboard can onboard miners, detect an exact configured payout, and evaluate a per-miner profitability policy continuously. It controls no mining traffic. Fresh workspaces try the official Cyprus-1 public RPC first. A trusted Custom RPC or an existing Local node is optional. See the [Phase 6B release guide](PHASE6B.md) for the pinned identity, live capability report and independent price research. **Automatic payout writes are disabled in this release.** The automatic dispatcher runs end to end against simulated devices.

## First run on Linux

Use Python 3.13 and an unpacked project directory. No pip packages, browser downloads or wallet secrets are needed. From the project directory:

```sh
./quai-dashboard
```

Open `http://127.0.0.1:8765/`. Sign in as `operator` using the password file printed by the launcher. The service starts Disabled. The setup wizard takes you through both payout addresses, a policy preset, discovery or manual registration, device selection, and a review. Registration stores the literal IP. Select **Identify device** to allow a supported read-only management probe. Discovery requires separate approval for each private scan.

Enable Shadow to evaluate with the chosen policy, or Dry-run to inspect a supported Phase 5 configuration plan. Selected miners are re-read at their evaluation cadence. Their detected payout is an exact address match after parsing the reported authorization format. Unknown, ambiguous and unavailable results do not supply a payout baseline for managed evaluation or authorization. Configured primary, observed active pool and independently verified Stratum authorization are distinct signals. The operator-reported baseline remains available for existing unmanaged shadow workflows.

| Preset | Minimum advantage | Duration | Polling interval | Minimum qualifying polls | Cooldown |
| --- | --- | --- | --- | --- | --- |
| Balanced | 0.25% | 3 min | 60 s | 3 | 5 min |
| Aggressive | 0.10% | 1 min | 30 s | 3 | 5 min |
| Conservative | 1% | 10 min | 120 s | 5 | 30 min |
| Custom | User-defined | User-defined | User-defined | User-defined | User-defined |

The default numerical tolerance for new workspaces is 0.01 percentage points. An advantage at or below tolerance breaks the streak, independently of the preset threshold. Settings migration preserves existing thresholds, durations, intervals, polls, cooldowns, payout addresses and modes. It initializes tolerance to zero to preserve prior policy behavior and selects no miners for management automatically. A custom policy and tolerance can be set separately for each miner. Existing local state and journals follow the Phase 5 and dashboard compatibility rules.

## Operation without a local Quai node

The dashboard checks the built-in Official provider automatically. If it cannot supply verified mining inputs, select Custom in Advanced connection. Obtain a trusted, post-Polaris **zone** RPC endpoint and its chain ID and height-zero work-header hash from an operator you trust. Pin the identity using values obtained independently of the endpoint being evaluated. Example using shell variables you supply:

```sh
./quai-dashboard --remote-rpc "$QUAI_ZONE_RPC" \
  --chain-id "$QUAI_CHAIN_ID" --genesis-hash "$QUAI_ZONE_GENESIS"
```

Use `--secondary-rpc "$QUAI_SECONDARY_RPC"` for a second independently operated endpoint in the same zone. URLs require HTTPS and exclude embedded credentials, query parameters and fragments. The Official primary URL and identity are built in. The authenticated Advanced form can save trusted Custom endpoints and optional secondary corroboration. The browser contacts only the local dashboard. The remote provider checks chain identity around reads, canonical head and previous anchor, timestamps, and same-head conversion. A secondary endpoint must also agree on the canonical head, anchor and quote. The provider does not depend on any Stratum stats service. This is trusted RPC corroboration with consensus cross-checks, with no local consensus or SPV verification. A source that lacks any required RPC or returns inconsistent data produces HOLD.

The RPC methods are exposed under the `quai` namespace. The remote provider reads `quai_chainId`, `quai_getBlockByNumber`, `quai_getMiningInfo` and a block-pinned `quai_qiToQuai`. The collector and valuation engine reuse the existing Polaris checks and formulas. A compatible third-party API or future verified lightweight feed can implement the same snapshot and price interface. [go-quai namespace registration](https://github.com/dominant-strategies/go-quai/blob/6561a9f89a027fb5b76fbe75ecf48ffe93c8370d/internal/quaiapi/backend.go#L213-L223) [Chain identity](https://github.com/dominant-strategies/go-quai/blob/6561a9f89a027fb5b76fbe75ecf48ffe93c8370d/internal/quaiapi/quai_api.go#L102-L105) [Canonical block](https://github.com/dominant-strategies/go-quai/blob/6561a9f89a027fb5b76fbe75ecf48ffe93c8370d/internal/quaiapi/quai_api.go#L722-L741) [Mining inputs](https://github.com/dominant-strategies/go-quai/blob/6561a9f89a027fb5b76fbe75ecf48ffe93c8370d/internal/quaiapi/quai_api.go#L2332-L2400) [Conversion quote](https://github.com/dominant-strategies/go-quai/blob/6561a9f89a027fb5b76fbe75ecf48ffe93c8370d/internal/quaiapi/quai_api.go#L1570-L1597)

### What the protocol-implied valuation measures

Let `A` be the full QUAI reward pool in its, `B` the full QI mining reward in qits, and `P` the QUAI market price. The post-fork base slots use `floor(A/9)` and `floor(B/9)`. The protocol conversion for 1 QI uses `floor(1000*A/B)` its. As a result, the QI-to-QUAI gross slot value ratio simplifies to:

```text
floor(B/9) × floor(1000*A/B) / (1000 × floor(A/9))
```

Without integer rounding the ratio is exactly 1. The QUAI market price cancels. Residual deviations can follow the integer truncation of slot or conversion units. They are not evidence of an independent QI market premium, and can still exceed a small numerical threshold. The automatic dispatcher rejects recommendations based on this implied quote. The dashboard continues to show the existing gross model for monitoring. Realized profitability also depends on included shares, payout and lockup rules, fees, liquidity, slippage and downtime. No independent QI market source is bundled. [Conversion and base-slot arithmetic](https://github.com/dominant-strategies/go-quai/blob/6561a9f89a027fb5b76fbe75ecf48ffe93c8370d/consensus/misc/rewards.go#L59-L86)

## Mining upstreams

The miner keeps its own Stratum host, port, transport and worker. The provider used to calculate profitability is separate from the upstream to which the miner submits shares.

| Upstream | Payout semantics and Phase 6 support |
| --- | --- |
| go-quai Stratum | Documented address-based payout selection on the algorithm listener. An operator-configured matching endpoint is a compatibility hint. Aggregate worker stats alone cannot prove that a physical device received and mined a job under the new payout. See [Phase 5 source and verification notes](PHASE5.md). |
| StratumX | Its connection guide documents address-based payouts for both ledgers. The controller recognizes the documented SHA-256 host/port tuples only. Remaining algorithm endpoints need their own pinned mapping and per-device accepted-job evidence. Monitoring only in this release. [StratumX connection guide](https://www.stratumx.org/mine/connect) [Quai StratumX announcement](https://www.qu.ai/blog/quai-network-introduces-stratumx-solo-mining) |
| Native P2P mining client | Requires the exact client/version, an evidence-backed payout setting and a way to verify accepted work for that device. There is no shared validated payout-change interface here. Monitoring only. |
| Other pools | Pool accounts, worker syntax, coinbase policy, minimums and payout schedules can differ. A pool advertising QUAI mining does not by itself establish QI support on the same endpoint. Monitoring only unless a pool-specific contract and verifier are supplied. [Example pool documentation](https://f2pool.zendesk.com/hc/en-us/articles/43808763023897-Quai-QUAI-mining-pool-launched-at-f2pool) |

## Hardware compatibility and live pilot blockers

| Hardware | Detection and preview | Live Apply blocker |
| --- | --- | --- |
| Avalon Q `25052801_14a19a2` | Supported read-only pool detection when the device reports unambiguous current pool data. | No verified firmware-specific reversible configuration write, persistence, privilege or activation behavior. Other Avalon Q firmware is identification-only until separately validated. |
| ElphaPex DG Home 1 V1.0.4 | Identification only. | Active-pool clock semantics and reversible configuration write are unverified. |
| ElphaPex DG Home 1 V1.0.5 | Documented read-only pool evidence where the supported schema and management access allow it. | Reversible firmware-specific write, activation and privilege behavior are unverified. Dashboard discovery sends no management credentials. |
| AxeOS / Bitaxe | Reads supported configured primary fields. Stock v2.4.2 plain Stratum supports a source-reviewed plan and the simulated username update, readback and restart sequence. | Exact production board/firmware qualification, device-specific authorization, trusted transport, independent active-primary and fallback checks, and accepted fresh-job proof. Other firmware has no write plan. |
| Linux NVIDIA / quai-kawpow-miner | Existing read-only NVIDIA/process inspection. | No controller-owned dedicated process or service has been provisioned or qualified. A safe lifecycle needs owned configuration, process identity, staged validation, bounded shutdown, exact relaunch, accepted-work verification and rollback. The controller does not signal or restart third-party processes. |

The simulated automatic dispatcher takes a device-specific, expiring grant tied to the hardware identity, firmware, algorithm, endpoint, worker, address pair and cooldown. The grant requires a verified recovery plan. The dispatcher checks a fresh committed recommendation and upstream evidence both before planning and before execution. The existing Phase 5 state machine journals the original authorization value privately, verifies configuration and fresh accepted activity independently, and enforces cooldowns. Restart recovery can reconcile a clearly completed switch without repeating a write. Uncertain outcomes remain blocked for review.

No browser action authorizes Apply. A future pilot needs an isolated qualified device, an independently actionable economic signal, device-bound upstream proof of a share accepted for a newly authorized job, a management transport and rollback qualified on that exact firmware, and explicit per-device operator approval. The present simulated counters are verification fixtures, and the production dashboard never instantiates a simulation grant or hardware write transport.

## Read-only checks on mining-host

```sh
cd /path/to/quai-profitability-switcher
python3 -B -m unittest discover -q
node --check web/app.js             # Optional JavaScript syntax check
./quai-dashboard --help

phase6_state="$(mktemp -d /tmp/quai-phase6.XXXXXX)"
./quai-dashboard --workspace "$phase6_state" --port 8765 \
  --rpc-port 9200 --stats-port 3336 \
  --controller-db ./data/controller.sqlite3 --profiles ./nodes.json
```

The temporary workspace starts Disabled and preserves the existing database. To check existing live telemetry through reads, choose the existing `mining-host` profile and Shadow in the authenticated browser. Leave the devices unselected to view the network comparison without scheduled ASIC probes. Select a device or use a discovery action only when you want the corresponding management reads. See the [dashboard guide](DASHBOARD.md) for authentication and localhost status checks.
