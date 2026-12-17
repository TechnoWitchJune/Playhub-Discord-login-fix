"""Portable-runtime boundaries; runs on Linux and Windows without Decky."""
import asyncio
import ast
import hashlib
import importlib.util
import json
import logging
import os
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import AsyncMock, patch
import zipfile

DEFAULTS = Path(__file__).resolve().parents[1] / "defaults"


def load(name):
    spec = importlib.util.spec_from_file_location(name, DEFAULTS / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class WindowsHostTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        # Resolve the sandbox: the runtime refuses linked directories, and some
        # hosts hand out a temporary path that is itself reached through a link.
        self.root = Path(self.tmp.name).resolve()
        self.host = load("host")
        with patch.dict(sys.modules, {"host": self.host, "windows_identity": load("windows_identity"),
                                     "decky": types.SimpleNamespace(logger=logging.getLogger(__name__))}):
            self.win = load("vesktop_win")
        state = patch.object(self.win, "_state_file", return_value=self.root / "current.json")
        state.start(); self.addCleanup(state.stop)

    def archive(self, members):
        p = self.root / "vesktop.zip"
        with zipfile.ZipFile(p, "w") as z:
            for name, data in members.items():
                z.writestr(name, data)
        return p

    def test_host_capabilities_and_linux_paths(self):
        with patch.object(self.host, "WINDOWS", False):
            self.assertTrue(all(self.host.features().values()))
            self.assertEqual(self.host.settings_file("prefs.json"), os.path.join(os.path.expanduser("~/.config"), "prefs.json"))
        with patch.object(self.host, "WINDOWS", True), patch.dict(os.environ, {
            "DECKY_PLUGIN_SETTINGS_DIR": str(self.root / "settings"),
            "DECKY_PLUGIN_RUNTIME_DIR": str(self.root / "runtime"),
        }):
            self.assertTrue(self.host.features()["stream_preview"])
            self.assertFalse(any(value for name, value in self.host.features().items() if name != "stream_preview"))
            self.assertEqual(self.host.settings_file("prefs.json"), str(self.root / "settings" / "prefs.json"))
            self.assertEqual(self.host.data_dir(), str(self.root / "runtime"))

    def test_runtime_revision_does_not_reuse_old_official_directory(self):
        owned = self.root / "runtime"
        old = owned / "1.6.8-x64"
        old.mkdir(parents=True)
        (old / "Vesktop.exe").write_bytes(b"old")
        (old / ".steamcord-complete").write_text("complete")
        with patch.object(self.win, "root", return_value=owned), patch.object(self.win, "_arch", return_value="x64"):
            self.assertEqual(self.win.install_dir(), owned / "1.6.8-playhub.1-x64")
            self.assertFalse(self.win.installed())
            self.assertNotEqual(self.win.install_dir(), old)
        with patch.object(self.win, "root", return_value=owned), patch.object(self.win, "_arch", return_value="arm64"):
            self.assertEqual(self.win.install_dir(), owned / "1.6.8-arm64")

    def test_archive_with_or_without_root_and_complete_marker(self):
        for prefix in ("", "portable/"):
            with self.subTest(prefix=prefix):
                archive = self.archive({prefix + "Vesktop.exe": b"test", prefix + "resources/app.asar": b"app"})
                target = self.root / "installed"
                self.win._unpack(archive, target)
                self.assertEqual((target / "Vesktop.exe").read_bytes(), b"test")
                self.assertTrue((target / ".steamcord-complete").is_file())
                self.assertFalse(list(self.root.glob(".unpack-*")))

    def test_unsafe_archive_preserves_existing_install(self):
        for unsafe in ("../outside", "../installed-evil/a", "/absolute", "C:/outside", "..\\outside", "Vesktop.exe:stream"):
            with self.subTest(unsafe=unsafe):
                target = self.root / "installed"
                target.mkdir(exist_ok=True)
                (target / "keep").write_bytes(b"old")
                archive = self.archive({"Vesktop.exe": b"test", unsafe: b"bad"})
                with self.assertRaises(ValueError):
                    self.win._unpack(archive, target)
                self.assertEqual((target / "keep").read_bytes(), b"old")
                self.assertFalse(list(self.root.glob(".unpack-*")))

    def test_incomplete_archive_never_becomes_installed(self):
        archive = self.archive({"resources/app.asar": b"app"})
        target = self.root / "incomplete"
        with self.assertRaises(ValueError):
            self.win._unpack(archive, target)
        self.assertFalse(target.exists())

    def test_sha256_checked_before_unpack(self):
        archive = self.archive({"Vesktop.exe": b"test"})
        target = self.root / "verified"
        with self.assertRaises(ValueError):
            self.win._checked_unpack(archive, target, "0" * 64)
        self.assertFalse(target.exists())
        self.win._checked_unpack(archive, target, hashlib.sha256(archive.read_bytes()).hexdigest())
        self.assertTrue((target / ".steamcord-complete").is_file())

    def test_profile_isolation_and_child_environment(self):
        with patch.object(self.host, "settings_dir", return_value=str(self.root)):
            command, first = self.win._command("123")
            _, second = self.win._command("456")
            self.assertNotEqual(first, second)
            self.assertIn("--user-data-dir=" + str(first / "chromium"), command)
            with patch.dict(os.environ, {"ELECTRON_RUN_AS_NODE": "1", "PYTHONHOME": "embedded"}):
                env = self.win._environment(first)
            self.assertNotIn("ELECTRON_RUN_AS_NODE", env)
            self.assertNotIn("PYTHONHOME", env)
            self.assertEqual(env["VENCORD_USER_DATA_DIR"], str(first / "vesktop"))

    def test_steam_account_fallback_selects_most_recent(self):
        config = self.root / "config"
        config.mkdir()
        (config / "loginusers.vdf").write_text('"users" { "76561197960265729" { "Timestamp" "10" } "76561197960265730" { "MostRecent" "1" "Timestamp" "20" } }', encoding="utf-8")
        with patch.object(self.host, "WINDOWS", False), patch.object(self.host, "steam_dir", return_value=str(self.root)):
            self.assertEqual(self.win.steam_account_id(), "2")

    def test_process_ownership_requires_directory_boundary(self):
        owned = self.root / "vesktop"
        candidates = [(101, str(owned / "1.6.8-x64/Vesktop.exe")),
                      (102, str(self.root / "vesktop-personal/Vesktop.exe")),
                      (103, str(self.root / "personal/Vesktop.exe"))]
        with patch.object(self.host, "processes", return_value=candidates):
            self.assertEqual(self.host.pids_under(owned), [101])

    def test_stop_only_targets_owned_processes(self):
        with patch.object(self.win, "our_pids", return_value=[101]), patch.object(self.win, "is_running", return_value=False), patch.object(self.host, "kill_tree", return_value=True) as kill:
            self.assertTrue(asyncio.run(self.win.stop("test")))
            kill.assert_called_once_with(101)

    def test_first_launch_setup_keeps_existing_profile_settings(self):
        with patch.object(self.host, "settings_dir", return_value=str(self.root)):
            profile = self.win.profile_dir("123")
            state = profile / "vesktop" / "state.json"
            settings = profile / "vesktop" / "settings.json"
            self.assertIn('"firstLaunch": false', state.read_text(encoding="utf-8"))
            settings.write_text('{"discordBranch":"canary","custom":true}', encoding="utf-8")
            self.win.profile_dir("123")
            self.assertEqual(settings.read_text(encoding="utf-8"), '{"discordBranch":"canary","custom":true}')

    def test_offline_vencord_seed_uses_real_vesktop_paths_and_managed_defaults(self):
        with patch.object(self.host, "settings_dir", return_value=str(self.root)):
            profile = self.win.profile_dir("123")
            self.win._seed_vencord(profile)
            files = profile / "vesktop/sessionData/vencordFiles"
            for name, expected in self.win.VENCORD_FILES.items():
                self.assertEqual(self.win._sha256(files / name), expected)
            config = profile / "vesktop/settings/settings.json"
            self.assertEqual(json.loads(config.read_text()), {"autoUpdate": False, "autoUpdateNotification": False})
            state = json.loads((profile / "vesktop/state.json").read_text())
            self.assertGreater(state["updater"]["snoozeUntil"], 2000000000000)
            self.assertFalse((profile / "vesktop/vencordFiles").exists())

    def test_existing_vencord_settings_and_extension_are_not_replaced(self):
        with patch.object(self.host, "settings_dir", return_value=str(self.root)):
            profile = self.win.profile_dir("123")
            self.win._seed_vencord(profile)
            files = profile / "vesktop/sessionData/vencordFiles"
            target = files / "vencordDesktopMain.js"
            target.write_bytes(b"existing user extension")
            settings = profile / "vesktop/settings/settings.json"
            settings.write_text('{"autoUpdate":true,"theme":"personal"}')
            self.win._seed_vencord(profile)
            self.assertEqual(target.read_bytes(), b"existing user extension")
            self.assertEqual(settings.read_text(), '{"autoUpdate":true,"theme":"personal"}')

    def test_security_update_replaces_only_the_exact_known_managed_extension(self):
        with patch.object(self.host, 'settings_dir', return_value=str(self.root)):
            profile=self.win.profile_dir('123')
            self.win._seed_vencord(profile)
            target=profile/'vesktop/sessionData/vencordFiles/vencordDesktopRenderer.js'
            original=self.win._sha256
            target.write_bytes(b'old managed runtime fixture')
            def digest(path):
                if path==target and path.read_bytes()==b'old managed runtime fixture':
                    return self.win.LEGACY_VENCORD_FILES[target.name]
                return original(path)
            with patch.object(self.win,'_sha256',side_effect=digest):
                self.win._seed_vencord(profile)
            self.assertEqual(original(target),self.win.VENCORD_FILES[target.name])
            self.assertEqual(list(target.parent.glob('.discord-extension-*.tmp')),[])

    def test_custom_vencord_directory_and_bad_packaged_hash_fail_closed(self):
        with patch.object(self.host, "settings_dir", return_value=str(self.root)):
            profile = self.win.profile_dir("custom")
            (profile / "vesktop/state.json").write_text('{"vencordDir":"C:/custom-vencord"}')
            self.win._seed_vencord(profile)
            self.assertFalse((profile / "vesktop/sessionData").exists())
            profile = self.win.profile_dir("new")
            with patch.object(self.win, "_sha256", return_value="0" * 64):
                with self.assertRaises(ValueError):
                    self.win._seed_vencord(profile)
            self.assertFalse((profile / "vesktop/sessionData").exists())

    def test_linux_only_guard_never_runs_helper_on_windows(self):
        source = (DEFAULTS.parent / "main.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        decorator = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "linux_only")
        namespace = {"host": self.host}
        exec(compile(ast.Module(body=[decorator], type_ignores=[]), "main.py", "exec"), namespace)
        called = []
        async def helper(cls):
            called.append(True)
            return "linux"
        with patch.object(self.host, "WINDOWS", True):
            guarded = namespace["linux_only"]({"ok": False})(helper)
            self.assertEqual(asyncio.run(guarded(None)), {"ok": False})
            self.assertEqual(called, [])
        with patch.object(self.host, "WINDOWS", False):
            guarded = namespace["linux_only"](False)(helper)
            self.assertIs(guarded, helper)
            self.assertEqual(asyncio.run(guarded(None)), "linux")

    def test_cdp_requires_a_listener_owned_by_private_vesktop(self):
        (self.root / "current.json").write_text(json.dumps({"account": "fixture", "owner": {"pid": 100}}))
        with patch.object(self.win, "steam_account_id", return_value="fixture"), patch.object(self.win.windows_identity, "matches", return_value=True):
            for listeners, expected in ((set(), False), ({100}, True), ({200}, False), ({100, 200}, False)):
                with patch.object(self.host, "listening_pids", return_value=listeners):
                    self.assertEqual(self.win.owns_cdp(), expected)

    def _proven_client(self, pid=100):
        (self.root / "current.json").write_text(json.dumps({"account": "fixture", "owner": {"pid": pid}}))
        return (patch.object(self.win, "steam_account_id", return_value="fixture"),
                patch.object(self.win.windows_identity, "matches", return_value=True))

    def test_window_is_only_shown_for_the_proven_private_client(self):
        account, identity = self._proven_client()
        with account, identity, \
                patch.object(self.host, "window_handles", return_value=[11, 22]) as handles, \
                patch.object(self.host, "present_window", return_value=True) as present, \
                patch.object(self.host, "conceal_window", return_value=True) as conceal:
            # The CDP listener belongs to someone else, so this is not our
            # client: a Vesktop the user runs must never have its window moved.
            with patch.object(self.host, "listening_pids", return_value={200}):
                self.assertFalse(self.win.reveal())
                self.assertFalse(self.win.conceal())
                handles.assert_not_called()
                present.assert_not_called()
                conceal.assert_not_called()
            with patch.object(self.host, "listening_pids", return_value={100}):
                self.assertTrue(self.win.reveal())
                handles.assert_called_with(100)
                # Largest window first: never the splash or a helper window.
                present.assert_called_once_with(11)
                self.assertTrue(self.win.conceal())
                conceal.assert_called_once_with(11)

    def test_client_without_a_window_reports_failure_instead_of_guessing(self):
        account, identity = self._proven_client()
        with account, identity, \
                patch.object(self.host, "listening_pids", return_value={100}), \
                patch.object(self.host, "window_handles", return_value=[]), \
                patch.object(self.host, "present_window") as present:
            self.assertFalse(self.win.reveal())
            present.assert_not_called()

    def test_window_helpers_are_inert_off_windows(self):
        with patch.object(self.host, "WINDOWS", False):
            self.assertEqual(self.host.window_handles(1), [])
            self.assertFalse(self.host.present_window(1))
            self.assertFalse(self.host.conceal_window(1))

    def test_foreign_cdp_does_not_launch_or_stop_any_process(self):
        with patch.object(self.win, "installed", return_value=True), patch.object(self.win, "is_running", return_value=False), patch.object(self.win, "_spawn") as spawn, patch.object(self.win, "stop", new_callable=AsyncMock) as stop:
            self.assertFalse(asyncio.run(self.win.launch(AsyncMock(return_value=True))))
            spawn.assert_not_called()
            stop.assert_not_called()

    @unittest.skipUnless(sys.platform == "win32", "native Windows TCP table")
    def test_native_listener_owner_matches_this_python(self):
        import socket
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            self.assertIn(os.getpid(), self.host.listening_pids(listener.getsockname()[1]))

    @unittest.skipUnless(sys.platform == "win32", "native Windows process API")
    def test_native_process_enumeration_finds_this_python(self):
        self.assertIn(os.getpid(), [pid for pid, _ in self.host.processes()])


if __name__ == "__main__":
    unittest.main()
