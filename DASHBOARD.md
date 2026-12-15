# Local QUAI/QI dashboard

Run the dashboard with Python 3.13. It uses the standard library and serves its own browser assets. The host running the service needs access to the selected node and any miners you explicitly approve for discovery. Linux subnet suggestions use `iproute2`. You can still enter explicit targets if that utility is unavailable.

## Start locally

Run these commands from the checkout on the computer that can reach your miners:

```sh
cd /path/to/quai-profitability-switcher
./quai-dashboard --port 8765
```

Open `http://127.0.0.1:8765/`. Sign in as `operator` with the password from the file printed at startup. The default path is `$HOME/.local/state/quai-switcher/dashboard/operator-password`. Keep the service running while you use the dashboard. Launch with a separate `--workspace` if you want to test a clean setup without changing your saved dashboard settings. Existing workspaces retain their policy, wallets and provider settings.

Choose **Set up controller** and follow the four steps.

1. **Wallets.** Enter your QUAI and QI mining addresses. The controller validates each address and its zone. Saved addresses are masked on subsequent visits.
2. **Miners.** Choose automatic discovery or enter a miner’s management address. Approve the range before starting an automatic search, then select miners to monitor. Manual setup verifies the device using approved read-only probes after registration. A hostname needs its local IP as a safety pin.
3. **Preferences.** Choose Balanced, Aggressive, Conservative or Custom. Custom shows the five policy controls. Ordinary setup uses the official Quai provider with no network-provider configuration.
4. **Review.** Confirm the addresses, selected miners, detected payouts and switching availability. **Finish setup** opens Dashboard and starts monitoring if it was off. An existing monitoring mode is preserved.

## Start on mining-host with the existing Local node

On mining-host, from the checkout:

```sh
cd /path/to/quai-profitability-switcher
python3 -B --version
python3 -B -m unittest discover -q

dashboard_state="$HOME/.local/state/quai-switcher/dashboard"
install -d -m 700 "$dashboard_state"
python3 -B -m dashboard \
  --workspace "$dashboard_state" --port 8765 \
  --rpc-port 9200 --stats-port 3336 \
  --controller-db ./data/controller.sqlite3 --profiles ./nodes.json
```

Keep this process running while using the dashboard. Stop it with Ctrl-C. The same command retains settings on subsequent runs. Use `--hardware-db /path/to/hardware.sqlite3` to select an existing discovery database outside the default XDG state location. Run without `--profiles` for the built-in `local` profile if you have no profile file.

Open `http://127.0.0.1:8765/` on mining-host. At the browser prompt, enter username `operator` and the generated password from `$HOME/.local/state/quai-switcher/dashboard/operator-password`. The service prints the password file location at startup. Keep the file private.

From a second terminal on mining-host, check authentication and the JSON status route:

```sh
curl -sS -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8765/api/status
# Expected 401

curl --fail-with-body --user operator http://127.0.0.1:8765/api/status
# Enter the generated password at the prompt. Expected JSON and HTTP 200.
```

For a browser on another machine, an existing authorized SSH account can forward the loopback listener with `ssh -N -L 127.0.0.1:8765:127.0.0.1:8765 mining-host`. Open the same numeric loopback URL on that machine. Keep the tunnel local. The dashboard does not manage SSH profiles or perform SSH authentication.

## Dashboard, Settings and Advanced

- **Dashboard** shows independently verified active payouts, the number of individually verified connections and whether the controller is monitoring. A reported saved payout is labeled separately. **Not determined** means reliable independent profitability data is unavailable. The protocol-implied comparison remains visible in Advanced.
- **Settings** contains the wallet pair, policy preset and miner selection. Open the advanced settings within either form for named node profiles, monitoring modes, per-miner payout and policy overrides, and operator-reported shadow baselines. Use **Run setup again** to find or add more miners.
- **Advanced** contains current chain and pricing evidence, RPC provider setup, firmware compatibility, Stratum refresh, explicitly approved discovery and redacted read-only previews. Open **Technical errors** for the latest request failure. **Switching journals and simulations** provides local read-only journal inspection and offline simulation commands. The browser does not read arbitrary journal paths or execute commands.

