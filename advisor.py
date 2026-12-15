"""Read-only Cyprus-1 reward monitoring and payout advice."""

import json
import sqlite3
import time
from contextlib import closing
from decimal import Decimal, localcontext
from threading import Event, Lock
from uuid import uuid4

from compare import compare_slots
from decision import ASSETS, DecisionEngine
from market_valuation import MarketProvider, assess
from profitability import (DEFAULT_PRICE_AGE, MarketPrices, network_inputs, timestamp,
                           validate_conversion, validate_prices)

DEFAULTS = {"payout": "QUAI", "threshold": "7.5", "duration": 900,
            "interval": 60, "notifications": False}
MAX_AGE = 180
MAX_INTERVAL = 120
HISTORY_WINDOW = 7 * 86_400
CHART_POINTS = 720


def validate_preferences(body):
    if set(body) != DEFAULTS.keys() or body["payout"] not in ASSETS:
        raise ValueError("Choose QUAI or QI and submit all preference fields.")
    if type(body["notifications"]) is not bool:
        raise ValueError("Notifications must be enabled or disabled.")
    for key, minimum, maximum in (("duration", 0, 86_400), ("interval", 15, MAX_INTERVAL)):
        if type(body[key]) is not int or not minimum <= body[key] <= maximum:
            raise ValueError(f"{key.title()} must be a whole number from {minimum} to {maximum} seconds.")
    raw = body["threshold"]
    if not isinstance(raw, str) or len(raw) > 32:
        raise ValueError("Enter a decimal threshold from 0 to 100,000 percent.")
    try:
        threshold = Decimal(raw)
    except ArithmeticError:
        raise ValueError("Enter a decimal threshold from 0 to 100,000 percent.") from None
    if not threshold.is_finite() or not 0 <= threshold <= 100_000 or threshold.as_tuple().exponent < -8:
        raise ValueError("Enter a threshold from 0 to 100,000 percent with up to eight decimal places.")
    return {**body, "threshold": str(threshold)}


def relative_growth(sample, baseline):
    if not baseline or sample["height"] == baseline["height"]:
        return None
    with localcontext() as context:
        context.prec = 34
        return {
            "since": baseline["collected_at"],
            **{asset: str((Decimal(sample[f"{asset}_reward"]) /
                           Decimal(baseline[f"{asset}_reward"]) - 1) * 100)
               for asset in ("quai", "qi")},
        }


def continuous(previous, sample, packet):
    if previous is None:
        return True
    gap = sample["height"] - previous["height"]
    if gap == 0:
        return sample["block_hash"] == previous["block_hash"]
    if gap == 1:
        return sample["parent_hash"] == previous["block_hash"]
    return gap > 1 and packet.get("chain_anchor") == {
        "height": previous["height"], "hash": previous["block_hash"],
    }


def insufficient(reason):
    return {"status": "INSUFFICIENT DATA", "reason": reason}


