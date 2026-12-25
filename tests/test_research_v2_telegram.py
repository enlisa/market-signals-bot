import ast
import dataclasses
import os
import subprocess
import sys
import unittest

from research_v2 import telegram_v2 as tg

SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                   "research_v2", "telegram_v2.py")


def good(**over):
    s = tg.V2Signal(
        symbol="BTCUSDT", direction="LONG", entry=100.0, stop_loss=99.0,
        tp1=102.0, tp2=103.0, tp3=104.0,
        created_utc="2026-12-24T10:00:00+00:00",
        valid_until_utc="2026-12-24T10:15:00+00:00",
        fee_cost_to_risk=0.20, regime="BULL", regime_allowed=True,
        reasons=["15m EMA20/50/200 aligned up", "RSI in the healthy band"])

    return dataclasses.replace(s, **over)


class ValidationTests(unittest.TestCase):
    def test_good_long_and_short_pass(self):
        self.assertEqual(tg.validate(good()), [])
        short = good(direction="SHORT", stop_loss=101.0, tp1=98.0, tp2=97.0,
                     tp3=96.0)

        self.assertEqual(tg.validate(short), [])

    def test_wrong_side_stop_rejected(self):
        for bad in (good(stop_loss=101.0), good(direction="SHORT")):
            self.assertTrue(any("losing side" in p for p in tg.validate(bad)))

    def test_geometry_must_be_2_3_4R(self):
        self.assertTrue(any("tp3" in p for p in tg.validate(good(tp3=105.0))))
        self.assertTrue(any("tp1" in p for p in tg.validate(good(tp1=101.5))))

    def test_bad_numbers_rejected(self):
        for bad in (float("nan"), float("inf"), -1.0, 0.0, None, True, "x"):
            self.assertTrue(tg.validate(good(entry=bad)), bad)

    def test_bad_direction_rejected(self):
        self.assertTrue(tg.validate(good(direction="BUY")))

    def test_cost_gate_fail_closed(self):
        self.assertEqual(tg.validate(good(fee_cost_to_risk=0.25)), [])
        self.assertTrue(tg.validate(good(fee_cost_to_risk=0.2501)))
        self.assertTrue(tg.validate(good(fee_cost_to_risk=None)))
        self.assertTrue(tg.validate(good(fee_cost_to_risk=float("nan"))))

    def test_frozen_threshold_is_the_preregistered_value(self):
        # Always: the value frozen in pre-registration v2 (criteria sha256
        # 1e7154dc...ec80) is 0.25.
        self.assertEqual(tg.FROZEN_MAX_FEE_COST_TO_RISK, 0.25)

    def test_frozen_threshold_matches_criteria(self):
        # Needs the pre-registration code, which only the research branch
        # carries (the Test branch deploys no research module but this one).
        try:
            from research_v2 import phase2
        except ImportError:
            self.skipTest("research_v2.phase2 is not on this branch")

        self.assertEqual(
            tg.FROZEN_MAX_FEE_COST_TO_RISK,
            phase2.load_criteria()["candidates"]["C1"]["threshold"])

    def test_regime_gate_only_when_required(self):
        s = good(regime=None, regime_allowed=None)

        self.assertEqual(tg.validate(s), [])
        rules = tg.Rules(require_regime_ok=True)
        self.assertTrue(tg.validate(s, rules))
        self.assertTrue(tg.validate(good(regime_allowed=False), rules))
        self.assertEqual(tg.validate(good(), rules), [])

    def test_timestamps(self):
        self.assertTrue(tg.validate(good(created_utc="2026-12-24T10:00:00")))
        self.assertTrue(tg.validate(good(valid_until_utc="2026-12-24T09:59:00+00:00")))
        self.assertTrue(tg.validate(good(valid_until_utc="2026-12-24T10:16:00+00:00")))
        self.assertTrue(tg.validate(good(created_utc="garbage")))

    def test_entry_zone(self):
        self.assertEqual(tg.validate(good(entry_low=99.95, entry_high=100.05)), [])
        self.assertTrue(tg.validate(good(entry_low=100.5, entry_high=100.6)))
        self.assertTrue(tg.validate(good(entry_low=100.1, entry_high=99.9)))


