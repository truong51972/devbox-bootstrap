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
        self.managed = ai.copy_private_key(self.source_pem("fixture.pem"), self.directory)
        self.cfg = {"app_id": 123, "key_path": str(self.managed), "managed_key": True, "login": "soren[bot]",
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

    def source_pem(self, name="original.pem", content=b"synthetic private key bytes"):
        path = Path(self.tmp.name) / name
        path.write_bytes(content)
        path.chmod(0o600)
        return path

    def setup_mocked(self, source, app_id=123, cwd=None):
        with patch.dict(os.environ, {"DEVBOX_IDENTITY_REPO": ""}), \
                patch.object(ai.shutil, "which", return_value="/bin/true"), \
                patch.object(ai, "app_jwt", return_value="jwt") as signing, \
                patch.object(ai, "api", side_effect=[{"id": app_id, "slug": "soren"},
                                                     {"id": 42, "login": "soren[bot]", "type": "Bot"}]):
            result = ai.setup(app_id, source, cwd=cwd)
        return result, signing.call_args.args[1]

    def test_setup_copies_verified_key_and_persists(self):
        source = self.source_pem()
        result, signed_path = self.setup_mocked(source.name, cwd=source.parent)
        cfg = ai.config()
        managed = Path(cfg["key_path"])
        self.assertTrue(cfg["managed_key"])
        self.assertEqual(managed, signed_path)
        self.assertNotEqual(managed, source)
        self.assertEqual(managed.parent, self.directory / "credentials")
        self.assertEqual(managed.read_bytes(), source.read_bytes())
        self.assertEqual(managed.stat().st_mode & 0o777, 0o600)
        self.assertEqual(managed.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual((self.directory / "config.json").stat().st_mode & 0o777, 0o600)
        self.assertNotIn("synthetic private key bytes", result)
        # A separate config read/status must continue to work after the source is moved.
        moved = source.with_name("original-moved.pem")
        source.rename(moved)
        self.assertIn("Managed by Devbox", ai.status())
        self.assertEqual(ai.config()["key_path"], str(managed))
        ai.remove()
        self.assertFalse(managed.exists())
        self.assertTrue(moved.exists())

    def test_reconfigure_rotates_owned_key_but_keeps_external_sources(self):
        original = self.source_pem()
        replacement = self.source_pem("replacement.pem", b"replacement bytes")
        self.setup_mocked(original)
        old = Path(ai.config()["key_path"])
        self.setup_mocked(replacement)
        new = Path(ai.config()["key_path"])
        self.assertFalse(old.exists())
        self.assertTrue(original.exists())
        self.assertEqual(new.read_bytes(), replacement.read_bytes())
        self.setup_mocked(new)
        self.assertEqual(Path(ai.config()["key_path"]), new)
        ai.remove()
        self.assertFalse(new.exists())
        self.assertTrue(replacement.exists())

    def test_failed_setup_preserves_active_key_and_configuration(self):
        original = self.source_pem()
        replacement = self.source_pem("replacement.pem", b"replacement bytes")
        self.setup_mocked(original)
        before = ai.config()
        with patch.dict(os.environ, {"DEVBOX_IDENTITY_REPO": ""}), \
                patch.object(ai.shutil, "which", return_value="/bin/true"), \
                patch.object(ai, "app_jwt", return_value="jwt"), \
                patch.object(ai, "api", side_effect=RuntimeError("Authentication failed")):
            with self.assertRaises(RuntimeError):
                ai.setup(123, replacement)
        self.assertEqual(ai.config(), before)
        self.assertEqual(list((self.directory / "credentials").glob("*.pem")), [Path(before["key_path"])])
        self.assertTrue(replacement.exists())

    def test_legacy_config_requires_import_before_authentication(self):
        source = self.source_pem()
        legacy = dict(self.cfg, key_path=str(source))
        legacy.pop("managed_key")
        ai.atomic_write(self.directory / "config.json", json.dumps(legacy))
        self.assertIn("Import required", ai.status())
        with patch.object(ai, "api") as api:
            with self.assertRaisesRegex(ValueError, "import"):
                ai.token_for("owner/repo")
            with self.assertRaisesRegex(ValueError, "import"):
                ai.environment(".")
            self.assertFalse(ai.diagnose("owner/repo").ok)
            api.assert_not_called()
        self.assertEqual(ai.saved_config()["key_path"], str(source))
        self.setup_mocked(source)
        self.assertTrue(ai.config()["managed_key"])
        self.assertNotEqual(ai.config()["key_path"], str(source))
        self.assertTrue(source.exists())

    def test_remove_never_deletes_legacy_external_key(self):
        source = self.source_pem()
        ai.atomic_write(self.directory / "config.json", json.dumps(dict(self.cfg, key_path=str(source), managed_key=False)))
        ai.remove()
        self.assertTrue(source.exists())

    def test_setup_rejects_symlink_and_unsafe_source(self):
        source = self.source_pem()
        alias = source.with_name("alias.pem")
        alias.symlink_to(source)
        with self.assertRaises(ValueError):
            self.setup_mocked(alias)
        source.chmod(0o644)
        with self.assertRaises(ValueError):
            self.setup_mocked(source)
        self.assertEqual(list((self.directory / "credentials").glob("*.pem")), [self.managed])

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