class Advisor:
    def __init__(self, db, feed, *, valuation_source=None, market_provider: MarketProvider | None = None,
                 clock=time.time):
        self.db = db
        self.feed = feed
        self.valuation_source = valuation_source
        self.market_provider = market_provider
        self.market_observations = (), {}
        self.clock = clock
        self.lock = Lock()
        self.wake = Event()
        self.stop = Event()
        self.revision = 0
        self.network = {"status": "waiting", "reason": "Waiting for a verified Cyprus-1 observation."}
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("CREATE TABLE IF NOT EXISTS preferences (id INTEGER PRIMARY KEY CHECK (id=1), body TEXT)")
            conn.execute("CREATE TABLE IF NOT EXISTS samples (height INTEGER PRIMARY KEY, collected REAL, body TEXT)")
            row = conn.execute("SELECT body FROM preferences WHERE id=1").fetchone()
            self.preferences = validate_preferences(json.loads(row[0])) if row else DEFAULTS.copy()
        self.reset_policy()

    def reset_policy(self):
        p = self.preferences
        self.engine = DecisionEngine(threshold=p["threshold"], sustain_seconds=p["duration"],
                                     min_polls=1 if not p["duration"] else 2,
                                     cooldown_seconds=0, max_poll_gap=p["interval"] + 45)
        self.decision = insufficient("Awaiting a fresh observation with independent valuations.")
        self.valuation = {"label": "Profitability not determined"}
        self.price_time = None
        self.price_source = None

    def update_preferences(self, body):
        preferences = validate_preferences(body)
        with self.lock:
            if preferences == self.preferences:
                return
            with closing(sqlite3.connect(self.db)) as conn, conn:
                conn.execute("INSERT OR REPLACE INTO preferences VALUES (1, ?)", (json.dumps(preferences),))
            policy_changed = any(preferences[key] != self.preferences[key]
                                 for key in ("payout", "threshold", "duration", "interval"))
            self.preferences = preferences
            if policy_changed:
                self.revision += 1
                self.reset_policy()
                self.wake.set()

    def last_sample(self, conn):
        row = conn.execute("SELECT body FROM samples ORDER BY height DESC LIMIT 1").fetchone()
        return json.loads(row[0]) if row else None

    def independent_prices(self, packet):
        # A future PriceProvider must supply independently observed prices in a common currency.
        if self.market_provider is not None or self.valuation_source is None:
            return None
        market = self.valuation_source.prices(packet)
        if not isinstance(market, MarketPrices) or market.conversion is not None:
            raise ValueError("Protocol-implied prices cannot establish profitability.")
        return market

    def evaluate(self, sample, market, now):
        if market is None:
            self.reset_policy()
            self.decision = insufficient("No independent valuation for both assets. The protocol ratio cannot establish profitability.")
            return
        qp, ip = validate_prices(market, now, DEFAULT_PRICE_AGE)
        preferred, advantage, quai_value, qi_value = compare_slots(
            Decimal(sample["quai_reward"]), Decimal(sample["qi_reward"]), qp, ip)
        price_time = timestamp(market.observed_at)
        source = (market.source, market.quote.upper())
        if self.price_time is not None and (
            not 0 <= now - self.price_time <= DEFAULT_PRICE_AGE
            or price_time < self.price_time
            or source != self.price_source
        ):
            self.reset_policy()
        self.price_time = price_time
        self.price_source = source
        self.valuation = {"label": "Estimated gross slot value", "source": market.source,
                          "quote": market.quote.upper(), "quai": str(quai_value), "qi": str(qi_value),
                          "advantage_pct": str(advantage), "observed_at": self.price_time}
        result = self.engine.evaluate(self.preferences["payout"], preferred, advantage, now)
        if result.action == "RECOMMEND":
            notification = self.decision.get("notification_id") if self.decision.get("candidate") == preferred else None
            self.decision = {"status": "CONSIDER SWITCHING", "candidate": preferred,
                             "reason": (f"{preferred} met your {self.preferences['threshold']}% minimum "
                                        f"for at least {self.preferences['duration']} seconds."),
                             "notification_id": notification or uuid4().hex}
        else:
            reason = "Estimated gross slot values are tied." if preferred is None else result.reason
            if preferred == self.preferences["payout"]:
                reason = "Your selected payout has the higher estimated gross slot value."
            self.decision = {"status": "HOLD", "reason": reason}

    def poll(self):
        with self.lock, closing(sqlite3.connect(self.db)) as conn:
            previous = self.last_sample(conn)
            revision = self.revision
        try:
            packet = self.feed.snapshot(anchor_height=previous["height"] if previous else None)
            quote = self.feed.quote(packet)
            now = self.clock()
            quai, qi, sample = network_inputs(packet, now, MAX_AGE)
            sample.update(quai_reward=str(quai), qi_reward=str(qi), collected_at=now,
                          conversion=validate_conversion(quote, sample, now))
        except (OSError, ValueError, TypeError, ArithmeticError, RecursionError) as exc:
            reason = str(exc)
            with self.lock:
                self.network = {"status": "stale" if reason.startswith(("Stale", "Future")) else "unavailable",
                                "reason": reason or "The public RPC observation failed.", "checked_at": self.clock()}
                self.reset_policy()
            return

        market = None
        price_error = None
        try:
            market = self.independent_prices(packet)
        except (OSError, ValueError, TypeError, ArithmeticError) as exc:
            price_error = str(exc)
        with self.lock:
            now = self.clock()
            if self.sample_expired(sample, now):
                self.network = {"status": "stale", "reason": "The observation aged out during collection.",
                                "checked_at": now}
                self.reset_policy()
                return
            chain_continuous = continuous(previous, sample, packet)
            with closing(sqlite3.connect(self.db)) as conn, conn:
                if not chain_continuous:
                    # The drifted history has no verified common ancestor with this head.
                    conn.execute("DELETE FROM samples")
                conn.execute("INSERT OR REPLACE INTO samples VALUES (?, ?, ?)",
                             (sample["height"], sample["collected_at"], json.dumps(sample)))
                conn.execute("DELETE FROM samples WHERE collected < ?", (now - HISTORY_WINDOW,))
            self.network = {"status": "live", "reason": "Verified Cyprus-1 chain head.",
                            "checked_at": sample["collected_at"]}
            if (not chain_continuous
                    or (previous and self.sample_expired(previous, now, self.preferences["interval"]))):
                self.reset_policy()
            if revision != self.revision:
                return
            try:
                if price_error:
                    raise ValueError(price_error)
                self.evaluate(sample, market, now)
            except (ValueError, TypeError, ArithmeticError) as exc:
                self.reset_policy()
                self.decision = insufficient(str(exc))

    def poll_market(self):
        if self.market_provider is not None:
            observations = self.market_provider.observations()
            with self.lock:
                self.market_observations = observations

    @staticmethod
    def sample_expired(sample, now, poll_interval=MAX_AGE):
        head_age = now - timestamp(sample["head_timestamp"])
        return not 0 <= now - sample["collected_at"] <= poll_interval + 30 or not 0 <= head_age <= MAX_AGE

    def status(self):
        with self.lock, closing(sqlite3.connect(self.db)) as conn:
            now = self.clock()
            sample = self.last_sample(conn)
            network = self.network.copy()
            decision = self.decision.copy()
            valuation = self.valuation.copy()
            preferences = self.preferences.copy()
            if network["status"] == "live" and self.sample_expired(sample, now, preferences["interval"]):
                network.update(status="stale", reason="The last verified observation has expired.")
            if network["status"] != "live" or (self.price_time is not None
                                                and not 0 <= now - self.price_time <= DEFAULT_PRICE_AGE):
                decision = insufficient(network["reason"] if network["status"] != "live"
                                        else "Independent valuations have expired.")
                valuation = {"label": "Profitability not determined"}
            history = []
            baseline = None
            if sample:
                rows = conn.execute("""
                    SELECT body FROM samples WHERE collected >= ?
                    ORDER BY height
                """, (sample["collected_at"] - 86_400,)).fetchall()
                if rows:
                    baseline = json.loads(rows[0][0])
                    step = max(1, (len(rows) + CHART_POINTS - 1) // CHART_POINTS)
                    history = [json.loads(row[0]) for row in rows[:-1:step]]
                    history.append(sample)
            report = {"network": network, "sample": sample, "history": history,
                      "sample_age_seconds": int(now - sample["collected_at"]) if sample else None,
                      "growth": relative_growth(sample, baseline), "preferences": preferences,
                      "decision": decision, "valuation": valuation}
            if self.market_provider is not None:
                fresh_sample = sample if network["status"] == "live" else None
                report["market_data"] = assess(*self.market_observations, fresh_sample, now)
            return report

    def run(self):
        while True:
            self.wake.clear()
            if self.stop.is_set():
                return
            started = time.monotonic()
            try:
                self.poll()
            except sqlite3.Error:
                with self.lock:
                    self.network = {"status": "unavailable", "reason": "Advisor history could not be saved."}
                    self.reset_policy()
            if not self.stop.is_set():
                self.poll_market()
            with self.lock:
                interval = self.preferences["interval"]
            self.wake.wait(max(0, interval - (time.monotonic() - started)))
