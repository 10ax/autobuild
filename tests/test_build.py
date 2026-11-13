import subprocess
import tempfile
import unittest
from pathlib import Path

from autobuild.build import build_argv, run_build, verify_repo
from autobuild.config import Config
from autobuild.governor import Pace
from autobuild.result import BuildResult


class _CP:  # fake CompletedProcess
    def __init__(self, stdout="", returncode=0):
        self.stdout, self.stderr, self.returncode = stdout, "", returncode


class _FakeProvider:
    """A non-metered provider stand-in whose parse returns a known cost — isolates
    run_build's process mechanics (cwd, env, returncode, timeout) from the real backend."""

    metered = False

    def argv(self, prompt, repo_root, model, work_dir=None):
        return ["true"]

    def parse(self, stdout):
        return BuildResult(is_error=False, cost_usd=1.0, raw={})


class TestBuild(unittest.TestCase):
    def test_argv_shape(self):
        # a literal model id passes through; tier aliases are resolved by the runner
        # (covered in test_runner.py).
        argv = build_argv(Path("/b/x.md"), Path("/r/x"), "opencode-go/deepseek-v4.1-flash",
                          Config(root="/home/tenax/autobuild"))
        self.assertEqual(argv[0], "opencode")
        self.assertEqual(argv[1], "run")
        self.assertEqual(argv[3], "--format")
        self.assertEqual(argv[4], "json")
        self.assertIn("--auto", argv)
        self.assertEqual(argv[argv.index("--model") + 1], "opencode-go/deepseek-v4.1-flash")
        # The seat's scoping flags are gone; the opencode backend has no equivalent
        # (the systemd sandbox is the boundary — see the operator notes in README).
        self.assertNotIn("--permission-mode", argv)
        self.assertNotIn("--add-dir", argv)

    def test_build_mode_argv_names_the_build_playbook(self):
        argv = build_argv(Path("/b/x.md"), Path("/r/x"), "sonnet",
                          Config(root="/home/tenax/autobuild"))
        prompt = argv[2]
        self.assertIn("CLAUDE.md", prompt)
        self.assertNotIn("AUTODOC.md", prompt)

    def test_document_mode_argv_names_the_autodoc_playbook_and_worktree(self):
        wt = Path("/home/tenax/autobuild/state/worktrees/autodoc-x")
        argv = build_argv(Path("/b/x.md"), Path("/home/u/repo"), "sonnet",
                          Config(root="/home/tenax/autobuild"), mode="document", work_dir=wt)
        prompt = argv[2]
        self.assertIn("AUTODOC.md", prompt)
        self.assertIn("/home/u/repo", prompt)
        self.assertIn(str(wt), prompt)

    def test_improve_mode_argv_names_the_improve_playbook_and_worktree(self):
        wt = Path("/home/tenax/autobuild/state/worktrees/quality-x")
        argv = build_argv(Path("/b/x.md"), Path("/home/u/repo"), "opus",
                          Config(root="/home/tenax/autobuild"), mode="improve", work_dir=wt)
        prompt = argv[2]
        self.assertIn("IMPROVE.md", prompt)
        self.assertNotIn("AUTODOC.md", prompt)
        self.assertIn("/home/u/repo", prompt)
        self.assertIn(str(wt), prompt)
        self.assertIn("/b/x.md", prompt)

    def test_improve_mode_prompt_falls_back_when_the_file_is_absent(self):
        argv = build_argv(Path("/b/x.md"), Path("/home/u/repo"), "opus",
                          Config(root="/nonexistent-root"), mode="improve", work_dir=Path("/wt"))
        self.assertIn("IMPROVE.md", argv[2])

    def test_document_mode_prompt_falls_back_when_the_file_is_absent(self):
        argv = build_argv(Path("/b/x.md"), Path("/home/u/repo"), "sonnet",
                          Config(root="/nonexistent-root"), mode="document",
                          work_dir=Path("/wt"))
        self.assertIn("AUTODOC.md", argv[2])

    def test_run_build_runs_the_agent_inside_the_worktree(self):
        seen = {}

        def runner(argv, **kw):
            seen.update(kw)
            return _CP(stdout='{"type":"text","sessionID":"ses_x"}')

        run_build(Path("/b/x.md"), Path("/home/u/repo"), "sonnet",
                  Pace("low", 1, False, "sonnet"), Config(root="/tmp"),
                  mode="document", work_dir=Path("/tmp/wt"), runner=runner)
        self.assertEqual(seen.get("cwd"), "/tmp/wt")

    def test_run_build_uses_injected_runner(self):
        r = run_build(Path("/b/x.md"), Path("/r/x"), "sonnet",
                      Pace("high", 3, True, "sonnet"), Config(root="/tmp"),
                      runner=lambda *a, **k: _CP(stdout='{}'),
                      provider_runner=_FakeProvider())
        self.assertAlmostEqual(r.cost_usd, 1.0)

    def test_run_build_records_duration(self):
        clock = iter([100.0, 107.5]).__next__          # start, end → 7.5s elapsed
        r = run_build(Path("/b/x.md"), Path("/r/x"), "sonnet",
                      Pace("high", 3, True, "sonnet"), Config(root="/tmp"),
                      runner=lambda *a, **k: _CP(stdout='{}'),
                      provider_runner=_FakeProvider(), clock=clock)
        self.assertAlmostEqual(r.duration_s, 7.5)

    def test_run_build_records_duration_on_timeout(self):
        def boom(*a, **k):
            raise subprocess.TimeoutExpired(cmd="opencode", timeout=1)
        clock = iter([100.0, 130.0]).__next__          # timed out after 30s of wall time
        r = run_build(Path("/b/x.md"), Path("/r/x"), "sonnet",
                      Pace("low", 1, False, "sonnet"), Config(root="/tmp"),
                      runner=boom, clock=clock)
        self.assertTrue(r.is_error)
        self.assertAlmostEqual(r.duration_s, 30.0)

    def test_run_build_timeout_flags_the_run_incomplete(self):
        # a killed build is incomplete: errored, marked as a timeout, wall time recorded.
        # (The seat recovered partial cost/rate events here; a metered backend has neither.)
        def boom(*a, **k):
            raise subprocess.TimeoutExpired(cmd="opencode", timeout=1,
                                            output='{"type":"text","sessionID":"ses_x"}')
        clock = iter([100.0, 160.0]).__next__
        r = run_build(Path("/b/x.md"), Path("/r/x"), "opus",
                      Pace("high", 2, True, "opus"), Config(root="/tmp"), runner=boom, clock=clock)
        self.assertTrue(r.is_error)
        self.assertTrue(r.raw.get("timeout"))
        self.assertAlmostEqual(r.duration_s, 60.0)

    def test_run_build_silences_build_stop_hook_via_env(self):
        captured = {}

        def spy(argv, **k):
            captured.update(k.get("env") or {})
            return _CP(stdout='{"type":"text","sessionID":"ses_x"}')

        run_build(Path("/b/x.md"), Path("/r/x"), "sonnet", Pace("low", 1, False, "sonnet"),
                  Config(root="/tmp"), runner=spy)
        self.assertEqual(captured.get("AUTOBUILD_NO_NOTIFY"), "1")  # build's own Stop hook stays quiet
        self.assertIn("PACE", captured)                            # existing env still passed

    def test_verify_repo_gates_on_exit_codes(self):
        self.assertTrue(verify_repo(Path("/r/x"), runner=lambda *a, **k: _CP(returncode=0)))
        self.assertFalse(verify_repo(Path("/r/x"), runner=lambda *a, **k: _CP(returncode=1)))

    def test_run_build_nonzero_exit_is_error(self):
        r = run_build(Path("/b/x.md"), Path("/r/x"), "sonnet",
                      Pace("low", 1, False, "sonnet"), Config(root="/tmp"),
                      runner=lambda *a, **k: _CP(stdout='{}', returncode=1))
        self.assertTrue(r.is_error)
        self.assertEqual(r.raw.get("returncode"), 1)

    def test_run_build_handles_missing_binary(self):
        def boom(*a, **k):
            raise FileNotFoundError("opencode not found")
        r = run_build(Path("/b/x.md"), Path("/r/x"), "sonnet",
                      Pace("low", 1, False, "sonnet"), Config(root="/tmp"), runner=boom)
        self.assertTrue(r.is_error)

    def test_verify_repo_survives_missing_tool(self):
        def boom(*a, **k):
            raise FileNotFoundError("npm not found")
        self.assertFalse(verify_repo(Path("/r/x"), runner=boom))

    def test_verify_repo_survives_hang(self):
        def hang(*a, **k):
            raise subprocess.TimeoutExpired(cmd="npm", timeout=1)
        self.assertFalse(verify_repo(Path("/r/x"), runner=hang))

    # --- which package manager verify_repo speaks -------------------------------
    # The build lane now scaffolds with pnpm, but six projects built before that
    # still carry package-lock.json. Verifying those with pnpm would fail on a
    # lockfile it cannot read, so the manager is read off the repo, not hardcoded.

    def _verify_cmds(self, tmp: Path) -> list[list[str]]:
        seen = []
        def spy(argv, **k):
            seen.append(list(argv))
            return _CP(returncode=0)
        verify_repo(tmp, runner=spy)
        return seen

    def test_verify_repo_uses_pnpm_when_the_repo_has_a_pnpm_lockfile(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            (tmp / "pnpm-lock.yaml").write_text("lockfileVersion: '11.0'\n")
            cmds = self._verify_cmds(tmp)
        self.assertEqual(cmds, [["pnpm", "test"], ["pnpm", "exec", "tsc", "--noEmit"]])

    def test_verify_repo_still_uses_npm_for_a_repo_built_before_the_switch(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            (tmp / "package-lock.json").write_text("{}")
            cmds = self._verify_cmds(tmp)
        self.assertEqual(cmds, [["npm", "test", "--silent"], ["npx", "tsc", "--noEmit"]])

    def test_verify_repo_defaults_to_pnpm_when_no_lockfile_exists(self):
        # A build killed before its first install leaves no lockfile. pnpm is what
        # the playbook scaffolds with, so that is the right guess.
        with tempfile.TemporaryDirectory() as d:
            cmds = self._verify_cmds(Path(d))
        self.assertEqual(cmds[0][0], "pnpm")

    def test_verify_repo_prefers_pnpm_when_both_lockfiles_are_present(self):
        # A half-finished migration: pnpm-lock.yaml is the newer intent.
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            (tmp / "package-lock.json").write_text("{}")
            (tmp / "pnpm-lock.yaml").write_text("lockfileVersion: '11.0'\n")
            cmds = self._verify_cmds(tmp)
        self.assertEqual(cmds[0][0], "pnpm")


if __name__ == "__main__":
    unittest.main()
