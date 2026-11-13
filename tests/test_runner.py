"""The provider seam: one runner per backend, same BuildResult out.

The daemon used to shell out to `claude -p ... --output-format stream-json` directly and
parse its events inline. That made the seat the only possible backend, so the parser could
not be tested apart from the CLI and nothing else could be plugged in. Here each backend
owns its argv and its parse; `run_build` only knows the protocol.
"""
import json
import unittest
from pathlib import Path

from autobuild.config import Config
from autobuild.runner import (
    OpenCodeRunner,
    build_runner,
)


def cfg(**kw) -> Config:
    base = {"root": Path("/tmp/autobuild-runner-test")}
    base.update(kw)
    return Config(**base)


class TestMeteredClassification(unittest.TestCase):
    """Which backends are billed per token decides whether the weekly guard means anything."""

    def test_opencode_is_metered(self):
        self.assertTrue(build_runner("opencode", cfg()).metered)

    def test_unknown_provider_is_rejected(self):
        with self.assertRaises(ValueError):
            build_runner("something-else", cfg())

    def test_retired_seat_provider_is_rejected(self):
        """'claude' was removed 2026-11-13 — it must read as unknown, not as a fallback."""
        with self.assertRaises(ValueError):
            build_runner("claude", cfg())


class TestOpenCodeRunner(unittest.TestCase):
    def test_argv_shape(self):
        r = OpenCodeRunner(cfg())
        argv = r.argv("PROMPT", "/repo", "opencode-go/deepseek-v4.1-flash", work_dir="/wt")
        self.assertEqual(argv[0], "opencode")
        self.assertEqual(argv[1], "run")
        self.assertIn("--format", argv)
        self.assertIn("json", argv)
        self.assertIn("--auto", argv)
        self.assertEqual(argv[argv.index("--model") + 1], "opencode-go/deepseek-v4.1-flash")
        self.assertIn("PROMPT", argv)

    def test_parses_ndjson_with_session_id(self):
        lines = [json.dumps({"type": "step_start", "sessionID": "ses_abc"}),
                 json.dumps({"type": "text", "sessionID": "ses_abc",
                             "part": {"type": "text", "text": "done"}})]
        res = OpenCodeRunner(cfg()).parse("\n".join(lines))
        self.assertFalse(res.is_error)
        self.assertEqual(res.session_id, "ses_abc")

    def test_never_reports_rate_limited(self):
        """A metered provider has no weekly quota, so a 429-shaped body must not
        be read as the seat's rate_limit_event."""
        res = OpenCodeRunner(cfg()).parse(json.dumps({"type": "text", "text": "rate limit 429"}))
        self.assertFalse(res.rate_limited)
        self.assertIsNone(res.rate_status)

    def test_empty_output_is_an_error(self):
        self.assertTrue(OpenCodeRunner(cfg()).parse("").is_error)

    def test_cost_from_usage_document(self):
        """opencode run prints no cost, so the runner reads it back from the session."""
        r = OpenCodeRunner(cfg())
        res = r.parse(json.dumps({"type": "text", "sessionID": "ses_x"}))
        r.apply_usage({"cost": 0.42, "tokens": {"input": 10, "output": 2}})
        self.assertEqual(r.last_usage["cost_usd"], 0.42)
        self.assertEqual(r.last_usage["input"], 10)
        self.assertEqual(res.session_id, "ses_x")

    def test_missing_usage_leaves_no_cost(self):
        r = OpenCodeRunner(cfg())
        r.parse(json.dumps({"type": "text", "sessionID": "ses_x"}))
        r.apply_usage(None)
        self.assertIsNone(getattr(r, "last_usage", None))


class FakeMeteredRunner:
    """A metered runner stand-in: real argv/parse shape, stubbed session read-back."""

    metered = True

    def __init__(self, cfg=None):
        self.cfg = cfg

    def argv(self, *a, **k):
        return ["true"]

    def parse(self, out):
        from autobuild.result import BuildResult
        session_id = "ses_x" if "sessionID" in (out or "") else None
        return BuildResult(is_error=False, cost_usd=0.0, session_id=session_id)

    def session_usage(self, sid):
        return None

    def apply_usage(self, usage):
        self.last_usage = usage