A fresh workspace selects the official Quai Mainnet Cyprus-1 provider. If network information is unavailable, use the Advanced connection screen to configure a trusted Custom RPC or an optional Local node. See the [Phase 6B guide](PHASE6B.md) for provider trust pins and the [Phase 7G guide](PHASE7G.md) for firmware evidence and read-only checks.

Subnet suggestions depend on Linux `iproute2`. The dashboard offers a bounded portion of a typical private network when the whole range exceeds the scan cap. Larger private ranges and hosts without subnet suggestions may need specific addresses entered under Advanced scan settings. A miner can appear on Dashboard as unconfirmed when independent active-pool or Stratum evidence is unavailable. These cases do not enable hardware writes.

## Persistence and migration

The dashboard uses a private workspace for credentials, versioned settings, evaluations, discovery caches and preview state. An optimistic revision check prevents stale browser tabs from overwriting more recent settings. Existing controller, inventory and Phase 5 switching databases stay outside the dashboard's write paths.

On first launch, saved global and per-device policies are copied from the source controller database when available. Existing arbitrary device labels remain preserved in the settings store. Automatic per-miner history association requires the source policy label to match the inventory pseudonym. Confirmed cooldown timestamps use the matching device context, with an inherited global cooldown when there is no device record. Imported qualifying streaks start afresh. A policy edit resets the affected streak before further qualifying observations. A shorter cooldown cannot truncate the recorded duration of a known active lockout.

For a new workspace without saved policy, the defaults are 0.25%, 3 minutes, 60 seconds, 5 minutes, and 3 qualifying polls. An existing nonstandard setting appears as a saved value and stays in force until replaced. Older policy records contain the maximum gap instead of the exact CLI interval. The dashboard initially infers the interval as gap divided by 1.5 and keeps the stored maximum gap while that interval is retained. If the previous CLI set a custom gap or interval, pass the known original interval in seconds with `--legacy-interval` when initializing the workspace. This is a one-time import, with no ongoing synchronization of CLI state and dashboard state.

## Security and scope

The service binds only to `127.0.0.1`. It requires operator authentication and validates the exact Host on each request. Browser mutations also require the exact Origin, a server-generated CSRF token and bounded JSON. API responses and static assets use a restrictive Content Security Policy. The service includes no Apply route, browser-supplied URL fetch, command runner, wallet credentials, frontend CDN or telemetry. Named node profiles are trusted host-side configuration. Discovery emits only the existing, fixed read-only requests. Configure trusted profiles and keep the workspace and source files accessible only to the operator.

HTTP is plain on the local connection. This single-operator service is for a trusted workstation or a local SSH tunnel. It has no public-facing TLS, account separation, or internet deployment workflow. The worker API can aggregate sessions, source prices can be unavailable, and cached physical identity and configuration can become stale. Supported dry-run firmware and remaining production prerequisites are documented in the [Phase 5 guide](PHASE5.md). Automatic hardware switching remains disabled in every browser mode.

## Regression

Run the Python and mocked UI tests from the checkout:

```sh
python3 -B -m unittest discover -q
node --check web/app.js
node test_web_dashboard.cjs
```

The UI suite loads the actual dashboard HTML and JavaScript in a mocked DOM and supplies API responses without contacting real hardware. It exercises navigation, setup, keyboard focus transitions and the small-screen stylesheet rules. It does not provide a visual browser rendering. Dashboard coverage includes raw HTTP request simulation, access controls, policy and address validation, atomic settings updates, concurrent clients, scratch isolation, cooldown and streak behavior, bounded discovery, and redacted read-only preview. Tests use temporary databases and mocked hardware and Stratum transports.

For the setup wizard, presets, payout detection and trusted remote RPC startup, see the [Phase 6 guide](PHASE6.md).

The device inventory displays firmware-specific compatibility evidence and pilot blockers. See the [Phase 7A audit](PHASE7A.md) for read-only hardware checks and the evidence required for a supervised pilot.
