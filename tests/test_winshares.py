#!/usr/bin/env python3
"""Unit tests of the shared folders in Windows (sonavm/winshares.py),
with a stand-in guest agent. No libvirt, no GTK, no Windows.

    python3 -I tests/test_winshares.py

If PowerShell (pwsh) is on PATH, the script for Windows is also run
through PowerShell's own parser, so a syntax error is found here and
not in a Windows machine.
"""
import base64
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from sonavm import machinexml as mx  # noqa: E402
from sonavm import winshares as ws  # noqa: E402


def machine(os_type="windows11", shares=(), driver="virtiofs"):
    root = mx.new_machine({"name": "Win", "arch": "x86_64", "virt_type": "kvm", "emulator": "/bin/qemu",
                           "memory": 4096, "vcpus": 2, "os": os_type, "disk": "/d/w.qcow2", "iso": None})
    for tag in shares:
        mx.add_filesystem(root, f"/home/k/{tag}", tag, driver)
    return root


class Guest:
    """A stand-in Windows guest agent: files, and programs that end at
    once with the exit code and output chosen for them."""

    def __init__(self):
        self.files = {}
        self.ran = []
        self.handles = {}
        self.up = True
        self.exit_code = 0

    def command(self, domain, text, timeout, flags):
        if not self.up:
            raise ws.LibvirtError("Guest agent is not responding")
        request = json.loads(text)
        name, args = request["execute"], request.get("arguments", {})
        if name == "guest-ping":
            result = {}
        elif name == "guest-exec":
            self.ran.append([args["path"]] + args["arg"])
            result = {"pid": len(self.ran)}
        elif name == "guest-exec-status":
            result = {"exited": True, "exitcode": self.exit_code,
                      "out-data": base64.b64encode(b"ok").decode()}
        elif name == "guest-file-open":
            if "r" in args["mode"] and args["path"] not in self.files:
                raise ws.LibvirtError("No such file")
            handle = len(self.handles) + 100
            self.handles[handle] = args["path"]
            if "w" in args["mode"]:
                self.files[args["path"]] = b""
            result = handle
        elif name == "guest-file-write":
            data = base64.b64decode(args["buf-b64"])
            self.files[self.handles[args["handle"]]] += data
            result = {"count": len(data), "eof": False}
        elif name == "guest-file-read":
            data = self.files[self.handles[args["handle"]]][:args["count"]]
            result = {"count": len(data), "buf-b64": base64.b64encode(data).decode(), "eof": True}
        elif name == "guest-file-close":
            self.handles.pop(args["handle"])
            result = {}
        else:
            raise AssertionError(name)
        return json.dumps({"return": result})

    def decoded_scripts(self):
        """The PowerShell texts that were run with -EncodedCommand."""
        return [base64.b64decode(cmd[-1]).decode("utf-16-le") for cmd in self.ran if "-EncodedCommand" in cmd]


class Conn:
    def __init__(self, domain):
        self.domain = domain

    def defineXML(self, text):
        self.domain.xml = text
        return self.domain


class Domain:
    def __init__(self, root, active=True, name="Win"):
        self.xml = mx.to_string(root)
        self.active = active
        self._name = name

    def XMLDesc(self, flags=0):
        return self.xml

    def UUIDString(self):
        return mx.parse(self.xml).findtext("uuid")

    def name(self):
        return self._name

    def isActive(self):
        return self.active

    def connect(self):
        return Conn(self)

    def root(self):
        return mx.parse(self.xml)


class FakeQemu:
    def __init__(self, guest):
        self.qemuAgentCommand = guest.command


class WithGuest(unittest.TestCase):
    def setUp(self):
        self.guest = Guest()
        self.saved = ws.libvirt_qemu
        ws.libvirt_qemu = FakeQemu(self.guest)

    def tearDown(self):
        ws.libvirt_qemu = self.saved


class NeedsSetup(unittest.TestCase):
    def test_adding_a_folder_to_windows(self):
        self.assertTrue(ws.needs_setup(machine(), machine(shares=["music"])))
        self.assertTrue(ws.needs_setup(machine("windows"), machine("windows", shares=["music"])))

    def test_removing_a_folder_from_windows(self):
        self.assertTrue(ws.needs_setup(machine(shares=["music", "docs"]), machine(shares=["music"])))

    def test_nothing_changed(self):
        self.assertFalse(ws.needs_setup(machine(shares=["music"]), machine(shares=["music"])))
        self.assertFalse(ws.needs_setup(machine(), machine()))

    def test_not_windows(self):
        self.assertFalse(ws.needs_setup(machine("linux"), machine("linux", shares=["music"])))

    def test_9p_is_left_out(self):
        self.assertFalse(ws.needs_setup(machine(), machine(shares=["old"], driver="9p")))
        self.assertEqual(ws.tags(machine(shares=["old"], driver="9p")), [])

    def test_becoming_windows_with_a_folder(self):
        self.assertTrue(ws.needs_setup(machine("other", shares=["music"]), machine(shares=["music"])))

    def test_mark(self):
        root = machine()
        self.assertFalse(ws.pending(root))
        ws.set_pending(root)
        self.assertTrue(ws.pending(root))
        self.assertTrue(ws.pending(mx.parse(mx.to_string(root))))
        ws.set_pending(root, False)
        self.assertFalse(ws.pending(root))
        self.assertTrue(mx.is_managed(root))


