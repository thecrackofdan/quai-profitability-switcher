# Quai Profitability Switcher

> **Experimental research software.** The Phase 7H controller compares QUAI and QI mining rewards through provisional shadow evaluation. Its local dashboard listens on loopback and supports hardware monitoring and dry-run review. Switching and rollback are exercised in simulation. Production hardware control and automatic switching are disabled.

Automatic pricing combines an external QUAI market price with a protocol-implied QI conversion rate. Independent native-QI valuation and realized payout economics remain unverified.

## Install and run

The controller uses the Python standard library. The fixture suites were tested on Linux with Python 3.13.5 and Node.js 20.19.2. Node.js is only required for the JavaScript regression tests. The local CLI reads a configured Quai RPC and, where applicable, Stratum statistics. Automatic pricing uses CoinGecko for QUAI. The dashboard also offers the public Cyprus-1 Quai RPC.

```bash
cd /path/to/quai-profitability-switcher
python3 --version
python3 -B -m unittest discover
node test_web_dashboard.cjs
```

Live comparisons and shadow polls default to automatic pricing. Shadow mode also needs the current payout asset reported by the operator.

```bash
# Compare live reward slots without writing a database or snapshot.
python3 -B compare.py --live --rpc-port 9200

# Inspect automatic prices and their provenance.
python3 -B -m market_prices --live --rpc-port 9200

# Evaluate one live poll with an isolated SQLite history.
python3 -B shadow.py --once --db /tmp/quai-shadow-check.sqlite3 --current QUAI

# Evaluate immediately and then every 60 seconds. Stop with Ctrl-C.
python3 -B shadow.py --current QUAI
```

For an explicit manual override, supply both per-coin prices, a common quote currency, and the actual observation time in timezone-qualified ISO 8601. Manual prices stay fixed and expire. Offline snapshot comparisons require a manual pair. Partial overrides produce HOLD.

```bash
python3 -B compare.py --snapshot data/latest.json \
  --quai-price "$QUAI_PRICE" --qi-price "$QI_PRICE" \
  --quote "$QUOTE" --price-observed-at "$PRICE_OBSERVED_AT"
```

Decisions appear as one JSON object per line on stdout. Pass an inventory pseudonym or another stable operator label as `--device` to isolate the cooldown and streak. Device observations are appended to `profitability_observations` and device state is stored in `device_profitability_state`. Shared evaluations continue to append to the existing observation history. Pass the same device label to `--record-switch` to record a manually confirmed payout change in that context. The default database is `data/controller.sqlite3` relative to the project. Use one evaluator process per database and payout context. Each committed poll appends a row to `observations` and updates `controller_state` in the same SQLite transaction. History grows by one row per poll. Legacy history and cooldown are retained. The first healthy evaluation of a legacy database starts a fresh candidate streak under the configured policy.

`persistent.py` accepts the same options and defaults to one poll. In one-shot mode exit status 0 means the decision was persisted, including a HOLD caused by unavailable telemetry. Exit status 1 means persistence failed. Watch the JSON `action`, `reason`, and `persisted` fields together.

### Configuration

| Option | Default | Effect |
| --- | --- | --- |
| `--current QUAI\|QI` | Required | Operator-reported payout asset for this evaluation context |
| `--quai-price`, `--qi-price` | Unset | Positive finite decimals per coin. Missing, malformed, zero, negative, or out-of-range values produce HOLD. |
| `--quote`, `--price-observed-at` | USD for automatic pricing | Select the common currency. A manual pair requires an explicit currency and its actual observation time. |
| `--market-provider` | `coingecko` | Choose `none` to disable external pricing. A complete manual pair bypasses the market API. |
| `--market-max-age`, `--market-refresh` | 300 s, 60 s | Limit CoinGecko source age and request frequency. Refresh must be at least 30 seconds. |
| `--price-source`, `--price-max-age` | `operator`, 1,800 s | Source label and maximum age of the paired market observation |
| `--algorithm`, `--device` | Shared | Select a workshare difficulty and optionally an independent device decision context. Device evaluation requires an algorithm. |
| `--rpc-port` | 9200 | Quai JSON-RPC on 127.0.0.1 |
| `--stats-port` | 3336 | Stratum HTTP statistics on 127.0.0.1 |
| `--interval` | 60 s | Delay between scheduled poll starts. Overruns skip elapsed slots and break the streak. |
| `--max-age` | 180 s | Maximum age of the snapshot and its chain head. Future times cause HOLD. |
| `--max-poll-gap` | 1.5 × interval | A larger gap starts a new streak, including after an outage or restart. |
| `--threshold` | 7.5% | Minimum advantage over the lower-valued slot |
| `--sustain-seconds` | 900 s | Minimum elapsed time in the qualifying streak |
| `--min-polls` | 5 | Minimum consecutive qualifying polls. At 60 s, the default duration also requires a 16th poll at 15 minutes. |
| `--cooldown-seconds` | 1,800 s | Delay after an operator-recorded payout change |
| `--db` | `data/controller.sqlite3` | SQLite state and decision history |
| `--snapshot-output` | Unset | Optionally publish the most recent collected snapshot by atomic replacement |

The evaluator reads Stratum's HTTP statistics endpoint. The configured algorithm-specific mining ports are outside the shadow evaluator’s polling path. Collector HTTP connections have a five-second socket timeout, a one MiB JSON response limit, and redirects and proxies disabled. The collector checks the mining data against the latest canonical work-object header and uses that header’s timestamp. A concurrent block change is retried once.

