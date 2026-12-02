#!/usr/bin/env python3
# Derived from the reviewed Model Bar6564dda filesystem scenarios; app-owned regression coverage.
"""Exercise real fixture swaps and recovery without touching a running app. — GPT-6.1 Sol"""
import importlib.util
import contextlib
import io
import json
import os
import sys
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("install_app", Path(__file__).parent / "install-app.py")
assert spec is not None and spec.loader is not None
installer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(installer)


class InstallTransactionTests(unittest.TestCase):
    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory(suffix=".noindex")
        self.root = Path(self.scratch.name).resolve()
        self.candidate = self.root / "candidate.app"
        self.installed = self.root / "Applications/Agent Swarm Management.app"
        self.staging = self.root / "replacement"
        self.work = self.staging / "AgentSwarmManagement.noindex"
        self.record = self.root / "state/transaction.json"
        for app, value in [(self.candidate, "new"), (self.installed, "old")]:
            app.mkdir(parents=True)
            (app / "version").write_text(value)
        self.events = []

    def tearDown(self):
        self.scratch.cleanup()

    def install(self, verify=lambda app: None, copy=shutil.copytree, prepare=lambda: None, stop=lambda: None):
        for path in [self.candidate, self.installed, self.staging]:
            self.assertTrue(path.is_relative_to(self.root))
        installer.install_transaction(self.candidate, self.installed, copy, prepare, verify, stop,
                                      lambda app: self.events.append((app / "version").read_text()),
                                      transaction_record=self.record, allocate_staging=self.allocate_staging,
                                      applications_roots=(self.root / "Applications",))

    def allocate_staging(self, installed):
        self.staging.mkdir()
        return self.staging

    def test_success_discards_outgoing_bundle_and_entire_staging_root(self):
        def verify(app):
            self.assertEqual((app / "version").read_text(), "new")
            self.assertEqual((self.work / "outgoing.app/version").read_text(), "old")
        self.install(verify)
        self.assertFalse(self.staging.exists())
        self.assertEqual(list(self.installed.parent.iterdir()), [self.installed])
        self.assertEqual((self.installed / "version").read_text(), "new")

    def test_failed_verification_restores_old_app_and_discards_staging(self):
        def verify(app):
            raise RuntimeError("launch not confirmed")
        with self.assertRaisesRegex(RuntimeError, "launch not confirmed"):
            self.install(verify)
        self.assertEqual((self.installed / "version").read_text(), "old")
        self.assertEqual(self.events, ["old"])
        self.assertFalse(self.staging.exists())

    def test_copy_failure_keeps_current_app_and_cleans_partial_candidate(self):
        def copy(source, target):
            target.mkdir()
            raise OSError("copy failed")
        with self.assertRaisesRegex(OSError, "copy failed"):
            self.install(copy=copy)
        self.assertEqual((self.installed / "version").read_text(), "old")
        self.assertFalse(self.staging.exists())

    def test_preparation_refusal_keeps_current_app(self):
        def prepare():
            raise RuntimeError("busy")
        with self.assertRaisesRegex(RuntimeError, "busy"):
            self.install(prepare=prepare)
        self.assertEqual((self.installed / "version").read_text(), "old")
        self.assertFalse(self.staging.exists())
        self.assertEqual(self.events, [])

    def test_existing_staging_owner_is_preserved(self):
        self.staging.mkdir()
        owned = self.staging / "another-owner.txt"
        owned.write_text("keep")
        with self.assertRaises(FileExistsError):
            self.install()
        self.assertEqual(owned.read_text(), "keep")
        self.assertEqual((self.installed / "version").read_text(), "old")

    def test_foreign_file_arriving_during_install_is_preserved(self):
        def verify(app):
            (self.staging / "user-notes.txt").write_text("keep")
        with contextlib.redirect_stderr(io.StringIO()):
            self.install(verify)
        self.assertEqual((self.staging / "user-notes.txt").read_text(), "keep")
        self.assertFalse((self.work / "outgoing.app").exists())
        self.assertEqual((self.installed / "version").read_text(), "new")

    def test_failed_outgoing_rename_resumes_existing_app(self):
        original_rename = Path.rename
        def rename(path, target):
            if path == self.installed:
                raise PermissionError("cannot replace")
            return original_rename(path, target)
        with patch.object(Path, "rename", rename):
            with self.assertRaisesRegex(PermissionError, "cannot replace"):
                self.install()
        self.assertEqual((self.installed / "version").read_text(), "old")
        self.assertEqual(self.events, ["old"])
        self.assertFalse(self.staging.exists())

    def test_first_install_failure_does_not_leave_failed_candidate(self):
        shutil.rmtree(self.installed)
        def verify(app):
            raise RuntimeError("failed first launch")
        with self.assertRaisesRegex(RuntimeError, "failed first launch"):
            self.install(verify)
        self.assertFalse(self.installed.exists())
        self.assertFalse(self.staging.exists())

    def test_unresolved_stop_preserves_only_active_recovery_transaction(self):
        def verify(app):
            raise RuntimeError("failed launch")
        def stop():
            raise RuntimeError("still running")
        with self.assertRaisesRegex(RuntimeError, "still running"):
            self.install(verify, stop=stop)
        self.assertEqual((self.work / "outgoing.app/version").read_text(), "old")
        self.assertEqual((self.installed / "version").read_text(), "new")

    def test_staging_inside_applications_refuses_before_preparation(self):
        unsafe = self.installed.parent / "unsafe.noindex"
        unsafe.mkdir()
        with patch.object(self, "allocate_staging", return_value=unsafe):
            with self.assertRaisesRegex(RuntimeError, "inside Applications"):
                self.install(prepare=lambda: self.fail("must not prepare"))
        self.assertEqual((self.installed / "version").read_text(), "old")
        self.assertEqual(list(unsafe.iterdir()), [])

    def test_cross_volume_staging_refuses_before_preparation(self):
        original_stat = Path.stat
        def stat(path, *args, **kwargs):
            result = original_stat(path, *args, **kwargs)
            if path == self.staging:
                fields = list(result)
                fields[2] += 1
                return os.stat_result(fields)
            return result
        with patch.object(Path, "stat", stat):
            with self.assertRaisesRegex(RuntimeError, "different filesystem"):
                self.install(prepare=lambda: self.fail("must not prepare"))
        self.assertEqual((self.installed / "version").read_text(), "old")

    def test_native_failure_uses_unique_verified_fallback(self):
        def unavailable(installed):
            raise RuntimeError("native failed")
        with contextlib.redirect_stderr(io.StringIO()):
            first = installer.create_staging_directory(self.installed, native_allocator=unavailable,
                fallback_parents=(self.root,), applications_roots=(self.root / "Applications",))
            second = installer.create_staging_directory(self.installed, native_allocator=unavailable,
                fallback_parents=(self.root,), applications_roots=(self.root / "Applications",))
        self.assertNotEqual(first, second)
        for path in (first, second):
            self.assertTrue(path.is_relative_to(self.root))
            self.assertFalse(path.is_relative_to(self.installed.parent))
            self.assertEqual(path.stat().st_dev, self.installed.parent.stat().st_dev)
            path.rmdir()

    def test_no_safe_fallback_refuses(self):
        def unavailable(installed):
            raise RuntimeError("native failed")
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaisesRegex(RuntimeError, "No safe temporary directory"):
                installer.create_staging_directory(self.installed, native_allocator=unavailable,
                    fallback_parents=(self.installed.parent,),
                    applications_roots=(self.root / "Applications",))
        self.assertEqual((self.installed / "version").read_text(), "old")

    def test_external_installed_replacement_is_preserved(self):
        foreign = self.root / "foreign.app"
        foreign.mkdir()
        (foreign / "version").write_text("foreign")
        def verify(app):
            app.rename(self.root / "displaced-candidate.app")
            foreign.rename(app)
            raise RuntimeError("external change")
        with self.assertRaisesRegex(RuntimeError, "changed externally"):
            self.install(verify)
        self.assertEqual((self.installed / "version").read_text(), "foreign")
        self.assertEqual((self.work / "outgoing.app/version").read_text(), "old")

    def interrupt(self, phase):
        # A real process exit releases the flock while preserving the transaction's actual files.
        pid = os.fork()
        if pid == 0:
            try:
                if phase == "verified":
                    installer.clean_transaction = lambda *args: os._exit(73)
                self.install(verify=lambda app: os._exit(73) if phase == "placed" else None,
                             prepare=lambda: os._exit(73) if phase == "staged" else None)
            except BaseException:
                os._exit(74)
            os._exit(75)
        _, status = os.waitpid(pid, 0)
        self.assertEqual(os.waitstatus_to_exitcode(status), 73)

    def test_interrupted_before_swap_cleans_recorded_staging_on_next_run(self):
        self.interrupt("staged")
        with self.assertRaisesRegex(RuntimeError, "Interrupted installation reconciled"):
            self.install()
        self.assertEqual((self.installed / "version").read_text(), "old")
        self.assertFalse(self.staging.exists())
        self.assertEqual(json.loads(self.record.read_text()), {})
        self.install()
        self.assertEqual((self.installed / "version").read_text(), "new")

    def test_interrupted_unverified_swap_restores_original_on_next_run(self):
        self.interrupt("placed")
        with self.assertRaisesRegex(RuntimeError, "Interrupted installation reconciled"):
            self.install()
        self.assertEqual((self.installed / "version").read_text(), "old")
        self.assertEqual(self.events, ["old"])
        self.assertFalse(self.staging.exists())

    def test_interrupted_verified_install_only_cleans_outgoing_copy(self):
        self.interrupt("verified")
        with self.assertRaisesRegex(RuntimeError, "Interrupted installation reconciled"):
            self.install()
        self.assertEqual((self.installed / "version").read_text(), "new")
        self.assertFalse(self.staging.exists())

    def test_reentry_refuses_when_original_or_installed_identity_changed(self):
        self.interrupt("placed")
        outgoing = self.work / "outgoing.app"
        outgoing.rename(self.root / "original-moved.app")
        shutil.copytree(self.root / "original-moved.app", outgoing)
        with self.assertRaisesRegex(RuntimeError, "changed externally"):
            self.install()
        self.assertEqual((self.installed / "version").read_text(), "new")
        self.assertTrue(self.record.read_text())

    def test_missing_original_never_deletes_last_remaining_installed_app(self):
        self.interrupt("placed")
        (self.work / "outgoing.app").rename(self.root / "original-moved.app")
        with self.assertRaisesRegex(RuntimeError, "changed externally"):
            self.install()
        self.assertEqual((self.installed / "version").read_text(), "new")
        self.assertTrue(self.record.read_text())

    def test_interruption_after_owned_work_removed_keeps_foreign_root_files(self):
        self.interrupt("verified")
        state = json.loads(self.record.read_text())
        shutil.rmtree(self.work)
        foreign = self.staging / "foreign.txt"
        foreign.write_text("keep")
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaisesRegex(RuntimeError, "Interrupted installation reconciled"):
                self.install()
        self.assertEqual(foreign.read_text(), "keep")
        self.assertEqual((self.installed / "version").read_text(), "new")
        self.assertEqual(json.loads(self.record.read_text()), {})

    def test_interrupted_foreign_current_app_is_not_stopped(self):
        self.interrupt("placed")
        self.installed.rename(self.root / "displaced-incoming.app")
        foreign = self.root / "external.app"
        foreign.mkdir()
        (foreign / "version").write_text("foreign")
        foreign.rename(self.installed)
        with self.assertRaisesRegex(RuntimeError, "changed externally"):
            self.install(prepare=lambda: self.fail("must not stop a foreign app"))
        self.assertEqual((self.installed / "version").read_text(), "foreign")
        self.assertEqual((self.work / "outgoing.app/version").read_text(), "old")

    def test_interrupted_partial_copy_is_preserved_as_unknown(self):
        pid = os.fork()
        if pid == 0:
            def partial_copy(source, target):
                target.mkdir()
                (target / "partial").write_text("incomplete")
                os._exit(73)
            self.install(copy=partial_copy)
            os._exit(74)
        _, status = os.waitpid(pid, 0)
        self.assertEqual(os.waitstatus_to_exitcode(status), 73)
        with self.assertRaisesRegex(RuntimeError, "Unrecorded copy preserved"):
            self.install(prepare=lambda: self.fail("must not prepare"))
        self.assertEqual((self.installed / "version").read_text(), "old")
        self.assertEqual((self.work / self.installed.name / "partial").read_text(), "incomplete")

    def test_live_transaction_lock_refuses_another_installer(self):
        def verify(app):
            with self.assertRaises(BlockingIOError):
                self.install()
        self.install(verify)
        self.assertEqual((self.installed / "version").read_text(), "new")

    @unittest.skipUnless(sys.platform == "darwin", "Foundation is macOS-only")
    def test_actual_native_allocator_uses_destination_volume_outside_applications(self):
        roots = (Path("/Applications"), Path.home() / "Applications", self.installed.parent)
        allocated = installer.create_staging_directory(self.installed, fallback_parents=(),
                                                       applications_roots=roots)
        try:
            self.assertTrue(allocated.is_absolute())
            self.assertTrue(allocated.is_dir())
            self.assertEqual(allocated.stat().st_dev, self.installed.parent.stat().st_dev)
            self.assertFalse(any(allocated.resolve().is_relative_to(root.resolve()) for root in roots))
            controlled = allocated / "fixture.noindex"
            controlled.mkdir()
            controlled.rmdir()
        finally:
            allocated.rmdir()



class AppBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory(suffix=".noindex")
        self.root = Path(self.scratch.name).resolve()
        self.candidate = self.root / "candidate.app"
        self.installed = self.root / "Applications" / (installer.APP_NAME + ".app")
        self.staging = self.root / "replacement"
        self.commands = []
        for app, value in [(self.candidate, "new"), (self.installed, "old")]:
            (app / "Contents/MacOS").mkdir(parents=True)
            (app / "Contents/MacOS" / installer.EXECUTABLE).write_text(value)
            (app / "Contents/MacOS" / installer.EXECUTABLE).chmod(0o700)
            import plistlib
            with (app / "Contents/Info.plist").open("wb") as output:
                plistlib.dump({"CFBundleIdentifier": installer.BUNDLE_ID,
                              "CFBundleExecutable": installer.EXECUTABLE}, output)

    def tearDown(self):
        self.scratch.cleanup()

    def invoke(self, reject=None):
        def command(args, **kwargs):
            args = [str(arg) for arg in args]
            self.commands.append(args)
            if reject and reject(args):
                raise installer.subprocess.CalledProcessError(1, args, "fixture refusal")
            if args[0] == "/bin/ps":
                return ""
            if args[0] == "/usr/bin/ditto":
                for arg in args[1:]:
                    self.assertTrue(Path(arg).resolve().is_relative_to(self.root))
                shutil.copytree(args[1], args[2])
                return ""
            if "--verbose=4" in args:
                return "TeamIdentifier=FIXTURETEAM"
            if "-r-" in args:
                return "designated => fixture requirement"
            if args[0] != "/usr/bin/codesign":
                self.fail("Unexpected external command: " + str(args))
            return ""
        def allocate(target):
            self.assertEqual(target, self.installed)
            self.staging.mkdir()
            return self.staging
        with patch.object(installer, "INSTALLED_PATH", str(self.installed)), \
             patch.object(Path, "home", return_value=self.root / "home"), \
             patch.object(installer.subprocess, "check_output", side_effect=command), \
             patch.object(installer, "create_staging_directory", side_effect=allocate), \
             patch.object(installer.os, "kill", side_effect=AssertionError("No live process may be signalled")):
            with contextlib.redirect_stdout(io.StringIO()):
                installer.main(self.candidate)

    def test_main_validates_existing_and_staged_signature_before_install(self):
        self.invoke()
        self.assertEqual((self.installed / "Contents/MacOS" / installer.EXECUTABLE).read_text(), "new")
        copy_index = next(i for i, args in enumerate(self.commands) if args[0] == "/usr/bin/ditto")
        self.assertTrue(any(str(self.installed) in args and "--verify" in args for args in self.commands[:copy_index]))
        self.assertTrue(any("-R=fixture requirement" in args for args in self.commands))
        self.assertFalse(self.staging.exists())

    def test_existing_signature_failure_keeps_original_before_copy(self):
        with self.assertRaises(installer.subprocess.CalledProcessError):
            self.invoke(reject=lambda args: "--verify" in args and str(self.installed) in args)
        self.assertFalse(any(args[0] == "/usr/bin/ditto" for args in self.commands))
        self.assertEqual((self.installed / "Contents/MacOS" / installer.EXECUTABLE).read_text(), "old")

    def test_staged_signature_failure_keeps_original(self):
        with self.assertRaises(installer.subprocess.CalledProcessError):
            self.invoke(reject=lambda args: "--verify" in args and any(str(self.staging) in arg for arg in args))
        self.assertEqual((self.installed / "Contents/MacOS" / installer.EXECUTABLE).read_text(), "old")
        self.assertFalse(self.staging.exists())

    def test_shell_caller_only_builds_its_candidate_and_invokes_one_helper(self):
        import subprocess
        project = Path(__file__).parents[1]
        fixture = self.root / "caller"
        (fixture / "scripts").mkdir(parents=True)
        caller = fixture / 'scripts/install-mac-app.sh'
        caller.write_text((project / 'scripts/install-mac-app.sh').read_text())
        build = fixture / 'scripts/build-mac-app.sh'
        build.write_text("#!/bin/sh\nprintf built > built-receipt\n")
        build.chmod(0o700)
        helper = fixture / "scripts/install-app.py"
        helper.write_text("import pathlib, sys\npathlib.Path('helper-args').write_text('\\n'.join(sys.argv))\n")
        result = subprocess.run(['/bin/bash', str(caller)], cwd=fixture,
                                text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((fixture / "built-receipt").read_text(), "built")
        self.assertEqual((fixture / "helper-args").read_text().splitlines(),
                         ["scripts/install-app.py", str(fixture / 'dist/Agent Swarm Management.app')])


if __name__ == "__main__":
    unittest.main()