class Script(unittest.TestCase):
    def test_fills_everything_in(self):
        text = ws.guest_script(["music", "my-docs.2"], "abc123")
        self.assertIn("$Run = 'abc123'", text)
        self.assertIn("$Tags = @('music', 'my-docs.2')", text)
        self.assertIn(ws.WINFSP_API, text)
        self.assertIn(ws.TOOLS_URL, text)
        self.assertIn("Unregister-ScheduledTask -TaskName 'Sona shared folders'", text)
        self.assertNotIn("__", text)
        self.assertEqual(text.count("\r\n"), text.count("\n"))
        text.encode("ascii")

    def test_no_folders(self):
        self.assertIn("$Tags = @()", ws.guest_script([], "r"))

    def test_refuses_a_bad_share_name(self):
        with self.assertRaises(ValueError):
            ws.guest_script(["x'; Remove-Item C:\\ -Recurse"], "r")

    def test_downloads_are_checked(self):
        text = ws.guest_script(["music"], "r")
        self.assertIn("Get-AuthenticodeSignature", text)
        self.assertIn("if (-not (Signed $msi))", text)
        self.assertIn("$head[0] -ne 0x4D -or $head[1] -ne 0x5A", text)
        # Fedora's server answers PowerShell's browser-like user agent
        # with a page that checks for robots.
        self.assertIn("-OutFile $file -TimeoutSec 900 -UserAgent 'sona-virtual-machines'", text)

    def test_status_lines(self):
        self.assertEqual(ws.parse_status("r1 done The shared folders are ready: music is drive Z:.\r\n", "r1"),
                         ("done", "The shared folders are ready: music is drive Z:."))
        self.assertEqual(ws.parse_status("\ufeffr1 working Installing WinFsp.", "r1"),
                         ("working", "Installing WinFsp."))
        self.assertIsNone(ws.parse_status("r0 done old run", "r1"))
        self.assertIsNone(ws.parse_status("r1 sleeping", "r1"))
        self.assertIsNone(ws.parse_status("", "r1"))

    def test_progress_records_are_left_out(self):
        text = ("Automatic Running True\r\n#< CLIXML\r\n<Objs Version=\"1.1.0.1\"><Obj S=\"progress\">"
                "</Obj></Objs>")
        self.assertEqual(ws.clean_output(text), "Automatic Running True")

    def test_encoded_command(self):
        self.assertEqual(base64.b64decode(ws.encode_powershell("'ok'")).decode("utf-16-le"), "'ok'")

    @unittest.skipUnless(shutil.which("pwsh"), "PowerShell (pwsh) is not installed")
    def test_powershell_parses_both_scripts(self):
        with tempfile.TemporaryDirectory() as folder:
            files = []
            for index, text in enumerate([ws.guest_script(["music", "docs"], "r"), ws.task_script()]):
                path = Path(folder, f"s{index}.ps1")
                path.write_text(text)
                files.append(str(path))
            check = ("$bad = 0; foreach ($f in $args) { $e = $null; "
                     "[void][System.Management.Automation.Language.Parser]::ParseFile($f, [ref]$null, [ref]$e); "
                     "foreach ($x in $e) { Write-Output \"$f $($x.Extent.StartLineNumber): $($x.Message)\"; $bad++ } }; "
                     "exit $bad")
            checker = Path(folder, "check.ps1")
            checker.write_text(check)
            done = subprocess.run(["pwsh", "-NoProfile", "-NonInteractive", "-File", str(checker)] + files,
                                  capture_output=True, text=True)
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)


class Agent(WithGuest):
    def test_push_writes_the_script_and_starts_the_task(self):
        domain = Domain(machine(shares=["music"]))
        run = ws.push(domain, ["music"])
        script = self.guest.files[ws.SCRIPT_PATH].decode("ascii")
        self.assertIn(f"$Run = '{run}'", script)
        self.assertIn("$Tags = @('music')", script)
        texts = self.guest.decoded_scripts()
        self.assertEqual(len(texts), 2)
        self.assertIn("C:\\ProgramData\\Sona", texts[0])
        self.assertIn("Register-ScheduledTask -TaskName 'Sona shared folders'", texts[1])
        self.assertIn("-AtStartup", texts[1])
        self.assertIn(ws.SCRIPT_PATH, texts[1])
        self.assertIn("'SYSTEM'", texts[1])

    def test_a_big_script_goes_in_pieces(self):
        domain = Domain(machine())
        ws.write_file(domain, "C:\\big", b"x" * (ws.CHUNK * 2 + 5))
        self.assertEqual(len(self.guest.files["C:\\big"]), ws.CHUNK * 2 + 5)

    def test_push_fails_plainly(self):
        self.guest.exit_code = 1
        with self.assertRaises(ws.AgentError):
            ws.push(Domain(machine()), ["music"])

    def test_status_reads_the_file(self):
        domain = Domain(machine())
        self.assertIsNone(ws.status(domain, "r1"))
        self.guest.files[ws.STATUS_PATH] = b"r1 restart Shut the machine down and start it again.\r\n"
        self.assertEqual(ws.status(domain, "r1")[0], "restart")
        self.guest.up = False
        self.assertIsNone(ws.status(domain, "r1"))

    def test_agent_answers(self):
        domain = Domain(machine())
        self.assertTrue(ws.agent_answers(domain))
        self.guest.up = False
        self.assertFalse(ws.agent_answers(domain))