Run `python3 -B compare.py --live` with the same market arguments for a one-shot RPC comparison without writing files. `compare.py --snapshot PATH` reads a canonical network snapshot instead. Legacy captures without the head header lack the evidence for this comparison. Run `python3 -B collect.py` only when you want to refresh the default `data/latest.json` explicitly.

### Decisions and cooldown

- **HOLD** covers missing or invalid inputs, telemetry or database failures, replayed snapshots, stalled or regressing heights, ties, the current asset already leading, advantage below threshold, an active cooldown, and a streak still building. The log includes the specific reason, the qualifying poll count, and the policy values. A fresh canonical rollback establishes a new baseline and clears the qualifying streak.
- **RECOMMEND** means that a different reward slot leads by at least the configured threshold and has met both streak requirements, with no active cooldown. A lead that remains eligible can generate a recommendation each poll. Each new history row includes the action, reason, and `provisional=1`. The migration leaves legacy rows intact with a NULL flag. JSON output adds the model, the provisional flag, prices, and telemetry context.
- The streak restarts after failed or missed polls or changes in manual prices, price source, quote currency, current asset, model, or policy. Updated automatic values can continue a streak while every poll qualifies. A price that contradicts a previously evaluated source timestamp causes HOLD. The evaluator checks a direct parent for adjacent heights or uses a canonical lookup at the previous evaluated height. An observed reorganization causes HOLD and establishes a fresh baseline. Cooldown survives these resets and process restarts. The qualifying streak may build during cooldown.

If an operator independently completes and verifies a payout change, stop the shadow loop, record the report, and restart it with the new `--current` and the same database. The recording command timestamps the report at invocation and updates local SQLite state only.

```bash
python3 -B shadow.py --record-switch --current QI
python3 -B shadow.py --current QI --quai-price "$QUAI_PRICE" --qi-price "$QI_PRICE" \
  --quote "$QUOTE" --price-observed-at "$PRICE_OBSERVED_AT"
```

## What remains before automatic switching could be evaluated

The RPC exposes an estimated QUAI slot including average fees and, after the applicable fork, a separate hash-proportional QI workshare base. The comparison converts base units using 10^18 per QUAI and 10^3 per QI, applies prices in the selected quote currency, and reports the percentage premium over the lower slot value.

Validate realized, matured earnings over representative windows for each of KawPoW, Scrypt, and SHA-256 and for each payout asset. Reconcile accepted and included shares with actual payouts, and measure rejections, variance, fees, power cost, downtime, and the cost of changing payout. Establish a trustworthy source for price freshness and payout verification before evaluating any control design. The local Stratum worker count supplies context and cannot establish those earnings or verify the configured payout asset.

The automated suite uses synthetic telemetry, temporary databases, and subprocesses. It covers process restarts, legacy state, cooldown expiry, stale and replayed data, malformed inputs, missed polls, HTTP response handling, and atomic SQLite rollback.

## Miner inventory and payout evidence

Each shadow poll also makes a read-only GET to `http://127.0.0.1:3336/api/pool/workers` using the configured `--stats-port`. Worker collection runs even when the Quai RPC poll fails. The decision log includes the inventory poll status and, for a successful sample, counts of connected Stratum rows by authorized ledger. Worker telemetry does not alter the reward-slot policy. The worker GET shares the shadow loop’s polling slot, so an overrun still follows the missed-poll rule.

```bash
# Print the cached inventory after running a shadow poll.
python3 -B -m inventory status

# Inspect a separate database with custom freshness limits in seconds.
python3 -B -m inventory status --db /tmp/quai-shadow-check.sqlite3 \
  --max-age 180 --share-age 300
```

The status command opens SQLite in read-only mode, makes no network requests, and does not create a missing database. It reports the time of the last attempted and last successful sample. A failed sample leaves the last successful worker records intact. When status is unavailable, malformed, duplicate, or stale, the displayed records are historical. The age defaults are 180 seconds for inventory data and 300 seconds for share activity. SQLite stores the latest observation for every distinct worker key, plus a sample-status record, in two additive tables. Existing evaluator tables and snapshot files need no changes to use this inventory.

- **Identity and connection.** The key is the exact Stratum worker name and algorithm plus the canonical address bytes. The Go identifiers are `sha256`, `scrypt`, and `kawpow`. A worker missing from a successful sample is marked `missing`; `disconnected` means a row explicitly reported `isConnected: false`. The current go-quai endpoint filters out disconnected workers, so disappearance is the usual signal. After reconnecting, a Go worker row may remain absent until its next share submission. Rows retain their first- and last-seen times, and an observed return to connected state or a changed connection timestamp increments the reconnect count.
- **Duplicates and changes.** Duplicate keys invalidate a sample instead of selecting one of the conflicting rows. Different keys that reuse a name are flagged as ambiguous. A new or reappearing key related to an absent prior key last seen within 180 seconds can receive a possible address, algorithm, or name change flag. Correlation uses the name or the address and algorithm. Empty and `default` names are weak identifiers and are excluded from name-based change inference. These flags indicate candidates for investigation. go-quai aggregates sessions internally, so two physical devices behind the same worker key may be indistinguishable.
- **Activity.** Rows expose reported hashrate in hashes per second, valid/stale/invalid share counters, and the last-share time. The Go zero timestamp means no share has been reported. A connected worker starts with a grace period from its connection time. Later, share activity becomes stale when neither the connection nor the last submission is recent enough. go-quai updates the last-share timestamp on submission, including rejected or stale shares. Recent activity alone cannot establish valid work or realized payout.
- **Payout evidence.** `stratum_authorized_address` and `stratum_authorized_ledger` describe the address the local Stratum API reported. In local go-quai, `common/address.go` and `common/internal_address.go` define the ledger using the high bit of the second byte, with 0 for QUAI and 1 for QI. The first byte encodes location. The inventory accepts exactly 20 hexadecimal bytes with an optional `0x` prefix, canonicalizes case, and rejects zone zero-address sentinels, truncation, and malformed or ambiguous samples. Classification identifies the ledger of those bytes. It does not check address ownership or checksum, confirm that payouts were received, or verify the ASIC configuration. All ASIC verification fields remain `unverified`.

