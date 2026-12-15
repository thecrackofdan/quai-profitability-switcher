# Firmware-aware onboarding

Phase 7G adds a compatibility registry for verified discovery observations. The dashboard wizard leads through wallets, discovery, firmware identification, payout detection, profitability policy and review. Under manual registration, Auto is the default. Manufacturer, model, family, build and transport can be entered as advanced operator hints. A hostname requires an operator-supplied RFC 1918 address. Registration saves that mapping without DNS or any management request. A separate Identify action sends the existing fixed, bounded reads to the pinned IP. Network scans still require approval for each bounded target list.

The dashboard separates saved primary and observed active payout matches. A contradictory live identity or firmware invalidates cached payout detection. Re-identify after a firmware change. Compatibility distinguishes discovery, configured reads, active-pool evidence, simulated write and rollback, hardware qualification, pilot approval and automatic eligibility. Device-reported active pool and independently verified Stratum are separate. Monitoring selection controls shadow evaluation. Production Apply remains locked.

Records retain their existing IDs when the reported stable identity persists. New verification and manual hints go to dashboard scratch storage. Existing source inventories remain read-only and require no schema migration. The GPU host-specific pipeline remains separate. Network onboarding needs neither systemd, SSH nor NVIDIA tools. Regression testing used Linux.

## Compatibility matrix

| Manufacturer or family | Evidence used by the controller | Configuration and active pool | Write readiness and blocker |
| --- | --- | --- | --- |
| Canaan Avalon Q, `25052801_14a19a2` | TCP `version`, model/build and stable DNA | Documented `pools` on explicitly approved IPs. Configured slot and runtime flags are distinct. | Documented `setpool` and restart simulated. Bench persistence, activation, rollback and device-attributed accepted shares pending. [Canaan reference](https://www.canaan.io/resource/api/avalon-q-commands) |
| Other recognized Avalon stock models/builds | Validated model and build reply | Identification only | Exact-model pool contract missing. |
| ElphaPex DG Home 1 V1.0.5 | HTTP pools/stats, DG model, exact firmware and serial | Validated slot and runtime reads when fresh and accessible | Exact setter, activation and full rollback contract missing. [Exact-build read evidence](https://github.com/UpstreamData/pyasic/issues/428) |
| ElphaPex DG Home 1 V1.0.4 | DG identity reader | Identification only | Build-specific pool schema and clock behavior pending. [Phase 7E](PHASE7E.md) |
| AxeOS v2.4.2 legacy schema | HTTP system info, validated ASIC/board/build and stable MAC | Saved primary. No independent active pool from the saved fields. | Primary configuration simulation. Pending active-primary attribution, hardware rollback and accepted-work evidence. [Phase 5](PHASE5.md) |
| AxeOS development `v2.13.0b1-28-gdee4339-dirty` and other recognized AxeOS | Validated AxeOS identity response | Saved primary when its schema validates | Build-specific write and rollback unsupported. [Phase 7A](PHASE7A.md) |
| Linux NVIDIA / quai-kawpow-miner | Separate authorized host inspection | Depends on available process and pool evidence | Owned v0.1.3 lifecycle simulation. Separate ownership and hosted pilot pending. [Phase 7E](PHASE7E.md) |
| Braiins OS | Documentation-only profile. Vendor documents BOSminer `version` and authenticated REST/gRPC. | Pending model/build fixtures and credentials flow. REST exposes per-pool active status. | Unsupported. [BOSminer](https://academy.braiins.com/braiins-os/papi-bosminer) [REST schema](https://developer.braiins-os.com/latest/openapi.html) |
| VNish | Documentation-only profile. Vendor points to the on-device API reference. | Obtain an authorized exact-build identity and read schema. | Unsupported. [VNish API FAQ](https://vnish.ru/faq/api/) |
| LuxOS | Documentation-only profile. Vendor documents `version`, `devdetails`, `coin` and `pools`. | Corroborate exact build, stable unit identity and algorithm in approved captures. | Unsupported. [LuxOS command reference](https://docs.luxor.tech/firmware/api/available_commands) |
| Bitmain stock | Documentation-only profile. Vendor documents Digest-authenticated system and miner type reads. | Qualify Factory firmware subtype, stable MAC, model-specific algorithm and pool response. | Unsupported. [Antminer API](https://docs.bitmain.com/en/antminer/CONTENTS.html) |
| MicroBT WhatsMiner stock | Documentation-only profile. Vendor documents distinct v2 and v3 management protocols. | Qualify build and unit identity independently for each framed protocol. | Unsupported. [WhatsMiner API](https://apidoc.whatsminer.com/) [WhatsMiner v2 reference](https://aws-microbt-com-bucket.s3.us-west-2.amazonaws.com/1722594023772WhatsminerAPI2.0.5_20240801.pdf) |

Add future profiles by qualifying a bounded read-only transport and independently reported manufacturer/model/build/algorithm/identity, then adding exact fixture-backed registry rules. A branding string or shared cgminer-shaped response is insufficient for selection. Document-only entries provide advanced-registration suggestions and cannot select transports. An unrecognized response has no compatibility profile. A recognized but unqualified build remains monitoring-only where reads are available.

## mining-host verification

Run the offline checks from the checkout. The suite uses isolated temporary SQLite databases and mocked management transports.

```sh
cd /path/to/quai-profitability-switcher
python3 -B -m unittest discover -q
python3 -B -m multi_simulation
python3 -B -m miner_discovery subnets
```

With approval for these specific devices, the following commands issue bounded read-only management queries and report firmware and compatibility. Omit targets you do not own or have permission to inspect. For payout matching, add `--addresses /path/to/private-approved-address-pair.json` using the file format in [Phase 7A](PHASE7A.md).

```sh
python3 -B -m hardware_audit --asic avalon 192.0.2.42
python3 -B -m hardware_audit --asic dg1 192.0.2.43
python3 -B -m hardware_audit --asic dg1 192.0.2.44
python3 -B -m hardware_audit --asic axeos 192.0.2.41
```

Phase 7G verification passed all 284 Python tests, including the original 271, and the JavaScript syntax check. The offline multi-algorithm simulation completed both payout directions, including its explicitly hypothetical fixtures. Verification exercised no real miner or production journal.