class MessageTests(unittest.TestCase):
    def test_contains_required_fields(self):
        text = tg.format_message(good())

        for needle in ("BTCUSDT", "LONG", "Entry", "Stop Loss", "TP1", "TP2",
                       "TP3", "1:4", "Cost/Risk", "1H regime", "BULL",
                       "Why this signal", "Valid until", "Paper trading only"):
            self.assertIn(needle, text)

    def test_quality_score_never_shown_unless_validated(self):
        s = good(quality_score=88.0)

        self.assertNotIn("Quality score", tg.format_message(s))
        shown = tg.format_message(s, tg.Rules(quality_score_validated=True))

        self.assertIn("<b>Quality score:</b> 88", shown)

    def test_unknown_regime_stated(self):
        self.assertIn("not evaluated",
                      tg.format_message(good(regime=None, regime_allowed=None)))

    def test_html_is_escaped(self):
        text = tg.format_message(good(symbol="A<B>&", reasons=["<script>x</script>"]))

        self.assertNotIn("<script>", text)
        self.assertIn("&lt;script&gt;", text)
        self.assertIn("A&lt;B&gt;&amp;", text)

    def test_length_limit_and_reason_cap(self):
        text = tg.format_message(good(reasons=["x" * 50] * 50))

        self.assertLessEqual(len(text), tg.MAX_MESSAGE_LENGTH)
        self.assertEqual(text.count("• "), 6)

    def test_invalid_signal_gets_no_message(self):
        with self.assertRaises(ValueError):
            tg.format_message(good(fee_cost_to_risk=0.9))

    def test_entry_zone_and_fixed_price_wording(self):
        self.assertIn("fixed LIMIT price", tg.format_message(good()))
        self.assertIn(" – ", tg.format_message(good(entry_low=99.9, entry_high=100.1)))

    def test_short_message(self):
        s = good(direction="SHORT", stop_loss=101.0, tp1=98.0, tp2=97.0, tp3=96.0)
        text = tg.format_message(s)

        self.assertIn("SHORT", text)
        self.assertIn("98.000", text)


class PublishTests(unittest.TestCase):
    def test_dry_run_records_valid_only(self):
        sink = tg.DryRunSink()

        self.assertTrue(tg.publish(good(), sink).publish)
        d = tg.publish(good(fee_cost_to_risk=0.5), sink)

        self.assertFalse(d.publish)
        self.assertIn("cost/risk 0.500 above 0.25", d.reasons[0])
        self.assertEqual(len(sink.messages), 1)

    def test_only_dry_run_sink_accepted(self):
        class Live:
            def send(self, chat, text):
                raise AssertionError("must never be called")

        with self.assertRaises(tg.PublishingDisabled):
            tg.publish(good(), Live())

    def test_live_flag_is_off_and_blocks(self):
        self.assertFalse(tg.LIVE_SENDING_ENABLED)
        tg.LIVE_SENDING_ENABLED = True
        try:
            with self.assertRaises(tg.PublishingDisabled):
                tg.publish(good(), tg.DryRunSink())
        finally:
            tg.LIVE_SENDING_ENABLED = False

    def test_from_tracked_row(self):
        row = {"symbol": "ETHUSDT", "direction": "LONG", "entry": "100",
               "stop_loss": "99", "tp1": "102", "tp2": "103", "tp3": "104",
               "risk_distance": "1", "signal_time": "2026-12-24T10:00:00+00:00",
               "expires_at": "2026-12-24T10:15:00+00:00"}
        s = tg.from_tracked_row(row)

        self.assertAlmostEqual(s.fee_cost_to_risk, 0.2)
        self.assertEqual(tg.validate(s), [])
        row["risk_distance"] = "0"
        self.assertIsNone(tg.from_tracked_row(row).fee_cost_to_risk)


