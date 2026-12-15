# Quai Mining Advisor

> **Experimental research software.** Independent native-QI valuation remains unverified. The default advisor displays market research and withholds payout recommendations. The legacy controller supports provisional shadow evaluation and simulated switching. Production automatic switching is disabled.

The advisor monitors QUAI and QI rewards on Cyprus-1 and shows whether a sustained payout advantage can be established. Choose your current payout in Preferences and make any payout change on your equipment yourself.

## Run locally

The advisor uses the Python standard library and a web browser. Reward monitoring needs HTTPS access to the official public Cyprus-1 Quai RPC. Wrapped-market research also needs HTTPS access to GeckoTerminal. The fixture suites were tested on Linux with Python 3.13.5 and Node.js 20.19.2. Node.js is only required for the JavaScript regression tests. No account, wallet, equipment details, RPC credentials, or local node is needed.

```sh
./quai-advisor
```

Open **http://127.0.0.1:8766/** and sign in as `operator`. The launcher prints the path to the generated password file. In a second terminal, use:

```sh
cat "${XDG_STATE_HOME:-$HOME/.local/state}/quai-advisor/operator-password"
```

Use `./quai-advisor --port 8767` to choose another loopback port. Stop with Ctrl+C. Leave the advisor running to collect history. Only the loopback address accepts requests. Changing preferences requires authentication, the local origin, and a CSRF token. The dashboard password and SQLite database are stored under `${XDG_STATE_HOME:-$HOME/.local/state}/quai-advisor/` with private permissions.

## Read the dashboard

- **Network and freshness** show the last verified Cyprus-1 zone height, block time, and collection time. The app checks chain ID, genesis, zone, and canonical block consistency. A sample with a head older than 180 seconds cannot support advice. On a failed poll the last verified values remain visible with an unavailable or stale status.
- **Rewards** are gross amounts per equally qualifying included slot. The reported QUAI reward uses the protocol’s logarithmic base reward and includes the smoothed fee component. The QI base reward scales linearly with effective reward difficulty at a fixed height, subject to the reward schedule and integer rounding. The dashboard charts observed reward change and zone, effective, and algorithm-specific workshare difficulty. History is collected locally from startup onward. If chain continuity cannot be verified, the chart starts a new series. SQLite retains up to seven days of distinct observed heights, and the dashboard charts up to the latest 24 hours measured from the most recent sample.
- **Protocol conversion** is the gross QUAI quote for one QI from `quai_qiToQuai`, pinned to the same block as the rewards. The protocol quote is based on the reward calculation itself. Comparing slots at that rate can expose integer rounding effects, which provide no independent evidence of a payout advantage.
- **Market data** shows observed WQI pool prices, data quality, and the protocol reference. Advanced shows pool and token identities, trade activity, and freshness. See the [Phase 8B investigation](PHASE8B.md).
- **Payout advice** is **INSUFFICIENT DATA** with **Profitability not determined** when independent prices are missing, expired, invalid, or unavailable, or network data is unsuitable. The default launch shows wrapped-token market research and keeps payout advice disabled in Phase 8B. With an independent feed, **HOLD** covers a tie, an advantage for the current payout, or an advantage still below the configured threshold or duration. **CONSIDER SWITCHING** requires independent common-currency estimates for both assets and a positive advantage that clears the configured threshold for the configured duration. Comparisons estimate gross value per qualifying slot.

Preferences default to QUAI, a 7.5% minimum advantage, a 900-second duration, a 60-second monitoring interval (adjustable from 15 to 120 seconds), and notifications off. A positive duration requires consecutive eligible polls spanning that duration. Missed or invalid polls, chain discontinuities, policy changes, and restarts interrupt the streak. Browser notifications are optional and require an open dashboard, browser support, and browser permission. An alert is sent once for each new **CONSIDER SWITCHING** episode.

## Architecture and tests

`quai-advisor` launches `advisor_web.py`. The dashboard exposes the status API, preferences API, and static interface. `advisor.py` owns monitoring, the advisor database, history, and decision state. It reuses the public RPC reader in `chain_provider.py`, consensus validation in `profitability.py`, decimal comparisons in `compare.py`, and the policy in `decision.py`. The launcher has no hardware-control, worker-inventory, GPU, or local node dependencies.

An independent valuation integration can implement the existing `PriceProvider` interface and supply a `MarketPrices` observation for both assets, with a common currency, source, and timestamp. Validate the independence and quality of that source before wiring it into the launcher. Protocol-derived price pairs are rejected. This release has no manual valuation input.

The Phase 7H controller is the base commit of the publication history on `main`. Its legacy sources are separate from the advisor entry point and remain available for the original regression tests.

```sh
python3 -B -m unittest discover
node test_advisor_ui.cjs
node test_web_dashboard.cjs
```

## Historical phase notes

- [Dashboard setup](DASHBOARD.md) and [Phase 5 switching simulations](PHASE5.md)
- [Phase 6 controller](PHASE6.md) and [Phase 6B public RPC and valuation limits](PHASE6B.md)
- [Phase 7A hardware audit](PHASE7A.md), [7B Avalon simulation](PHASE7B.md), [7D multi-algorithm simulation](PHASE7D.md), [7E Scrypt and KawPoW](PHASE7E.md), and [7G firmware onboarding](PHASE7G.md)
- [Phase 8B wrapped-market research and native-QI valuation limits](PHASE8B.md)

The phase notes record historical observations and test results. The example hosts, SSH aliases, paths and documentation IPs are placeholders. For a separately authorized hardware check, supply your own approved targets. Some discovery commands require private IPv4 addresses.