class Watching(WithGuest):
    def setUp(self):
        super().setUp()
        self.now = 0.0
        self.watcher = ws.Watcher(clock=lambda: self.now)

    def windows(self, shares=("music",), pending=True, **kw):
        root = machine(shares=shares)
        if pending:
            ws.set_pending(root)
        return Domain(root, **kw)

    def test_whole_run(self):
        domain = self.windows()
        events = self.watcher.step([domain])
        self.assertEqual([e[0] for e in events], ["started"])
        self.assertIn("WinFsp", events[0][1])
        run = self.watcher.jobs[domain.UUIDString()]["run"]
        self.assertEqual(self.watcher.step([domain]), [])
        self.guest.files[ws.STATUS_PATH] = f"{run} working Downloading WinFsp 2.1.".encode()
        self.assertEqual(self.watcher.step([domain]), [("working", "Win: Downloading WinFsp 2.1.")])
        self.assertEqual(self.watcher.step([domain]), [])
        # The guest tools restart the guest agent: no answer for a while.
        self.guest.up = False
        self.assertEqual(self.watcher.step([domain]), [])
        self.guest.up = True
        self.guest.files[ws.STATUS_PATH] = f"{run} done The shared folders are ready: music is drive Z:.".encode()
        self.assertEqual(self.watcher.step([domain]),
                         [("done", "Win: The shared folders are ready: music is drive Z:.")])
        self.assertFalse(ws.pending(domain.root()))
        self.assertEqual(self.watcher.step([domain]), [])
        self.assertEqual(len(self.guest.decoded_scripts()), 2)

    def test_restart_and_failure_end_the_wait(self):
        for state, word in (("restart", "Win: "), ("failed", "could not be set up")):
            domain = self.windows()
            self.watcher.step([domain])
            run = self.watcher.jobs[domain.UUIDString()]["run"]
            self.guest.files[ws.STATUS_PATH] = f"{run} {state} words".encode()
            events = self.watcher.step([domain])
            self.assertEqual(events[0][0], state)
            self.assertIn(word, events[0][1])
            self.assertFalse(ws.pending(domain.root()))

    def test_old_status_is_not_believed(self):
        domain = self.windows()
        self.guest.files[ws.STATUS_PATH] = b"oldrun done The shared folders are ready."
        self.watcher.step([domain])
        self.assertEqual(self.watcher.step([domain]), [])
        self.assertTrue(ws.pending(domain.root()))

    def test_no_guest_agent_is_said_once(self):
        domain = self.windows()
        self.guest.up = False
        self.assertEqual(self.watcher.step([domain]), [])
        self.now = ws.Watcher.TELL_AFTER + 1
        events = self.watcher.step([domain])
        self.assertEqual([e[0] for e in events], ["no-agent"])
        self.assertIn("Help, Guest tools", events[0][1])
        self.assertEqual(self.watcher.step([domain]), [])
        self.assertTrue(ws.pending(domain.root()))
        self.guest.up = True
        self.assertEqual([e[0] for e in self.watcher.step([domain])], ["started"])

    def test_gives_up_after_three_failed_pushes(self):
        domain = self.windows()
        self.guest.exit_code = 5
        self.assertEqual(self.watcher.step([domain]), [])
        self.assertEqual(self.watcher.step([domain]), [])
        events = self.watcher.step([domain])
        self.assertEqual([e[0] for e in events], ["failed"])
        self.assertFalse(ws.pending(domain.root()))

    def test_gives_up_after_an_hour_of_silence(self):
        domain = self.windows()
        self.watcher.step([domain])
        self.now = ws.Watcher.GIVE_UP + 1
        events = self.watcher.step([domain])
        self.assertEqual([e[0] for e in events], ["failed"])
        self.assertFalse(ws.pending(domain.root()))

    def test_leaves_others_alone(self):
        linux = mx.new_machine({"name": "L", "arch": "x86_64", "virt_type": "kvm", "emulator": "/bin/qemu",
                                "memory": 1024, "vcpus": 1, "os": "linux", "disk": "/d/l.qcow2", "iso": None})
        ws.set_pending(linux)
        for domain in (self.windows(pending=False), self.windows(active=False), Domain(linux)):
            self.assertEqual(self.watcher.step([domain]), [])
        self.assertEqual(self.guest.ran, [])

    def test_all_folders_removed(self):
        domain = self.windows(shares=())
        events = self.watcher.step([domain])
        self.assertIn("taking the shared folder drives away", events[0][1])
        self.assertIn("$Tags = @()", self.guest.files[ws.SCRIPT_PATH].decode())


if __name__ == "__main__":
    unittest.main(verbosity=1)
