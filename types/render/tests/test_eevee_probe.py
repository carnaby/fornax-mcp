"""probe_eevee against a fake Blender: a Python script run through make_args (spec 15 § 3.1)."""
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from render_lib import eevee_probe_args, probe_eevee, remove_tree  # noqa: E402


def alive(pid):
    """Whether the process runs (a zombie on Linux counts as gone)."""
    if os.name == "nt":
        r = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True)
        return str(pid) in r.stdout.split()
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8") as f:
            return f.read().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return True


class Probe(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="fornax-probe-test-")
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.seen = []  # the out_dir every run got
        # The probe's temp dir is this test's: its folders and its sweep never touch the system's temp dir.
        self.tmp = os.path.join(self.dir, "tmp")
        os.mkdir(self.tmp)
        patcher = mock.patch("tempfile.tempdir", self.tmp)
        patcher.start()
        self.addCleanup(patcher.stop)

    def folder(self, *parts, age_s=0):
        """A folder in the probe's temp dir, its mtime age_s in the past."""
        path = os.path.join(self.tmp, *parts)
        os.makedirs(path)
        Path(path, "stdout.txt").write_text("x")
        then = time.time() - age_s
        os.utime(path, (then, then))
        return path

    def fake(self, body):
        """A fake Blender: the script gets the probe's folder as argv[1] and this test's folder as argv[2]."""
        path = os.path.join(self.dir, "fake_blender.py")
        with open(path, "w", encoding="utf-8", newline="") as f:
            f.write(textwrap.dedent(body))

        def make_args(blender, script, out_dir):
            self.seen.append(out_dir)
            return [sys.executable, path, out_dir, self.dir]
        return make_args

    def assertProbeFolderGone(self):
        self.assertEqual(len(self.seen), 1)
        self.assertFalse(os.path.exists(self.seen[0]))

    def test_the_arguments(self):
        self.assertEqual(eevee_probe_args("blender", "probe.py", "tmp"),
                         ["blender", "-b", "--factory-startup", "--disable-autoexec", "--python-exit-code", "1", "--python", "probe.py", "--", "tmp"])

    def test_a_passing_probe_gives_the_backend(self):
        make_args = self.fake("""
            import os, sys
            open(os.path.join(sys.argv[1], "probe.png"), "wb").write(b"x")
            print("Blender 5.2.2")
            print("fornax-eevee: OPENGL")
        """)
        self.assertEqual(probe_eevee("blender", "probe.py", make_args=make_args), ("OPENGL", None))
        self.assertProbeFolderGone()

    def test_a_crash_is_a_reason_not_an_exception(self):
        make_args = self.fake("""
            import os
            print("fornax-eevee: OPENGL", flush=True)
            os.abort()
        """)
        backend, reason = probe_eevee("blender", "probe.py", make_args=make_args)
        self.assertIsNone(backend)
        self.assertRegex(reason, r"^the test render ended with exit code -?\d+$")
        self.assertNotIn("exit code 0", reason)
        self.assertProbeFolderGone()

    def test_a_failing_probe_names_the_last_line_of_its_stderr(self):
        """fornax doctor shows the reason: "failed to create GPU context" says more than an exit code."""
        make_args = self.fake("""
            import sys
            sys.stderr.write("Read blend: factory startup\\n")
            sys.stderr.write("Error:\\tfailed to create GPU context\\x07\\n\\n   \\n")
            sys.exit(1)
        """)
        self.assertEqual(probe_eevee("blender", "probe.py", make_args=make_args),
                         (None, "the test render ended with exit code 1: Error: failed to create GPU context"))
        self.assertProbeFolderGone()

    def test_the_stderr_part_of_the_reason_is_short_and_names_no_probe_folder(self):
        make_args = self.fake("""
            import os, sys
            sys.stderr.write("x" * 100000 + "\\n")
            sys.stderr.write("cannot write " + os.path.join(sys.argv[1], "probe.png") + " " + "y" * 1000 + "\\n")
            sys.exit(5)
        """)
        backend, reason = probe_eevee("blender", "probe.py", make_args=make_args)
        self.assertIsNone(backend)
        self.assertTrue(reason.startswith("the test render ended with exit code 5: cannot write <probe folder>"), reason)
        self.assertTrue(reason.endswith("y..."), reason)
        self.assertLessEqual(len(reason), 220)
        self.assertNotIn(self.seen[0], reason)
        self.assertNotIn("\n", reason)
        self.assertProbeFolderGone()

    def test_a_crash_file_line_is_not_the_reason_and_the_temp_folder_is_not_named(self):
        """Blender's last line after a crash names its crash file in the temp folder: the line before it says why, and
        the temp folder (with the user's name in it) is never shown."""
        make_args = self.fake("""
            import os, sys
            temp = os.path.dirname(sys.argv[1])
            sys.stderr.write("cannot open " + os.path.join(temp, "cache") + "\\n")
            sys.stderr.write("Writing: " + os.path.join(temp, "blender.crash.txt") + "\\n")
            sys.exit(11)
        """)
        backend, reason = probe_eevee("blender", "probe.py", make_args=make_args)
        self.assertIsNone(backend)
        self.assertEqual(reason, "the test render ended with exit code 11: cannot open " + os.path.join("<temp>", "cache"))
        self.assertProbeFolderGone()

    def test_the_probe_uses_its_temp_dir(self):
        probe_eevee("blender", "probe.py", make_args=self.fake("print('fornax-eevee: OPENGL')"))
        self.assertEqual(os.path.dirname(self.seen[0]), self.tmp)
        self.assertTrue(os.path.basename(self.seen[0]).startswith("fornax-eevee-"))

    def test_stale_probe_folders_are_swept_before_the_probe(self):
        """A killed caller never removes its probe folder: the next probe removes those older than an hour."""
        stale = self.folder("fornax-eevee-stale1", age_s=2 * 3600)
        stale_too = self.folder("fornax-eevee-stale2", age_s=3601 + 60)
        fresh = self.folder("fornax-eevee-fresh", age_s=60)  # a probe running now is at most 60 s old
        other = self.folder("fornax-other-old", age_s=2 * 3600)
        deep = self.folder("nested", "fornax-eevee-deep", age_s=2 * 3600)
        old_file = os.path.join(self.tmp, "fornax-eevee-file")
        Path(old_file).write_text("x")
        os.utime(old_file, (time.time() - 2 * 3600,) * 2)
        swept = []

        def make_args(blender, script, out_dir):
            swept.append(not os.path.exists(stale) and not os.path.exists(stale_too))
            return self.fake("print('fornax-eevee: OPENGL')")(blender, script, out_dir)
        self.assertEqual(probe_eevee("blender", "probe.py", make_args=make_args), ("OPENGL", None))
        self.assertEqual(swept, [True])  # before the probe's own folder was used
        for path in (fresh, other, deep, old_file):
            self.assertTrue(os.path.exists(path), path)

    @unittest.skipUnless(os.name == "nt", "only Windows refuses to remove an open file")
    def test_a_held_stale_folder_is_skipped_at_once(self):
        stale = self.folder("fornax-eevee-held", age_s=2 * 3600)
        held = open(os.path.join(stale, "held.txt"), "w")
        self.addCleanup(held.close)
        started = time.monotonic()
        self.assertEqual(probe_eevee("blender", "probe.py", make_args=self.fake("print('fornax-eevee: OPENGL')")), ("OPENGL", None))
        self.assertLess(time.monotonic() - started, 4)  # no wait of remove_tree's 5 s for a folder in use
        self.assertTrue(os.path.exists(os.path.join(stale, "held.txt")))

    def test_exit_0_without_the_line_gives_no_result(self):
        make_args = self.fake("""
            print("Blender 5.2.2")
        """)
        self.assertEqual(probe_eevee("blender", "probe.py", make_args=make_args), (None, "the test render gave no result"))
        self.assertProbeFolderGone()

    def test_a_hang_is_cut_off_and_the_whole_tree_is_killed(self):
        """The grandchild holds a file of the probe's folder open: on Windows the folder cannot go before the tree is
        killed, and the handle can outlive the kill for a moment, which is what remove_tree retries for."""
        make_args = self.fake("""
            import os, subprocess, sys, time
            held = os.path.join(sys.argv[1], "held.txt")
            hold = "import sys, time; f = open(sys.argv[1], 'w'); f.write('x'); f.flush(); open(sys.argv[1] + '.ready', 'w').close(); time.sleep(120)"
            child = subprocess.Popen([sys.executable, "-c", hold, held])
            deadline = time.monotonic() + 20
            while not os.path.exists(held + ".ready") and time.monotonic() < deadline:
                time.sleep(0.02)
            try:
                os.remove(held)
                locked = "no"
            except OSError:
                locked = "yes"
            open(os.path.join(sys.argv[2], "locked.txt"), "w").write(locked)
            open(os.path.join(sys.argv[2], "child.pid"), "w").write(str(child.pid))
            print("fornax-eevee: OPENGL", flush=True)
            time.sleep(120)
        """)
        started = time.monotonic()
        result = probe_eevee("blender", "probe.py", timeout_s=5, make_args=make_args)
        self.assertEqual(result, (None, "the test render did not finish within 5 s"))
        self.assertLess(time.monotonic() - started, 30)
        if os.name == "nt":  # the grandchild's open file really blocked removing the folder
            self.assertEqual(Path(self.dir, "locked.txt").read_text(), "yes")
        child = int(Path(self.dir, "child.pid").read_text())
        deadline = time.monotonic() + 10
        while alive(child) and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertFalse(alive(child))
        self.assertProbeFolderGone()

    @unittest.skipUnless(os.name == "nt", "only Windows refuses to remove an open file")
    def test_remove_tree_retries_while_a_file_is_held(self):
        folder = os.path.join(self.dir, "probe")
        os.mkdir(folder)
        held = open(os.path.join(folder, "held.txt"), "w")
        self.addCleanup(held.close)
        release = threading.Timer(0.5, held.close)
        release.start()
        self.addCleanup(release.cancel)
        started = time.monotonic()
        self.assertTrue(remove_tree(folder, wait_s=5.0))
        self.assertGreaterEqual(time.monotonic() - started, 0.4)  # it failed at first and retried
        self.assertFalse(os.path.exists(folder))

    @unittest.skipUnless(os.name == "nt", "only Windows refuses to remove an open file")
    def test_remove_tree_gives_up_after_its_wait_without_raising(self):
        folder = os.path.join(self.dir, "probe")
        os.mkdir(folder)
        held = open(os.path.join(folder, "held.txt"), "w")
        self.addCleanup(held.close)
        self.assertFalse(remove_tree(folder, wait_s=0.3))
        self.assertTrue(os.path.exists(os.path.join(folder, "held.txt")))

    def test_a_killed_caller_takes_the_probe_with_it(self):
        """The worker ends a job or a check by its process group (Linux) or its tree (Windows), never by the probe's
        own limit: the probe must be inside, or a hanging one keeps the GPU after a cancel."""
        fake = os.path.join(self.dir, "fake_blender.py")
        with open(fake, "w", encoding="utf-8", newline="") as f:
            f.write(textwrap.dedent("""
                import os, sys, time
                open(os.path.join(sys.argv[2], "fake.pid"), "w").write(str(os.getpid()))
                time.sleep(120)
            """))
        caller = os.path.join(self.dir, "caller.py")
        with open(caller, "w", encoding="utf-8", newline="") as f:
            f.write(textwrap.dedent("""
                import sys, tempfile
                scripts, fake, here, tmp = sys.argv[1:5]
                tempfile.tempdir = tmp  # the test's temp dir: the probe's folder and its sweep stay inside it
                sys.path.insert(0, scripts)
                from render_lib import probe_eevee
                probe_eevee("blender", "probe.py", timeout_s=120, make_args=lambda b, s, out: [sys.executable, fake, out, here])
            """))
        scripts = str(Path(__file__).resolve().parent.parent / "scripts")
        # Like the worker runs a tool: its own process group on Linux, a plain child on Windows.
        parent = subprocess.Popen([sys.executable, caller, scripts, fake, self.dir, self.tmp], start_new_session=os.name != "nt")

        def kill_caller():
            if os.name == "nt":
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(parent.pid)], capture_output=True)
            else:
                try:
                    os.killpg(parent.pid, signal.SIGKILL)
                except OSError:
                    pass
            parent.wait()
        self.addCleanup(kill_caller)  # also when the test fails before its own kill
        pid_file = Path(self.dir, "fake.pid")
        deadline = time.monotonic() + 20
        while not (pid_file.exists() and pid_file.read_text()) and time.monotonic() < deadline:
            time.sleep(0.05)
        probe = int(pid_file.read_text())
        kill_caller()
        deadline = time.monotonic() + 10
        while alive(probe) and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertFalse(alive(probe))
        # The killed caller never removed its probe folder (a later probe sweeps it): it is in the test's temp dir,
        # never in the system's, and the test removes it.
        left = [name for name in os.listdir(self.tmp) if name.startswith("fornax-eevee-")]
        self.assertEqual(len(left), 1, left)
        self.assertTrue(remove_tree(os.path.join(self.tmp, left[0])))

    def test_an_unwritable_temp_folder_is_a_reason_not_an_exception(self):
        """The check must still succeed for Cycles: a probe without a folder only means Eevee unavailable."""
        denied = PermissionError(13, "Permission denied", "/var/lib/fornax-test/tmp")
        with mock.patch("render_lib.tempfile.mkdtemp", side_effect=denied):
            backend, reason = probe_eevee("blender", "probe.py", make_args=self.fake("print('fornax-eevee: OPENGL')"))
        self.assertIsNone(backend)
        self.assertEqual(reason, "no temporary folder for the test render (PermissionError)")
        self.assertEqual(self.seen, [])  # Blender never started

    def test_a_blender_that_does_not_exist(self):
        missing = os.path.join(self.dir, "no-such-blender")
        backend, reason = probe_eevee(missing, "probe.py")
        self.assertIsNone(backend)
        self.assertEqual(reason, "Blender does not run (FileNotFoundError)")
        self.assertNotIn(self.dir, reason)


if __name__ == "__main__":
    unittest.main()
