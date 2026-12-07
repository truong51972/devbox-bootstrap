"""Agent Identity contracts; no real keys or GitHub network calls."""
import asyncio
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from tui.app import DevboxTUI

from tui.toolkit import agent_identity as ai


class IdentityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.directory = Path(self.tmp.name) / "identity"
        self.root_patch = patch.object(ai, "root", return_value=self.directory)
        self.root_patch.start()
        self.addCleanup(self.root_patch.stop)
        ai.private_dir(self.directory)
        self.cfg = {"app_id": 123, "key_path": "/unused", "login": "soren[bot]",
                    "email": "123+soren[bot]@users.noreply.github.com", "gh": "/usr/bin/gh"}
        ai.atomic_write(self.directory / "config.json", json.dumps(self.cfg))

    def test_repo_validation(self):
        self.assertEqual(ai.remote_repo("https://github.com/Owner/Repo.git"), "owner/repo")
        for bad in ("git@github.com:owner/repo.git", "https://secret@github.com/o/r",
                    "https://github.com.evil/o/r"):
            with self.assertRaises(ValueError):
                ai.remote_repo(bad)

    @patch.object(ai, "app_jwt", return_value="jwt")
    @patch.object(ai, "api")
    def test_cache_scoped_and_refreshed(self, api, jwt):
        api.side_effect = [{"id": 22}, {"token": "secret", "expires_at": "2099-01-01T00:00:00Z"},
                           {"id": 22}, {"token": "new", "expires_at": "2099-01-01T00:00:00Z"}]
        self.assertEqual(ai.token_for("owner/repo"), "secret")
        self.assertEqual(ai.token_for("owner/repo"), "secret")
        self.assertEqual(api.call_count, 2)
        self.assertEqual(api.call_args.args[2], {"repositories": ["repo"]})
        self.assertEqual(ai.token_for("owner/repo", fresh=True), "new")
        self.assertEqual((self.directory / "tokens.json").stat().st_mode & 0o777, 0o600)

    @patch.object(ai, "current_repo", return_value="owner/repo")
    def test_env_no_token_and_no_global_config(self, current):
        (self.directory / "bin").mkdir()
        (self.directory / "bin" / "gh").touch()
        with patch.dict(os.environ, {"PATH": "/usr/bin", "GIT_CONFIG_COUNT": "0"}):
            out = ai.environment(".")
        self.assertIn("unset GH_TOKEN GITHUB_TOKEN", out)
        self.assertIn("GIT_CONFIG_COUNT=3", out)
        self.assertIn("GIT_SSH_COMMAND=/bin/false", out)
        self.assertIn("GIT_AUTHOR_EMAIL=", out)
        self.assertNotIn("private-key", out)

    @patch.object(ai, "token_for", return_value="secret")
    def test_credential_refuses_other_repository(self, token):
        with patch.dict(os.environ, {"DEVBOX_IDENTITY_REPO": "owner/repo"}):
            with patch("sys.stdin", io.StringIO("protocol=https\nhost=github.com\npath=owner/other.git\n\n")), patch("sys.stdout", new_callable=io.StringIO) as output:
                ai.credential("get")
                self.assertEqual(output.getvalue().strip(), "quit=1")
            token.assert_not_called()
            with patch("sys.stdin", io.StringIO("protocol=https\nhost=github.com\npath=owner/repo.git\n\n")), patch("sys.stdout", new_callable=io.StringIO) as output:
                ai.credential("get")
                self.assertIn("password=secret", output.getvalue())

    @patch.object(ai, "key_path")
    @patch.object(ai, "app_jwt", return_value="jwt")
    @patch.object(ai, "token_for", return_value="secret")
    @patch.object(ai, "api")
    def test_diagnose_explicit_repo_independent_of_git(self, api, token, jwt, key):
        api.side_effect = [{"id": 123, "slug": "soren"}, {"id": 22},
                           {"full_name": "owner/repo"}]
        with patch.object(ai, "current_repo", side_effect=AssertionError("No Git lookup")):
            result = ai.diagnose("Owner/Repo")
        self.assertTrue(result.ok)
        self.assertIn("PASS  Repository access", result.report)
        self.assertNotIn("secret", result.report)
        token.assert_called_once_with("owner/repo", fresh=True, jwt="jwt", installation={"id": 22})

    @patch.object(ai, "key_path")
    @patch.object(ai, "app_jwt", return_value="jwt")
    @patch.object(ai, "api")
    @patch.object(ai, "token_for", return_value="scoped-secret")
    @patch.object(ai, "preferred_repo", return_value="owner/b")
    def test_discover_multiple_repositories(self, preferred, token, api, jwt, key):
        api.side_effect = [{"id": 123, "slug": "soren"}, [{"id": 22}],
                           {"token": "discovery-secret", "expires_at": "2099-01-01T00:00:00Z"},
                           {"repositories": [{"full_name": "owner/b"}, {"full_name": "owner/a"}]},
                           {"id": 22}, {"full_name": "owner/b"}]
        result = ai.diagnose(cwd="/work")
        self.assertTrue(result.ok)
        self.assertIn("owner/b (current repository)", result.report)
        token.assert_called_once_with("owner/b", fresh=True, jwt="jwt", installation={"id": 22})
        self.assertEqual(result.repositories, ("owner/a", "owner/b"))
        self.assertNotIn("discovery-secret", result.report)
        self.assertEqual(api.call_args_list[2].args[2], {"permissions": {"metadata": "read"}})
        self.assertFalse((self.directory / "tokens.json").exists())

    @patch.object(ai, "key_path")
    @patch.object(ai, "app_jwt", return_value="jwt")
    @patch.object(ai, "api")
    def test_diagnostic_failure_reports_stage(self, api, jwt, key):
        api.side_effect = [{"id": 123, "slug": "soren"}, RuntimeError("GitHub API rejected the request (HTTP 404).")]
        result = ai.diagnose("owner/repo")
        self.assertFalse(result.ok)
        self.assertIn("PASS  App authentication", result.report)
        self.assertIn("FAIL  Installation discovery", result.report)
        self.assertIn("HTTP 404", result.report)

    @patch.object(ai, "key_path")
    @patch.object(ai, "app_jwt", return_value="jwt")
    @patch.object(ai, "token_for", return_value="scoped-secret")
    @patch.object(ai, "api")
    def test_discovery_without_git_directory(self, api, token, jwt, key):
        api.side_effect = [{"id": 123, "slug": "soren"}, [{"id": 22}],
                           {"token": "discovery-secret", "expires_at": "2099-01-01T00:00:00Z"},
                           {"repositories": [{"full_name": "owner/b"}, {"full_name": "owner/a"}]},
                           {"id": 22}, {"full_name": "owner/a"}]
        result = ai.diagnose()
        self.assertTrue(result.ok)
        self.assertIn("owner/a (representative accessible repository)", result.report)
        token.assert_called_once_with("owner/a", fresh=True, jwt="jwt", installation={"id": 22})

    @patch.object(ai, "status", return_value="Agent Identity: Configured")
    def test_tui_main_menu_and_diagnostic_result(self, status):
        app = DevboxTUI()
        self.assertIn("agent_identity", [entry.key for entry in app.menu.entries])
        app.open_menu("agent_identity")
        self.assertEqual(app.screen, "identity")
        with patch.object(ai, "diagnose", return_value=ai.Diagnostic(True, "PASS  Repository access — owner/a", ("owner/a", "owner/b"))):
            asyncio.run(app.identity_execute("test", None))
        self.assertEqual([entry.key for entry in app.identity_actions.entries], ["test", "setup", "remove"])
        self.assertEqual(app.identity_state, "Passed")
        with patch.object(ai, "diagnose", return_value=ai.Diagnostic(False, "FAIL  Installation token — HTTP 403", ("owner/a",))):
            asyncio.run(app.identity_execute("test", "owner/a"))
        self.assertEqual(app.identity_state, "Failed")
        self.assertIn("HTTP 403", app.identity_report.text)
        self.assertEqual([entry.key for entry in app.identity_actions.entries], ["test", "setup", "remove"])
        app.back()
        self.assertEqual(app.screen, "home")

    def test_remove_preserves_shim(self):
        (self.directory / "bin").mkdir()
        shim = self.directory / "bin" / "gh"
        shim.touch()
        ai.remove()
        self.assertTrue(shim.exists())
        self.assertFalse((self.directory / "config.json").exists())
        with self.assertRaises(ValueError):
            ai.config()


if __name__ == "__main__":
    unittest.main()
