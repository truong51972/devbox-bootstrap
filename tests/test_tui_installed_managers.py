"""Installed package manager detection and explicit updates."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from tui.toolkit import installed_managers as m
from tui.toolkit.resources import Resource, plan


class InstalledManagerTests(unittest.TestCase):
    def test_npm_arbitrary_user_prefix(self):
        with TemporaryDirectory() as tmp:
            prefix = Path(tmp) / "nvm/version"
            package = prefix / "lib/node_modules/@openai/codex"
            package.mkdir(parents=True)
            (package / "cli.js").touch()
            (package / "package.json").write_text(json.dumps({"name": "@openai/codex", "version": "1.2.3", "bin": {"codex": "cli.js"}}))
            binary = prefix / "bin/codex"
            binary.parent.mkdir()
            binary.symlink_to(package / "cli.js")
            with patch.object(m.shutil, "which", return_value="/usr/bin/npm"):
                route = m.detect("codex", str(binary))
            self.assertEqual(route.kind, "npm")
            self.assertEqual(route.prefix, str(prefix))
            self.assertEqual(route.version, "1.2.3")

    def test_opencode_updates_original_npm_package(self):
        for name in ("opencode-ai", "@opencode/cli"):
            with self.subTest(package=name), TemporaryDirectory() as tmp:
                prefix = Path(tmp)
                package = prefix / "lib/node_modules" / name
                package.mkdir(parents=True)
                (package / "cli.js").touch()
                (package / "package.json").write_text(json.dumps({
                    "name": name, "version": "1.0.0" if name == "opencode-ai" else "2.0.0",
                    "bin": {"opencode": "cli.js"},
                }))
                binary = prefix / "bin/opencode"
                binary.parent.mkdir()
                binary.symlink_to(package / "cli.js")
                def which(key):
                    return str(binary) if key == "opencode" else "/usr/bin/npm"
                with patch.object(m.shutil, "which", side_effect=which), patch.object(m.subprocess, "run") as run:
                    route = m.detect("opencode", str(binary))
                    self.assertEqual(route.kind, "npm")
                    self.assertEqual(route.package, name)
                    m.execute("opencode", str(binary), route.kind, route.prefix)
                    self.assertEqual(run.call_args.args[0], [
                        "npm", "update", "--global", "--prefix", str(prefix),
                        "--no-audit", "--no-fund", name,
                    ])

    def test_agy_update_requires_and_refreshes_ownership_receipt(self):
        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            binary = home / ".local/bin/agy"
            binary.parent.mkdir(parents=True)
            binary.write_bytes(b"original")
            receipt = home / ".local/state/devbox-bootstrap/managed/agy.sha256"
            receipt.parent.mkdir(parents=True)
            def update(*args, **kwargs):
                binary.write_bytes(b"updated")
            with patch.object(m.Path, "home", return_value=home), patch.object(m.shutil, "which", return_value=str(binary)), patch.object(m.subprocess, "run", side_effect=update) as run:
                self.assertIsNone(m.detect("agy", str(binary)))
                receipt.write_text("wrong")
                self.assertIsNone(m.detect("agy", str(binary)))
                receipt.write_text(m.binary_digest(binary) + "\n")
                route = m.detect("agy", str(binary))
                self.assertEqual(route.kind, "agy-native")
                m.execute("agy", str(binary), route.kind, route.prefix)
                self.assertEqual(run.call_args.args[0], [str(binary), "update"])
                self.assertEqual(receipt.read_text().strip(), m.binary_digest(binary))
                self.assertEqual(m.detect("agy", str(binary)).kind, "agy-native")

    def test_unrelated_symlink_is_not_npm_install(self):
        with TemporaryDirectory() as tmp:
            binary = Path(tmp) / "bin/codex"
            binary.parent.mkdir()
            target = Path(tmp) / "external"
            target.touch()
            binary.symlink_to(target)
            self.assertIsNone(m.detect("codex", str(binary)))

    def test_current_explicit_update_not_bulk(self):
        row = Resource("codex", "Codex", "AI", True, "Installed",
                       update="Current", can_update=True, update_command=("true",))
        self.assertEqual(row.action, "Update")
        self.assertFalse(row.bulk_update)
        self.assertEqual(plan("ai", (row,), ["codex"])[0].command, ("true",))

    def test_uninstall_is_exact_and_revalidated(self):
        route = m.Route("npm", "/user", "1.0.0", "@openai/codex")
        with patch.object(m.shutil, "which", side_effect=["/user/bin/codex", None]), patch.object(m, "detect", return_value=route), patch.object(m.subprocess, "run") as run:
            m.uninstall("codex", "/user/bin/codex", "npm", "/user", "@openai/codex")
            self.assertEqual(run.call_args.args[0], ["npm", "uninstall", "--global", "--prefix", "/user", "@openai/codex"])
        with patch.object(m.shutil, "which", return_value="/user/bin/codex"), patch.object(m, "detect", return_value=route), patch.object(m.subprocess, "run") as run:
            with self.assertRaises(ValueError):
                m.uninstall("codex", "/user/bin/codex", "npm", "/user", "other")
            run.assert_not_called()

    def test_graphify_uv_provider(self):
        with TemporaryDirectory() as tmp:
            binary = Path(tmp) / "graphify"
            binary.touch()
            with patch.object(m.shutil, "which", return_value="/usr/bin/uv"), patch.object(m, "read", return_value=f"graphifyy v1.2.3 ({tmp})\n- graphify ({binary})"):
                route = m.detect("graphify", str(binary))
            self.assertEqual(route.kind, "uv-tool")
            self.assertEqual(route.package, "graphifyy")

    def test_changed_route_is_rejected(self):
        with patch.object(m.shutil, "which", return_value="/changed/codex"), patch.object(m, "detect", return_value=None), patch.object(m.subprocess, "run") as run:
            with self.assertRaises(ValueError):
                m.execute("codex", "/old/codex", "npm", "/old")
            run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
