"""Agent Identity contracts; no real keys or GitHub network calls."""
import asyncio
import io
import json
import os
import shutil
import subprocess
import sys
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
        self.wrappers = Path(self.tmp.name) / "bin"
        patcher = patch.object(ai, "wrapper_dir", return_value=self.wrappers)
        patcher.start()
        self.addCleanup(patcher.stop)
        ai.private_dir(self.directory)
        self.managed = ai.copy_private_key(self.source_pem("fixture.pem"), self.directory)
        self.cfg = {"app_id": 123, "key_path": str(self.managed), "managed_key": True, "login": "soren[bot]",
                    "email": "123+soren[bot]@users.noreply.github.com", "gh": "/usr/bin/gh"}
        ai.atomic_write(self.directory / "config.json", json.dumps(self.cfg))

    def test_repo_validation(self):
        self.assertEqual(ai.remote_repo("https://github.com/Owner/Repo.git"), "owner/repo")
        self.assertEqual(ai.remote_repo("git@github.com:owner/repo.git"), "owner/repo")
        self.assertEqual(ai.remote_repo("ssh://git@github.com/owner/repo.git"), "owner/repo")
        for bad in ("git@other.example:owner/repo.git", "https://secret@github.com/o/r",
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

    def test_env_compatibility_only_activates_flag(self):
        self.setup_mocked(self.source_pem())
        out = ai.environment(".")
        self.assertIn("export DEVBOX_AGENT=1", out)
        self.assertNotIn("GIT_AUTHOR_EMAIL", out)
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
        with patch.object(ai, "integration_test", return_value=ai.Diagnostic(True, "PASS  Repository access — owner/a", ("owner/a", "owner/b"))):
            asyncio.run(app.identity_execute("test", None))
        self.assertEqual([entry.key for entry in app.identity_actions.entries], ["test", "setup", "repair", "remove"])
        self.assertEqual(app.identity_state, "Passed")
        with patch.object(ai, "integration_test", return_value=ai.Diagnostic(False, "FAIL  Installation token — HTTP 403", ("owner/a",))):
            asyncio.run(app.identity_execute("test", "owner/a"))
        self.assertEqual(app.identity_state, "Failed")
        self.assertIn("HTTP 403", app.identity_report.text)
        self.assertEqual([entry.key for entry in app.identity_actions.entries], ["test", "setup", "repair", "remove"])
        app.back()
        self.assertEqual(app.screen, "home")

    def source_pem(self, name="original.pem", content=b"synthetic private key bytes"):
        path = Path(self.tmp.name) / name
        path.write_bytes(content)
        path.chmod(0o600)
        return path

    def setup_mocked(self, source, app_id=123, cwd=None):
        with patch.dict(os.environ, {"DEVBOX_IDENTITY_REPO": "", "DEVBOX_AGENT": "0"}), \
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
        self.assertTrue(ai.owned_wrapper(self.wrappers / "git"))
        self.assertTrue(ai.owned_wrapper(self.wrappers / "gh"))
        self.assertEqual(ai.config()["key_path"], str(managed))
        ai.remove()
        self.assertFalse(managed.exists())
        self.assertFalse((self.wrappers / "git").exists())
        self.assertFalse((self.wrappers / "gh").exists())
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

    def test_human_passthrough_preserves_argv_and_environment(self):
        original = Path(self.tmp.name) / "original-git"
        original.write_text('#!/bin/sh\nprintf "%s|%s|%s" "$1" "$2" "$GH_TOKEN"\n')
        original.chmod(0o700)
        ai.install_wrappers({"git": str(original), "gh": str(original)})
        result = subprocess.run([str(self.wrappers / "git"), "space arg", "second"],
                                env=dict(os.environ, DEVBOX_AGENT="0", GH_TOKEN="human-fixture"),
                                capture_output=True, text=True, check=True)
        self.assertEqual(result.stdout, "space arg|second|human-fixture")

    def test_wrapper_conflict_is_not_overwritten(self):
        self.wrappers.mkdir()
        foreign = self.wrappers / "git"
        foreign.write_text("foreign")
        with self.assertRaisesRegex(ValueError, "Refusing to overwrite"):
            ai.install_wrappers({"git": "/bin/true", "gh": "/bin/true"})
        self.assertEqual(foreign.read_text(), "foreign")
        ai.remove_wrappers()
        self.assertTrue(foreign.exists())

    def test_real_git_ssh_rewrite_with_C_and_unchanged_origin(self):
        git = shutil.which("git")
        work = Path(self.tmp.name) / "work"
        subprocess.run([git, "init", "-q", str(work)], check=True)
        subprocess.run([git, "-C", str(work), "remote", "add", "origin", "git@github.com:Owner/Repo.git"], check=True)
        subprocess.run([git, "-C", str(work), "remote", "set-url", "--push", "origin", "ssh://git@github.com/Owner/Repo.git"], check=True)
        cwd = self.tmp.name
        args = ["-C", str(work), "var", "GIT_AUTHOR_IDENT"]
        env = ai.git_environment(self.cfg, git, args, cwd)
        self.assertEqual(env["DEVBOX_IDENTITY_REPO"], "owner/repo")
        self.assertEqual(env["GIT_ALLOW_PROTOCOL"], "https")
        self.assertEqual(env["GIT_AUTHOR_NAME"], "soren[bot]")
        for flags in ([], ["--push"]):
            cmd = [git, "-C", str(work), "remote", "get-url", *flags, "origin"]
            self.assertTrue(subprocess.check_output(cmd, text=True, env=env).startswith("https://github.com/"))
            self.assertFalse(subprocess.check_output(cmd, text=True).startswith("https://github.com/"))
        ident = subprocess.check_output([git, *args], cwd=cwd, env=env, text=True)
        self.assertTrue(ident.startswith("soren[bot] <"))

    def test_gh_explicit_repository_detection(self):
        self.assertEqual(ai.gh_repo(["pr", "list", "-R", "github.com/Owner/Repo"], ".", self.cfg), "owner/repo")
        self.assertEqual(ai.gh_repo(["api", "repos/Other/Repo/issues"], ".", self.cfg), "other/repo")
        with self.assertRaises(ValueError):
            ai.gh_repo(["api", "repos/Other/Repo/issues", "-R", "owner/repo"], ".", self.cfg)
        with self.assertRaises(ValueError):
            ai.gh_repo(["api", "--hostname", "example.com"], ".", self.cfg)

    def test_agent_dispatch_does_not_fallback_on_failure(self):
        cfg = dict(self.cfg, git="/bin/true", gh="/bin/true")
        with patch.object(ai, "config", return_value=cfg), patch.object(ai, "token_for", side_effect=RuntimeError("denied")), patch.object(ai.os, "execve") as execute:
            with self.assertRaises(RuntimeError):
                ai.dispatch("gh", "/bin/true", ["api", "repos/owner/repo"], ".")
            execute.assert_not_called()

    def test_real_wrapper_dispatch_from_noninteractive_child(self):
        home = Path(self.tmp.name) / "home"
        xdg = home / ".config"
        directory = xdg / "devbox-bootstrap" / "agent-identity"
        wrappers = home / ".local" / "bin"
        ai.private_dir(directory)
        source = self.source_pem("dispatch-fixture.pem")
        managed = ai.copy_private_key(source, directory)
        real = shutil.which("git")
        # GH fixture deliberately never contacts GitHub; cached installation token tests dispatch.
        fake_gh = home / "original-gh"
        fake_gh.write_text('#!/bin/sh\nprintf "%s|%s|%s" "$GH_TOKEN" "$GH_REPO" "$1"\n')
        fake_gh.chmod(0o700)
        cfg = dict(self.cfg, git=real, gh=str(fake_gh), key_path=str(managed))
        ai.atomic_write(directory / "config.json", json.dumps(cfg))
        ai.atomic_write(directory / "tokens.json", json.dumps({"owner/repo": {
            "app_id": 123, "token": "fixture-app-token", "expires_at": "2099-01-01T00:00:00Z"}}))
        with patch.object(ai, "wrapper_dir", return_value=wrappers):
            ai.install_wrappers({"git": real, "gh": str(fake_gh)})
        work = home / "work"
        subprocess.run([real, "init", "-q", str(work)], check=True)
        subprocess.run([real, "-C", str(work), "remote", "add", "origin", "git@github.com:owner/repo.git"], check=True)
        env = dict(os.environ, HOME=str(home), XDG_CONFIG_HOME=str(xdg),
                   PATH=str(wrappers) + os.pathsep + os.environ["PATH"], DEVBOX_AGENT="1",
                   GH_TOKEN="fixture-human-token")
        result = subprocess.check_output(["bash", "-c", "git remote get-url origin; gh api repos/owner/repo"],
                                         cwd=work, env=env, text=True)
        self.assertEqual(result, "https://github.com/owner/repo.git\nfixture-app-token|owner/repo|api")
        result = subprocess.check_output([sys.executable, "-c",
            "import subprocess; subprocess.run(['git','var','GIT_AUTHOR_IDENT'],check=True)"],
            cwd=work, env=env, text=True)
        self.assertTrue(result.startswith("soren[bot] <"))
        env["DEVBOX_AGENT"] = "0"
        result = subprocess.check_output(["bash", "-c", "git remote get-url origin; gh api repos/owner/repo"],
                                         cwd=work, env=env, text=True)
        self.assertTrue(result.startswith("git@github.com:owner/repo.git\nfixture-human-token|"))
        env["DEVBOX_AGENT"] = "1"
        (directory / "config.json").unlink()
        failed = subprocess.run(["gh", "api", "repos/owner/repo"], cwd=work, env=env,
                                capture_output=True, text=True)
        self.assertNotEqual(failed.returncode, 0)
        self.assertNotIn("fixture-human-token", failed.stdout)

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