The worker payload shape and connection filtering come from local go-quai `stratum/api.go` (`handlePoolWorkers`) and `stratum/stats.go` (`WorkerStats`, `GetConnectedWorkers`). The Stratum inventory collector never connects to a miner or requests credentials. Before considering any automatic switching, independently map stable hardware identities to their active payout settings using a trusted read-only source, and reconcile included work and realized earnings by algorithm and payout asset.

## ElphaPex DG Home 1 verification

The optional DG Home 1 command compares miner-reported pool settings against cached Stratum observations. It runs independently of the shadow loop. The firmware-specific transport uses two HTTP GETs on explicitly configured IPs. It exposes no listening service and performs no subnet scan.

Direct device captures for stock `DG-Home1_V1.0.5` show the shipped pool and statistics readers, including their JSON fields and device timestamps. The capture report describes HTTP Basic authentication, while the Elphapex client source implements HTTP Digest. Configure a supported scheme explicitly according to the challenge on the installed firmware. The adapter starts without credentials and only answers a matching challenge when authentication is configured. A schema, firmware, timestamp, or authentication failure remains unverified. [Device captures and protocol notes](https://github.com/UpstreamData/pyasic/issues/428) [Elphapex client source](https://raw.githubusercontent.com/UpstreamData/pyasic/master/pyasic/web/elphapex.py) [ElphaPex firmware catalog](https://www.elphapex.com/support/download?type=Firmware)

Create a JSON file with one entry per device. Replace the example IP and pool target with the actual management IP and the exact local Stratum URL that the ASIC is expected to report.

```json
[
  {
    "address": "192.0.2.10",
    "algorithm": "scrypt",
    "pool": "stratum+tcp://mining-host.example:3334"
  },
  {
    "address": "192.0.2.11",
    "algorithm": "scrypt",
    "pool": "stratum+tcp://mining-host.example:3334",
    "scheme": "https",
    "auth": "digest",
    "user_env": "DG1_SECOND_USER",
    "password_env": "DG1_SECOND_PASSWORD"
  }
]
```

Management defaults to HTTP without authentication. Set `scheme` to `https` only if the device offers HTTPS with a certificate trusted by the system and valid for its configured IP. Basic and Digest credentials are read from the environment variables named in the JSON. Supply secrets through the environment of the verification process. Use Basic over cleartext HTTP only on a trusted management network since it exposes credentials to network observers. The client disables proxies and redirects. The command stores selected telemetry fields and fixed diagnostic messages, with no raw response bodies, authentication values, or credential-bearing pool URLs.

```bash
python3 -B -m inventory status
python3 -B -m dg1 --config /path/to/devices.json
```

Run against the same `--db` used by the shadow poller. The Stratum inventory must have a current successful sample, and the matching worker must be connected with recent share activity. ASIC timestamps are checked against the host clock. The defaults are 180 seconds for `--max-age` and 300 seconds for `--share-age`. Synchronize the clocks and inspect read-only pool/status pages if the adapter reports stale or unavailable information.

| Result | Meaning |
| --- | --- |
| `verified` | One reported live pool matches the expected scheme, host, and port. Its worker name, canonical payout address, and configured algorithm agree with one eligible Stratum row. |
| `mismatch` | The device reports a different live pool target, or a unique live Stratum worker of that name reports a different algorithm or payout address. |
| `unavailable` | Required data is missing, stale, malformed, denied, disconnected, or from a firmware outside the documented version. |
| `ambiguous` | Several pools are reported live, Stratum provides conflicting identities, or multiple configured devices claim the same worker tuple. |

The adapter reports all sanitized configured pools from device telemetry, live pool status, and the five-second hashrate when available. It recognizes `address` and `address.worker` usernames, with portable alphanumeric, underscore, or hyphen worker names. Shared wallets can verify independently with distinct worker names. A `verified` result applies to the two observations at that point in time. It does not prove which physical device submitted a share if several devices can present the same Stratum identity, and it does not establish realized payouts.

Each invocation appends one row per configured device to `dg1_observations`. Existing inventory and controller history are preserved. Exit status is 0 when all devices verify, 2 when any device is unverified, and 1 when the command cannot complete. The adapter does not change the profitability policy or enable automatic switching.

### Diagnose firmware, authentication, and pool-status failures

Run the diagnostic from a host that can reach the ASIC management network. Supply literal IPs individually. The command only reads the documented pool and statistics GETs. It opens no database and writes no files.

```bash
cd /path/to/quai-profitability-switcher
python3 -B -m dg1_diagnostic --ip 192.0.2.10 --ip 192.0.2.11
```

For an ASIC with HTTPS management, use `--https` on an IP-only invocation. If either endpoint returns an authentication challenge, reuse the same device config and environment references as verification. The diagnostic attempts a retry only when a device offers the configured scheme. For a mixed challenge, the Python Digest handler requires Digest to appear first. The report keeps the initial HTTP status and advertised schemes.

```bash
python3 -B -m dg1_diagnostic --config /path/to/devices.json
```

Reports include HTTP status, advertised authentication scheme names, recognized model and firmware identifier formats, public JSON field names, and pool-status labels. Authentication parameters, raw bodies, serial values, pool URLs, usernames, payout addresses, and arbitrary strings are omitted. Unknown JSON keys are counted. A status shown as `[redacted]` is outside the diagnostic vocabulary, which is broader than the verifier's allowlist. When sharing a diagnostic report, use the command's JSON output directly instead of a raw HTTP response.

The verifier checks response success, model, exact firmware, and timestamp before checking pool rows. `Unrecognized ASIC pool status` means a row had a missing or unsupported status after the response passed those checks. `ASIC model or firmware differs from the documented interface` means at least one required identifier was missing or differed, and pool rows were not evaluated. A release listed in the firmware catalog establishes the release's existence. Adding support also requires confirming its endpoint schema and the meaning of any new pool-status labels. Unknown firmware and statuses still fail closed, and recognized responses must pass the existing freshness and ambiguity checks.

## Portable hardware discovery

Use Python 3.13. There are no Python package dependencies. On Linux, install `iproute2` to list private IPv4 subnets. Run the CLI on a host that can reach your ASIC management network. The Quai node, Stratum API, and miners can run on separate hosts.

The hardware database defaults to `$XDG_STATE_HOME/quai-switcher/hardware.sqlite3` or `~/.local/state/quai-switcher/hardware.sqlite3`. Use `--db` before the command to select a different database. Each operator can keep their own node configuration and state. Distribute the Python source and this guide. Keep local device manifests, node manifests, and telemetry databases out of distribution bundles.

### Select targets

```bash
# List private IPv4 subnets on active local interfaces. This sends no probes.
python3 -B -m miner_discovery subnets

# Approve exactly one address and one adapter.
python3 -B -m miner_discovery discover --ip 192.168.50.20 --adapter axeos

# Approve a small private range and the two named adapters.
python3 -B -m miner_discovery discover --range 192.168.50.0/27 --adapter dg1 --adapter avalon

# Register an IP without contacting the host.
python3 -B -m miner_discovery add --ip 192.168.50.30 --adapter gpu

# View local device records.
python3 -B -m miner_discovery inventory
```

The IPs are examples. Only supply addresses or ranges you are authorized to inspect. A discovery run requires at least one `--ip` or `--range`. Range scans are limited to RFC 1918 IPv4 space and 64 unique targets per run. Suggested ranges that exceed the limit must be narrowed explicitly. Manual targets must be literal unicast IPs. Discovery defaults to 8 concurrent addresses, with an upper limit of 16, and a 1.5-second wall-time budget per adapter per address. `--timeout` accepts 0.1 to 5 seconds. Within an address, adapters run sequentially. Requests use fixed read-only methods, no redirects or proxies, and no authentication or credential guessing. A protected HTTP endpoint reports `authentication_required`. The candidate stage uses cached Linux neighbor evidence to prioritize addresses. It still probes approved addresses with no neighbor entry, including routed addresses. It never requires ICMP. `candidates --ssh-candidates` and `discover --ssh-candidates` additionally read the SSH greeting on TCP 22. Only the operator can promote one of those hints to an SSH registration. No active ARP sweep is sent. To include an address at the boundary of an approved CIDR, specify it separately with `--ip`.

### Hardware support

| Adapter | Evidence and scope |
| --- | --- |
| `dg1` | DG Home 1 identification via documented HTTP pool or statistics GET. The existing firmware and freshness checks apply to live pool verification, currently stock `DG-Home1_V1.0.5`. Firmware V1.0.4 and V1.0.5 can both identify. Identity can follow the device serial when present. For protected or HTTPS DG1 endpoints, use the separate `dg1` command with explicit authentication. |
| `axeos` | Bitaxe-compatible AxeOS identification via HTTP system-info GET. Reports device board/chip, firmware and SHA-256 algorithm. Uses the reported MAC for continuity when present. Reads supported primary pool configuration and can compare it with Stratum. Active pool verification remains unavailable. |
| `avalon` | Reads Canaan’s TCP `version` command on port 4028. Recognizes Avalon Q, Mini3, Nano3s, and the documented AvalonMiner 10xx family response, reports firmware and SHA-256, and uses controller DNA for continuity. Opt-in pool reads support Avalon Q firmware `25052801_14a19a2`. Other Avalon models and firmware remain identification-only. |
| `gpu` | Manual registration or approved Linux NVIDIA inspection. Optional process association supports `quai-kawpow-miner`. Other vendors and miner software have no payout-verification adapter. |

The adapter interface is `Adapter.identify(address, transport)` in `hardware_adapters.py`. Implementations return normalized evidence, use documented reads, and declare capabilities. The common discovery layer owns target approval, deadlines, correlation, and persistence. Protocol and response-shape references are the [DG Home 1 device captures](https://github.com/UpstreamData/pyasic/issues/428), [AxeOS API schema](https://github.com/bitaxeorg/ESP-Miner/blob/master/main/http_server/openapi.yaml), and [Canaan Avalon Q](https://www.canaan.io/resource/api/avalon-q-commands), [Mini3](https://www.canaan.io/resource/api/avalon-mini-3), and [Nano3s](https://www.canaan.io/resource/api/avalon-nano-3s) command references.

### Select a node for Stratum correlation

Create a JSON file with named profiles. Each profile names the worker API from the inventory's supported go-quai Stratum implementation, a dedicated cache database, and the pool host and algorithm ports miners are configured to use. The host and ports below are examples. Copy additional named profiles as needed. A relative database path resolves next to the JSON file.

```json
{
  "home": {
    "workers_url": "http://192.168.50.8:8336/api/pool/workers",
    "inventory_db": "home-stratum.sqlite3",
    "stratum_host": "quai-pool.home.arpa",
    "algorithm_ports": {"scrypt": 7777, "sha256": 7788, "kawpow": 7799}
  },
  "workshop": {
    "workers_url": "https://workshop-api.example/api/pool/workers",
    "inventory_db": "workshop-stratum.sqlite3",
    "stratum_host": "workshop-pool.example",
    "algorithm_ports": {"scrypt": 9876}
  }
}
```

```bash
python3 -B -m miner_discovery --config nodes.json --node home refresh-stratum
python3 -B -m miner_discovery --config nodes.json --node home discover \
  --ip 192.168.50.20 --adapter dg1
```

`refresh-stratum` makes one explicit GET to the selected endpoint. Discovery reads the resulting cache when a node is selected. If the existing shadow evaluator already maintains the selected node’s cache, use that database path and omit `refresh-stratum`. Use one cache writer per node. Keep existing stats listeners private. Reach remote endpoints over a trusted private network, tunnel, or configured HTTPS endpoint. The existing profitability evaluator retains its own configuration and policy.

A fresh independent pool observation is compared to the selected node’s pool destination and a recent Stratum algorithm, worker name, and authorized payout address. A worker name alone never establishes hardware identity. Duplicate hardware identifiers or conflicting payout claims found in one discovery run are ambiguous. Run suspect devices together to detect simultaneous duplicates. A stable device-reported identifier is recorded as a database-scoped pseudonym, so the same device can move to a new IP across runs. An address-only or operator-registered record cannot prove continuity across IP changes. An older device at a reused address is shown as superseded.

Discovery persists sanitized observations and historical decisions for auditing. The hardware inventory lists the verification result at observation time and requires fresh discovery for a current verification. It stores no raw serials, MACs, payout usernames, passwords, tokens, or device response bodies. Existing worker and profitability history sits in its original tables. Even a verified device-to-Stratum match does not establish realized earnings. All profitability results remain provisional and there is no automatic switching.


### Phase 3 compatibility and diagnostics

- **AxeOS.** The older v2.4.2 handler emits no `axeOSVersion`. The adapter accepts that version only when its ASIC, board, station MAC, ASIC count, uptime, and firmware partition fields match the documented legacy structure. Newer replies require a recognized firmware and device fingerprint. When the UI version is missing or unreadable, the documented ASIC information endpoint must independently corroborate the chip and board evidence. [ESP-Miner v2.4.2 source](https://github.com/bitaxeorg/ESP-Miner/blob/v2.4.2/main/http_server/http_server.c) [Current AxeOS schema](https://github.com/bitaxeorg/ESP-Miner/blob/master/main/http_server/openapi.yaml)
- **Avalon.** The adapter handles the documented plaintext and JSON version replies. Use `--avalon-json` to send the fixed JSON read queries and `--avalon-port` if the documented management listener is configured on another port. A refusal, timeout, permission denial, and unrecognized reply have separate diagnostic codes. Models need the Canaan product, model, and version fingerprint to identify. [Canaan A10 API manual](https://github.com/Canaan-Creative/avalon10-docs/blob/master/Universal%20API/Avalon%20A10%20API%20manual-EN.md) [Canaan CGMiner API](https://github.com/Canaan-Creative/cgminer/blob/master/API-README)
- **DG Home 1.** Hardware identification can succeed independently of pool verification. The pool GET must match the documented firmware response, pass the timestamp and pool-status checks, and report exactly one usable live payout identity. A successful node refresh with multiple QUAI workers establishes inventory availability on that node. It cannot resolve an unsupported DG1 firmware schema, unknown pool status, missing payout identity, or a worker mismatch. The discovery result now reports the specific device-evidence gate instead of a generic missing-evidence explanation.

### Linux GPU hosts

Run hardware-only inspection locally or register exactly one remote target and explicitly select it in a later inspection:

```bash
python3 -B -m miner_discovery inspect-gpu --local

python3 -B -m miner_discovery register-ssh \
  --name gpu-rig --ip 192.168.50.30 --user "$GPU_SSH_USER"

python3 -B -m miner_discovery --config nodes.json --node home \
  inspect-gpu --ssh gpu-rig --processes
```

Use the SSH username that already has permission to inspect the miner process. Ensure the target host key is already verified and present in OpenSSH's known hosts. The inspector skips SSH configuration files, uses existing default keys or the agent, requires strict host-key validation, disables password prompts and forwarding, and starts only fixed read-only commands. Pass `--identity-file` or `--known-hosts` explicitly for non-default files. An explicit known-hosts file is the sole trust file for that invocation. An empty or unknown SSH registration fails before any inspection. Only one SSH target is inspected per run. `--timeout` covers all inspection subprocesses together, with SQLite persistence subject to its separate lock timeout. No packages or helpers are installed on the target.

- **Hardware identity.** `nvidia-smi` queries NVIDIA GPU UUID, model, PCI IDs and driver. Every GPU has a distinct record. Its UUID is used only in memory and as input to HMAC-SHA256 with a random key stored in the local hardware database. Keep the database and key together for continuity after a restore. Independently initialized databases produce different pseudonyms. A database reader with the key can test a known identifier against its pseudonym. The same scheme covers ASIC serials, MACs, and controller DNA. IP-backed records are provisional identification. If NVIDIA inspection is unavailable and `lspci` is installed, the inspector reports unsupported PCI graphics vendor IDs. Mixed-vendor inventories, AMD/Intel inspection, and NVIDIA MIG process attribution are outside this adapter's coverage.
- **Process association.** `--processes` makes a separate NVIDIA compute query and associates a supported executable with a GPU UUID and PID. Only a unique `quai-kawpow-miner` candidate has its fixed Linux `/proc` files inspected. The executable and process start time are checked, followed by a second NVIDIA association query. Other applications remain unsupported. The process is never invoked. Miner software version is not inferred from its executable name.
- **Pool evidence.** For a supported miner started with one explicit pool and payout username, the inspector compares the configured algorithm, destination, canonical payout address, and worker with recent connected Stratum data. It requires a process-owned established TCP connection to the exact literal IP and port for a `verified` agreement. With a DNS destination or an inaccessible socket table, it can report a configured identity match. `--qkm-service-config` additionally authorizes one read of the documented service TOML at `/etc/quai-kawpow-miner/miner.toml`, only when that exact path appears in the supported process arguments. The file gives configured-only evidence because it can change after process launch. Custom config paths, failover pools, and conflicting per-GPU worker claims are left unverified. No token file is read. [NVIDIA query documentation](https://docs.nvidia.com/deploy/nvidia-smi/index.html) [quai-kawpow-miner options and service layout](https://github.com/mpoletiek/quai-kawpow-miner#command-reference)

A verified comparison is agreement between fresh independent device and Stratum observations. The worker API does not bind that record to an authenticated TCP session or attribute individual shares to a physical GPU. A worker shared by multiple GPUs cannot independently verify each card. Neither configuration agreement nor a verified comparison establishes payouts or realized mining earnings.


### Phase 3B ASIC pool verification

Run these examples with your own literal management IPs, named node profile, and existing worker endpoint configuration. Refresh the Stratum cache immediately before testing it against device evidence.

```bash
python3 -B -m axeos_diagnostic --ip 192.0.2.10
python3 -B -m miner_discovery --config nodes.json --node home refresh-stratum
python3 -B -m miner_discovery --config nodes.json --node home discover --ip 192.0.2.10 --adapter axeos
python3 -B -m miner_discovery --config nodes.json --node home discover --ip 192.0.2.11 --adapter dg1
python3 -B -m miner_discovery --config nodes.json --node home discover --ip 192.0.2.12 \
  --adapter avalon --avalon-pools --timeout 5
```

- **AxeOS.** The diagnostic reports each GET's HTTP status, a permitted field/type outline, public firmware identifiers, and rejection codes. It writes no files. It excludes device MAC values, endpoints, usernames, passwords, and arbitrary JSON keys and values. The adapter supports the documented v2.4.2 response and current responses, including upstream prerelease and Git-describe version spellings such as `v2.13.0b1-28-gdee4339-dirty`. Git-describe builds and dirty tags require a valid unicast MAC in addition to the recognized ASIC and board fields. Commit counts are canonical decimal numbers of up to six digits, abbreviated hashes contain 7–12 lowercase hexadecimal characters, and `-dirty` may appear once at the end. When the UI version is unavailable, a valid MAC and corroborating `/api/system/asic` response are required. AxeOS supplies the bare primary host and an explicit port as separate fields. Documented TLS flags `0`, `1`, and `2` mean plain TCP, TLS, and TLS with certificate verification configured on the miner. The adapter also accepts boolean TLS flags. Missing, malformed, or unsupported flags fail closed, with the documented plaintext exception for the corroborated v2.4.2 schema. The diagnostic reports the configured TLS mode without implying a successful TLS handshake. A recognizable primary Stratum v1 configuration can agree with the node cache while its active state remains unavailable. A reported fallback selection never replaces the primary fields or establishes live pool evidence. [AxeOS API schema](https://github.com/bitaxeorg/ESP-Miner/blob/master/main/http_server/openapi.yaml) [ESP-Miner v2.4.2 source](https://github.com/bitaxeorg/ESP-Miner/blob/v2.4.2/main/http_server/http_server.c)
- **DG Home 1.** Completely empty rows with both URL and username equal to empty strings cannot supply a connection or payout identity. The V1.0.5 verifier excludes those rows from pool selection after checking their indices and rejecting malformed or contradictory active labels. Populated rows still require known statuses. V1.0.4 identifies, but its pool verification is unsupported until the clock and active-state semantics are independently confirmed. The `dg1_diagnostic` output includes timestamp shape and bounded relative age, so repeated samples can be shared without sending raw responses. [V1.0.5 device captures](https://github.com/UpstreamData/pyasic/issues/428)
- **Avalon Q.** `--avalon-pools` is opt-in and requires explicit `--ip` targets. After identifying Q firmware `25052801_14a19a2`, the adapter uses Canaan’s read-only `pools` command. It requires complete framing, a matching row count, and a fresh `STATUS.When`. An active candidate must uniquely report `Has Stratum=true`, `Stratum Active=true`, and `Status=Alive`. The runtime Stratum host must agree with the configured URL, which supplies the configured port and transport. The adapter rechecks the controller identity before using active evidence. Pool priority alone is unused. Raw pool replies can contain credentials and are never printed or saved. [Canaan Avalon Q commands](https://www.canaan.io/resource/api/avalon-q-commands) [Canaan CGMiner response fields](https://github.com/Canaan-Creative/cgminer/blob/master/api.c)

Discovery reports hardware identification, configured evidence, actively observed pool state, and Stratum agreement separately. A verified result requires a stable identifier and a unique active candidate whose configured destination, algorithm, worker identity, and canonical payout address agree with recent Stratum observations. Competing device claims within one run remain ambiguous, including when one claim is configured-only. Cached inventory preserves these states at observation time. A verified result does not prove which session submitted a particular share or establish realized earnings. The GPU and profitability policies retain their existing behavior.


## Polaris consensus reward comparison

The engine prices **one equally qualifying, included base reward slot** under the two payout choices. It does not estimate how many shares a miner will get included per hour. The values are gross amounts before the settlement adjustments described below. The data model reports the base amounts separately from price multiplication and marks policy results provisional.

### Exact source mapping

All source references below refer to the local Polaris go-quai tree used for Phase 4. Fork conditions use the header’s **prime terminus** height except where stated.

| Quantity | Consensus rule and source |
| --- | --- |
| Reward difficulty | After the SHA-equivalent fork, let `B = 2^32`, `S = 9B`, `C = min(shaCount + scryptCount, S − B)`, and `D0 = max(floor(shaDifficulty / 167000), 750000000000)`. The shared effective payout difficulty is `D = floor(D0 × S / (S − C))`. Counts are fixed-point averages. Before that fork, the combined-share adjustment starts from the supplied header difficulty. See `consensus/misc/rewards.go`, `KawPowEquivalentDifficulty`, `ShaAnchoredEquivalentDifficulty`, and `ForkAwareKawPowEquivalentDifficulty`, around lines 249–297. Constants are in `params/protocol_params.go`. |
| QUAI block base | `CalculateQuaiReward` computes `trunc(K × (L(D) − L(300000000000)) / 2^64)` under current fork rules, with a zero result replaced by one it. `L` is the fixed-point binary log in `common/big.go:92` (`MantBits=64`). `K` is the prime terminus exchange-rate parameter in its. This is logarithmic at fixed `K`; the fee-inclusive slot has extra terms and integer truncation. See `consensus/misc/rewards.go:218` and `internal/quaiapi/quai_api.go:GetMiningInfo`. |
| QI block base | `CalculateQiReward` computes `max(1, floor(D / OneOverKqi(zoneHeight)))` in qits. At fixed zone height it is linear before truncation. `OneOverKqi` uses an 8-billion-qit denominator base after zone block 1,220,000, previously 26 million. The protocol scales that denominator by a piecewise-linear doubling schedule with period `floor(365 × (86400/5) × 269/100)` zone blocks and caps it at four times the base. See `consensus/misc/rewards.go:236` and `params/protocol_params.go:434`. |
| Base slots | From prime terminus 2,237,000, QUAI pays `floor((QUAI base + 2 × AvgTxFees) / 9)` its and QI pays `floor(QI base / 9)` qits. `AvgTxFees` is the lagged EMA of half the capped fee signal. QI receives no part of that fee pool. Earlier payouts converted the adjusted QUAI share to QI, and this comparison declines that regime. See `consensus/misc/rewards.go:26,34,71`, `core/state_processor.go:1091–1108,1201–1289`, and `internal/quaiapi/quai_api.go:2325,2458–2471`. |
| Work qualification | `GetMiningInfo` reports `shaDifficulty` and `scryptDifficulty` from the respective share difficulty/count fields. `kawpowDifficulty` is `core.CalculateKawpowShareDiff`, including its share-target, zone header, and Ravencoin policy adjustments. `stratum/server.go:2158` uses the matching SHA or Scrypt difficulty for protocol workshare targets, and the KawPoW path uses its computed difficulty. Pool vardiff and donor block targets are separate. The evaluator reports these qualification difficulties separately from the zone header and payout difficulty. See `core/headerchain.go:252`, `internal/quaiapi/quai_api.go:2360`, and `stratum/server.go` workshare submission and target selection. |

The canonical header and mining info must have the same zone height and work-object hash. The node’s `workshareReward` and `qiWorkshareReward` are authoritative for the post-fork **base slot**. The engine cross-checks the QUAI fee pool arithmetic. If the header exposes v2 SHA/Scrypt counters, it derives the effective payout difficulty and cross-checks the QI slot using the consensus floor and schedule. A node that omits the counters can still supply authoritative slots. Effective payout difficulty is then displayed as unavailable. The engine does not reproduce the fixed-point QUAI logarithm from approximate arithmetic.

At settlement, `core/state_processor.go:1132–1290` collects the target-height block itself and qualifying included workshares into the payout loop. For SHA/Scrypt it can multiply the base by the enclosing block’s `Count / (Count − Uncled)`, with the protocol’s minimum-valid-count clamp. For auxiliary PoW it can reduce the result by a liveness factor from 100% down to 70%. It applies a separate 70% factor to the no-aux-PoW path. Each integer division truncates and total zero becomes one base unit. The settlement exchange rate comes from that block’s prime terminus. Reward-lockup multipliers and conversion to Qi denominations occur later. See `core/headerchain.go:499`, `params/protocol_params.go:345,530`, and `core/state_processor.go:556–600,674–676`. The common multipliers explain why the **base comparison** is shared across algorithms. Exact realized ratios may still differ because of integer rounding, liveness, inclusion, denomination and lock timing. The future settlement block is unavailable at the current head, so the controller leaves those effects unestimated.

### Reading the result

1. Convert its to QUAI by dividing by `10^18` and qits to QI by dividing by `10^3`.
2. Multiply each per-slot amount by its per-coin price in the common quote currency. No hashrate multiplication is required for this same-work comparison.
3. The break-even **QI price divided by QUAI price** is `QUAI reward / QI reward`. Above that ratio, QI leads. Below it, QUAI leads. At equality, HOLD. Products preserve input precision, and displayed ratios use 34 significant decimal digits. The reported percentage is rounded down to avoid clearing the switching threshold due to rounding.
4. The preferred asset is the gross slot leader. A shadow `RECOMMEND` also needs a different current asset, a 7.5% or larger advantage, 15 minutes of sustained advantage, five or more qualifying polls, and no 30-minute cooldown. Missing prices or canonical evidence cause HOLD. No recommendation changes hardware.

### Automatic pricing sources

- **QUAI market price.** The CoinGecko Demo [Simple Price API](https://docs.coingecko.com/demo/reference/simple-price) is queried over HTTPS for `quai-network`, the selected `vs_currencies`, `precision=full`, and `include_last_updated_at=true`. The UNIX `last_updated_at` is the QUAI source timestamp. Guest access is tried without a key. CoinGecko documents Demo authentication, so set `COINGECKO_DEMO_API_KEY` in the process environment if authentication is required. The key is sent only in the Demo auth header and stays out of reports and SQLite. The client uses TLS verification, disables environment proxies and redirects, and caps the response at 32 KiB. It observes HTTP 429 backoff and reuses a successful observation only within its original freshness window. Provider errors lead to HOLD.
- **QI protocol-implied price.** The local node's read-only `quai_qiToQuai` RPC takes 1,000 qits (one QI) and the same block hash used for the reward slots. The returned integer is in its (10^18 per QUAI). Dividing by 10^18 gives **QUAI per QI**. Multiplying that rate by the QUAI market price gives the common-currency `protocol_implied_price` of one QI. **QI per QUAI** is the reciprocal and is displayed for reference. The conversion timestamp is the pinned block timestamp, with freshness bounded by the chain-head age limit. The controller rechecks that the sampled block remains canonical and checks the quote against the same-head reward pool and QI reward. Missing, stale, or incompatible evidence causes HOLD.
- **Consensus references.** In the local Polaris tree, `internal/quaiapi/quai_api.go` function `QiToQuai` selects the pinned header and its prime terminus. In `consensus/misc/rewards.go`, `QiToQuai` divides the input qits times the QUAI conversion reward by the full QI reward, truncating to whole its. `CalculateQuaiConversionReward` includes the post-fork fee reward pool. The same full rewards underpin the expected base slots, so automatic valuation can be near parity and slot rounding can affect which asset leads. The gross protocol quote omits transaction fees, volume-dependent conversion slippage and settlement lockups. See `core/state_processor.go` and `internal/quaiapi/quai_api.go` for conversion settlement. The [QI supply dashboard](https://supply.qu.ai/dashboard/qi) is an operator reference. The controller fetches its rate from the local node.
- **Provider extensions.** `QuaiMarketProvider` and `ConversionProvider` provide independent price and protocol observations to `AutomaticPrices`. The existing `PriceProvider` supplies the resulting pair to the evaluator. Manual overrides require one common currency and paired source timestamp. The controller rejects mixed manual and automatic input.

A protocol-implied comparison reflects gross slot value at the node's conversion ratio. An independently observed QI market premium or discount requires a trustworthy paired market observation. Realized earnings still require validation.

Validation vectors in `test_profitability.py` were generated with the local Go reward functions using an offline `go run -mod=readonly` tool. The upstream `consensus/misc` and `internal/quaiapi` reward tests were also run. Automatic switching is disabled pending live telemetry checks and independent validation against realized payouts for each algorithm.

## Phase 5 hardware switching

[Phase 5 controller and operator guide](PHASE5.md) documents payout selection, the firmware capability matrix, read-only preflight, rollback and recovery. The experimental controller defaults to disabled and ships with production Apply unavailable.

## Local web dashboard

See the [dashboard installation and operator guide](DASHBOARD.md) for localhost startup, browser configuration, read-only discovery, policy migration, and Dry-run. The dashboard defaults to Disabled and has no production Apply operation.

## Phase 6 payout controller

See the [Phase 6 guide](PHASE6.md) for setup with or without a local node, exact payout detection, presets, the simulated automatic workflow, and the hardware and upstream compatibility matrix. Production Apply remains disabled.

## Official Quai RPC

Fresh dashboard workspaces use the built-in Official Cyprus-1 candidate. See the [Phase 6B guide](PHASE6B.md) for the capability report, pricing limitations, and read-only validation commands.

## Historical phase notes

- [Dashboard setup](DASHBOARD.md) and [Phase 5 switching simulations](PHASE5.md)
- [Phase 6 controller](PHASE6.md) and [Phase 6B public RPC and valuation limits](PHASE6B.md)
- [Phase 7A hardware audit](PHASE7A.md), [7B Avalon simulation](PHASE7B.md), [7D multi-algorithm simulation](PHASE7D.md), [7E Scrypt and KawPoW](PHASE7E.md), and [7G firmware onboarding](PHASE7G.md)

The phase notes record historical observations and test results. The example hosts, SSH aliases, paths and documentation IPs are placeholders. For a separately authorized hardware check, supply your own approved targets. Some discovery commands require private IPv4 addresses.
