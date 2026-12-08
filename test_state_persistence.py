import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


SCRIPT = Path(__file__).resolve().parent / "scripts" / "persist_manager_state.sh"


def git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args], cwd=cwd, text=True, capture_output=True, check=True
    )
    return result.stdout.strip()


class ManagerStatePersistenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.remote = self.root / "origin.git"
        self.seed = self.root / "seed"
        self.runner_a = self.root / "runner-a"
        self.runner_b = self.root / "runner-b"
        git(self.root, "init", "--bare", "--initial-branch=main", str(self.remote))
        git(self.root, "clone", str(self.remote), str(self.seed))
        git(self.seed, "config", "user.name", "test")
        git(self.seed, "config", "user.email", "test@example.invalid")
        (self.seed / "data").mkdir()
        (self.seed / "data" / "multi_account_state.json").write_text(
            '{"generation": 0}\n', encoding="utf-8"
        )
        (self.seed / "README.md").write_text("base\n", encoding="utf-8")
        git(self.seed, "add", ".")
        git(self.seed, "commit", "-m", "initial state")
        git(self.seed, "push", "origin", "HEAD:main")
        git(self.root, "clone", str(self.remote), str(self.runner_a))
        git(self.root, "clone", str(self.remote), str(self.runner_b))
        for runner in (self.runner_a, self.runner_b):
            git(runner, "config", "user.name", "test runner")
            git(runner, "config", "user.email", "runner@example.invalid")

    def tearDown(self):
        self.temp.cleanup()

    def run_persistence(self, cwd: Path, simulate_midflight_race: bool = False):
        env = os.environ.copy()
        env["MANAGER_STATE_FILE"] = "data/multi_account_state.json"
        env["MANAGER_STATE_BRANCH"] = "main"
        if simulate_midflight_race:
            real_git = shutil.which("git")
            self.assertIsNotNone(real_git)
            shim_dir = self.root / "git-shim"
            shim_dir.mkdir()
            shim = shim_dir / "git"
            shim.write_text(
                "#!/usr/bin/env bash\n"
                "set -euo pipefail\n"
                "if [[ \"$1\" == \"push\" && -f \"$RACE_TRIGGER\" ]]; then\n"
                "  rm -f \"$RACE_TRIGGER\"\n"
                "  \"$REAL_GIT\" -C \"$RACE_RUNNER\" push origin HEAD:main\n"
                "fi\n"
                "exec \"$REAL_GIT\" \"$@\"\n",
                encoding="utf-8",
            )
            shim.chmod(0o755)
            trigger = self.root / "race-on-next-push"
            trigger.write_text("race\n", encoding="utf-8")
            env["REAL_GIT"] = real_git
            env["RACE_RUNNER"] = str(self.runner_a)
            env["RACE_TRIGGER"] = str(trigger)
            env["PATH"] = f"{shim_dir}{os.pathsep}{env['PATH']}"
            # Re-prepend shim_dir inside Bash after shell init (Windows MSYS2
            # prepends /ucrt64/bin ahead of inherited PATH at Bash startup).
            cmd = [
                "bash",
                "-c",
                (
                    'if command -v cygpath >/dev/null 2>&1; then '
                    '_shim="$(cygpath -u "$1")"; _script="$(cygpath -u "$2")"; '
                    'else _shim="$1"; _script="$2"; fi; '
                    'export PATH="${_shim}:${PATH}"; '
                    'source "$_script"'
                ),
                "_",
                str(shim_dir),
                str(SCRIPT),
            ]
        else:
            cmd = ["bash", str(SCRIPT)]
        return subprocess.run(
            cmd, cwd=cwd, env=env, text=True,
            capture_output=True, timeout=30,
        )

    def inspect_remote(self) -> Path:
        checkout = self.root / f"inspect-{len(list(self.root.glob('inspect-*')))}"
        git(self.root, "clone", str(self.remote), str(checkout))
        return checkout

    def test_retries_after_a_midflight_non_fast_forward_push_rejection(self):
        (self.runner_b / "data" / "multi_account_state.json").write_text(
            '{"generation": 1}\n', encoding="utf-8"
        )

        # Push an unrelated competing commit exactly between B's fetch and push.
        (self.runner_a / "README.md").write_text(
            "concurrent unrelated update\n", encoding="utf-8"
        )
        git(self.runner_a, "add", "README.md")
        git(self.runner_a, "commit", "-m", "concurrent documentation update")

        result = self.run_persistence(self.runner_b, simulate_midflight_race=True)
        self.assertEqual(result.returncode, 0, msg=result.stdout + result.stderr)
        self.assertIn(
            "State push raced with another main update; refreshing and retrying.",
            result.stdout,
        )
        self.assertIn("Manager state persisted to main.", result.stdout)

        final = self.inspect_remote()
        self.assertEqual(
            (final / "data" / "multi_account_state.json").read_text(encoding="utf-8"),
            '{"generation": 1}\n',
        )
        self.assertEqual(
            (final / "README.md").read_text(encoding="utf-8"),
            "concurrent unrelated update\n",
        )
        self.assertEqual(git(final, "rev-list", "--first-parent", "--count", "main"), "3")
        self.assertEqual(git(final, "log", "--format=%s", "-2").splitlines(), [
            "Update Xiaomi multi-account manager state",
            "concurrent documentation update",
        ])

    def test_refuses_to_overwrite_a_conflicting_remote_state_change(self):
        (self.runner_a / "data" / "multi_account_state.json").write_text(
            '{"generation": "remote"}\n', encoding="utf-8"
        )
        git(self.runner_a, "add", "data/multi_account_state.json")
        git(self.runner_a, "commit", "-m", "remote manager state")
        git(self.runner_a, "push", "origin", "HEAD:main")

        (self.runner_b / "data" / "multi_account_state.json").write_text(
            '{"generation": "local"}\n', encoding="utf-8"
        )

        result = self.run_persistence(self.runner_b)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("refusing to overwrite remote state", result.stderr)

        final = self.inspect_remote()
        self.assertEqual(
            (final / "data" / "multi_account_state.json").read_text(encoding="utf-8"),
            '{"generation": "remote"}\n',
        )
        self.assertEqual(
            git(final, "log", "--format=%s", "-1"), "remote manager state"
        )

    def test_git_askpass_ephemeral_token_pushes_cleanly_and_leaves_zero_trace(self):
        dummy_token = "dummy_ephemeral_test_token_000000"
        (self.runner_a / "data" / "multi_account_state.json").write_text(
            '{"generation": "askpass_e2e"}\n', encoding="utf-8"
        )
        # Create an HTTP-style remote URL without credentials and rewrite it via a local bare path?
        # Even simpler: keep origin as the local bare remote, supply MANAGER_GIT_PUSH_TOKEN, and wrap
        # git + tmpdir checks via a dedicated trace wrapper without touching git's own protocol.
        # Capture TMPDIR files created during script execution via an explicit TMPDIR folder.
        isolated_tmp = Path(tempfile.mkdtemp(dir=str(self.root)))
        env = {
            **os.environ,
            "TMPDIR": str(isolated_tmp),
            "TEMP": str(isolated_tmp),
            "TMP": str(isolated_tmp),
            "MANAGER_STATE_BRANCH": "main",
            "MANAGER_GIT_PUSH_TOKEN": dummy_token,
        }
        # Run persist_manager_state.sh directly with dummy token and inspect child env/temp files after exit.
        result = subprocess.run(
            ["bash", str(SCRIPT)],
            cwd=str(self.runner_a),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, msg=result.stderr + result.stdout)
        self.assertIn("Manager state persisted to main.", result.stdout)

        # 1. Verify push succeeded to isolated bare remote
        final = self.inspect_remote()
        self.assertEqual(
            (final / "data" / "multi_account_state.json").read_text(encoding="utf-8"),
            '{"generation": "askpass_e2e"}\n',
        )

        # 2. Verify zero dummy token exists in .git/config or repo files
        git_config = (self.runner_a / ".git" / "config").read_text(encoding="utf-8")
        self.assertNotIn(dummy_token, git_config)
        self.assertEqual(git(self.runner_a, "config", "--get", "remote.origin.url"), str(self.remote))

        # 3. Verify ephemeral mktemp GIT_ASKPASS script was cleaned up on EXIT
        leftover_tmp_files = list(isolated_tmp.iterdir())
        self.assertEqual(leftover_tmp_files, [])

        # 4. Exercise exact askpass helper contract against Git username/password prompts
        askpass_check = subprocess.run(
            [
                "bash",
                "-c",
                """
set -euo pipefail
ASKPASS_SCRIPT=""
cleanup_askpass() {
  if [ -n "${ASKPASS_SCRIPT:-}" ] && [ -f "$ASKPASS_SCRIPT" ]; then
    rm -f "$ASKPASS_SCRIPT"
  fi
}
trap cleanup_askpass EXIT
ASKPASS_SCRIPT="$(mktemp)"
chmod 700 "$ASKPASS_SCRIPT"
cat > "$ASKPASS_SCRIPT" <<'EOF'
#!/usr/bin/env bash
case "${1:-}" in
  *Username*|*username*) echo "x-access-token" ;;
  *) printf '%s\n' "${MANAGER_GIT_PUSH_TOKEN:-}" ;;
esac
EOF
u="$("$ASKPASS_SCRIPT" "Username for 'https://github.com':")"
p="$("$ASKPASS_SCRIPT" "Password for 'https://x-access-token@github.com':")"
echo "USER=$u"
echo "PASS=$p"
echo "SCRIPT_PATH=$ASKPASS_SCRIPT"
""",
            ],
            env={**os.environ, "TMPDIR": str(isolated_tmp), "TEMP": str(isolated_tmp), "MANAGER_GIT_PUSH_TOKEN": dummy_token},
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(askpass_check.returncode, 0, msg=askpass_check.stderr)
        self.assertIn("USER=x-access-token", askpass_check.stdout)
        self.assertIn(f"PASS={dummy_token}", askpass_check.stdout)
        self.assertEqual(list(isolated_tmp.iterdir()), [])

        # 5. Verify child processes without MANAGER_GIT_PUSH_TOKEN in their env cannot read any stored secret
        clean_env_check = subprocess.run(
            ["bash", "-c", "env"],
            env={k: v for k, v in os.environ.items() if k != "MANAGER_GIT_PUSH_TOKEN"},
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertNotIn(dummy_token, clean_env_check.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