class IsolationTests(unittest.TestCase):
    FORBIDDEN = {"config", "main", "db", "notifications", "notifications_15m",
                 "telegram", "requests", "httpx", "aiohttp", "urllib",
                 "http", "socket", "sqlite3", "subprocess", "os", "signal_tracker"}

    def test_imports_are_stdlib_only_and_safe(self):
        tree = ast.parse(open(SRC).read())
        names = set()

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names |= {a.name.split(".")[0] for a in node.names}
            elif isinstance(node, ast.ImportFrom):
                names.add((node.module or "").split(".")[0])

        self.assertEqual(names & self.FORBIDDEN, set())
        self.assertEqual(names - {"html", "math", "dataclasses", "datetime"},
                         set())

    def test_no_environment_network_or_file_access_in_code(self):
        tree = ast.parse(open(SRC).read())
        identifiers = set()
        strings = []

        for node in ast.walk(tree):
            if isinstance(node, ast.Name):
                identifiers.add(node.id)
            elif isinstance(node, ast.Attribute):
                identifiers.add(node.attr)
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                strings.append(node.value)

        self.assertEqual(identifiers & {"environ", "getenv", "open",
                                        "urlopen", "socket", "post"},
                         set())

        for text in strings:
            self.assertNotIn("api.telegram", text)

    def test_importing_it_loads_no_bot_module(self):
        root = os.path.dirname(os.path.dirname(SRC))
        code = ("import sys; sys.path.insert(0, %r);"
                "import research_v2.telegram_v2;" % root +
                "bad = [m for m in ('config','main','db','notifications',"
                "'notifications_15m','telegram','requests','sqlite3') "
                "if m in sys.modules];"
                "print(','.join(bad))")
        out = subprocess.run([sys.executable, "-c", code],
                             capture_output=True, text=True, cwd="/")

        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout.strip(), "")


class StandDownTests(unittest.TestCase):
    NOW = "2026-12-24T10:00:30+00:00"
    PASS = tg.Policy(validation_status="PASS")

    def test_default_policy_is_silent_because_v2_is_not_validated(self):
        d = tg.gate(good(), self.NOW, 0)
        self.assertFalse(d.publish)
        self.assertTrue(any("not validated" in r for r in d.reasons))

    def test_pass_status_and_fresh_valid_signal_may_publish(self):
        self.assertTrue(tg.gate(good(), self.NOW, 0, self.PASS).publish)

    def test_every_weak_condition_keeps_it_silent(self):
        cases = [
            (dict(policy=tg.Policy("FAIL")), "not validated"),
            (dict(policy=tg.Policy("PASS", stand_down=True)), "stand-down"),
            (dict(now="2026-12-24T10:05:00+00:00"), "stale"),
            (dict(now="2026-12-24T10:15:00+00:00"), "validity has passed"),
            (dict(done=4), "daily cap"),
            (dict(done=-1), "daily count unknown"),
            (dict(policy=tg.Policy("MAYBE")), "unknown validation status"),
            (dict(now="2026-12-24T10:00:30"), "current time unknown"),
        ]

        for over, text in cases:
            d = tg.gate(good(), over.get("now", self.NOW), over.get("done", 0),
                        over.get("policy", self.PASS))
            self.assertFalse(d.publish, text)
            self.assertTrue(any(text in r for r in d.reasons), (text, d.reasons))

    def test_invalid_signal_stays_silent_even_when_validated(self):
        d = tg.gate(good(stop_loss=101.0), self.NOW, 0, self.PASS)
        self.assertFalse(d.publish)

    def test_all_reasons_are_reported_together(self):
        d = tg.gate(good(), "2026-12-24T10:20:00+00:00", 9)
        self.assertGreaterEqual(len(d.reasons), 4)

    def test_publish_gated_sends_nothing_when_silent_and_only_to_dry_run(self):
        sink = tg.DryRunSink()
        self.assertFalse(tg.publish_gated(good(), sink, self.NOW, 0).publish)
        self.assertEqual(sink.messages, [])
        self.assertTrue(tg.publish_gated(good(), sink, self.NOW, 0, self.PASS).publish)
        self.assertEqual(len(sink.messages), 1)

        with self.assertRaises(tg.PublishingDisabled):
            tg.publish_gated(good(), object(), self.NOW, 0, self.PASS)


if __name__ == "__main__":
    unittest.main()