class TestMeteredCostReadback(unittest.TestCase):
    """`opencode run` prints no cost, so it is read back from the finished session. The
    governor's budget is built on that number, so an unreadable cost must never be
    reported as zero — that would spend real money while the ceiling stands still."""

    def _cfg(self):
        from pathlib import Path
        return Config(root=Path("/autobuild"), provider="opencode", metered=True)

    def _pace(self):
        from autobuild.governor import Pace
        return Pace("low", 1, False, "sonnet")

    def _run(self, runner_obj, stdout='{"type":"text","sessionID":"ses_x"}'):
        from autobuild.build import run_build
        def fake_proc(*a, **k):
            class CP:
                returncode = 0
                stdout = '{"type":"text","sessionID":"ses_x"}'
            return CP()
        return run_build(Path("/b/x.md"), Path("/repo"), "sonnet", self._pace(),
                         self._cfg(), runner=fake_proc, provider_runner=runner_obj)

    def test_readback_fills_the_cost(self):
        class R(FakeMeteredRunner):
            def session_usage(self, sid):
                return {"cost": 0.42, "tokens": {"input": 5, "output": 1}}
        res = self._run(R())
        self.assertEqual(res.cost_usd, 0.42)
        self.assertEqual(res.usage["input"], 5)

    def test_unreadable_cost_is_an_error_not_a_free_build(self):
        class R(FakeMeteredRunner):
            def session_usage(self, sid):
                return None
        res = self._run(R())
        self.assertTrue(res.is_error, "an unknown cost must not look like a successful free build")
        self.assertIn("cost", str(res.raw).lower())

    def test_no_session_id_is_also_unreadable(self):
        class R(FakeMeteredRunner):
            def parse(self, out):
                from autobuild.result import BuildResult
                return BuildResult(is_error=False, cost_usd=0.0, session_id=None)
        res = self._run(R())
        self.assertTrue(res.is_error)

    def test_zero_cost_from_the_provider_is_accepted(self):
        """A genuinely free model reports cost 0 — that is a real number, not a failure."""
        class R(FakeMeteredRunner):
            def session_usage(self, sid):
                return {"cost": 0.0, "tokens": {"input": 1, "output": 1}}
        res = self._run(R())
        self.assertFalse(res.is_error)
        self.assertEqual(res.cost_usd, 0.0)

    def test_garbage_cost_does_not_crash_the_worker(self):
        class R(FakeMeteredRunner):
            def session_usage(self, sid):
                return {"cost": "not-a-number", "tokens": "not-a-dict"}
        res = self._run(R())          # must not raise
        self.assertTrue(res.is_error)

    def test_non_metered_runner_never_consults_the_readback(self):
        """A backend that prints its own cost must not have the read-back run for it."""
        class R(FakeMeteredRunner):
            metered = False
            def session_usage(self, sid):
                raise AssertionError("non-metered runner must not read back usage")
        res = self._run(R())
        self.assertFalse(res.is_error)


class TestModelMapping(unittest.TestCase):
    """The governor escalates between 'sonnet' and 'opus' — Claude's tier names. A metered
    backend has its own, so a tier has to be resolved to a real model id per provider or
    the run is handed a model that does not exist."""

    def test_opencode_maps_both_tiers(self):
        c = cfg(opencode_model="opencode-go/deepseek-v4.1-flash",
                opencode_model_high="opencode-go/deepseek-v4-pro")
        r = build_runner("opencode", c)
        self.assertEqual(r.resolve_model("sonnet"), "opencode-go/deepseek-v4.1-flash")
        self.assertEqual(r.resolve_model("opus"), "opencode-go/deepseek-v4-pro")

    def test_opencode_unknown_tier_is_passed_through(self):
        """A literal model id is a legitimate thing to ask for; only the tiers are aliases."""
        r = build_runner("opencode", cfg())
        self.assertEqual(r.resolve_model("opencode-go/grok-4.7"), "opencode-go/grok-4.7")
