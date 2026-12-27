#!/usr/bin/env python3
"""Unit tests of ejecting the discs of a finished Windows by itself
(sonavm/firstsetup.py), with a stand-in guest agent. No libvirt, no GTK.

    python3 -I tests/test_firstsetup.py
"""
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))
from sonavm import firstsetup  # noqa: E402
from sonavm import machinexml as mx  # noqa: E402
from sonavm import winshares  # noqa: E402
from test_winshares import Domain, WithGuest  # noqa: E402

FINISHED = (b"2026-12-26T18:20:01 Installing NVDA.\r\n"
            b"2026-12-26T18:20:56 NVDA is installed and talking. It starts by itself at every sign-in.\r\n"
            b"2026-12-26T18:20:56 Finished.\r\n")


class Machine(Domain):
    """A running machine: its live XML and saved XML, snapshots, and the
    other machines of the same libvirt."""

    def __init__(self, root, others=(), snapshots=(), **kw):
        super().__init__(root, **kw)
        self.live = self.xml
        self.others = list(others)
        self.snaps = list(snapshots)
        self.updates = []

    def XMLDesc(self, flags=0):
        return self.xml if flags else self.live

    def updateDeviceFlags(self, xml, flags):
        node = mx.parse(xml)
        live = mx.parse(self.live)
        target = node.find("target").get("dev")
        old = mx.find_disk(live, target)
        mx.devices(live).remove(old)
        mx.devices(live).append(node)
        self.live = mx.to_string(live)
        self.updates.append((target, node.find("source") is None, flags))

    def listAllSnapshots(self, flags=0):
        return self.snaps

    def connect(self):
        machine = self

        class Conn:
            def defineXML(self, text):
                machine.xml = text
                return machine

            def listAllDomains(self, flags=0):
                return [machine] + machine.others
        return Conn()


class Snap:
    def __init__(self, text):
        self.text = text

    def getXMLDesc(self, flags=0):
        return self.text


class Base(WithGuest):
    def setUp(self):
        super().setUp()
        self.folder = tempfile.TemporaryDirectory()
        base = Path(self.folder.name)
        self.iso = base / "Win11_English_x64.iso"
        self.drivers = base / "virtio-win.iso"
        self.setup = base / "uuid-setup.iso"
        for path in (self.iso, self.drivers, self.setup):
            path.write_bytes(b"disc")

    def tearDown(self):
        self.folder.cleanup()
        super().tearDown()

    def machine(self, state="started", **kw):
        root = mx.new_machine({"name": "Win", "arch": "x86_64", "virt_type": "kvm", "emulator": "/bin/qemu",
                               "memory": 4096, "vcpus": 2, "os": "windows11", "disk": "/d/w.qcow2",
                               "isos": [str(self.iso), str(self.drivers), str(self.setup)]})
        mx.mark(root, unattended=state, setup_disc=str(self.setup))
        return Machine(root, **kw)


class Finishing(Base):
    def test_waits_for_the_last_line(self):
        domain = self.machine()
        self.assertFalse(firstsetup.finished(domain))
        self.guest.files[firstsetup.LOG_PATH] = FINISHED.replace(b"Finished.", b"Installing NVDA.")
        self.assertFalse(firstsetup.finished(domain))
        self.guest.files[firstsetup.LOG_PATH] = FINISHED
        self.assertTrue(firstsetup.finished(domain))
        self.guest.up = False
        self.assertFalse(firstsetup.finished(domain))

    def test_ejects_everything_and_deletes_the_setup_disc(self):
        domain = self.machine()
        self.assertEqual(len([d for d in mx.list_disks(mx.parse(domain.live), "cdrom") if d["path"]]), 3)
        ejected, disc = firstsetup.finish(domain)
        self.assertEqual(ejected, ["the Windows installer disc (Win11_English_x64.iso)",
                                   "the drivers disc (virtio-win.iso)", "the setup disc"])
        self.assertEqual(disc, "deleted")
        self.assertFalse(self.setup.exists())
        self.assertTrue(self.iso.exists() and self.drivers.exists(), "the person's own ISO files stay")
        for xml in (domain.live, domain.xml):
            drives = mx.list_disks(mx.parse(xml), "cdrom")
            self.assertEqual(len(drives), 3, "the drives stay")
            self.assertEqual([d["path"] for d in drives], ["", "", ""])
        self.assertEqual(len(domain.updates), 3)
        self.assertTrue(all(empty and flags == 1 for _t, empty, flags in domain.updates))
        root = mx.parse(domain.xml)
        self.assertEqual(mx.mark_get(root, "unattended"), "done")
        self.assertIsNone(mx.mark_get(root, "setup-disc"))
        self.assertFalse(firstsetup.waiting(root))

    def test_keeps_the_setup_disc_a_snapshot_needs(self):
        domain = self.machine(snapshots=[Snap(f"<domainsnapshot><disk file='{self.setup}'/></domainsnapshot>")])
        ejected, disc = firstsetup.finish(domain)
        self.assertEqual(disc, "kept")
        self.assertTrue(self.setup.exists())
        self.assertEqual(mx.mark_get(mx.parse(domain.xml), "setup-disc"), str(self.setup))
        self.assertIn("was kept", firstsetup.told("Win", ejected, disc))

    def test_keeps_the_setup_disc_a_clone_uses(self):
        other = self.machine(name="Clone")
        domain = self.machine(others=[other])
        self.assertEqual(firstsetup.finish(domain)[1], "kept")
        self.assertTrue(self.setup.exists())

    def test_a_machine_that_is_off_has_its_saved_settings_cleared(self):
        domain = self.machine(active=False)
        ejected, disc = firstsetup.finish(domain)
        self.assertEqual(len(ejected), 3)
        self.assertEqual(domain.updates, [])
        self.assertEqual(disc, "deleted")


class Watching(Base):
    def test_whole_run(self):
        domain = self.machine()
        watcher = firstsetup.Watcher()
        self.assertEqual(watcher.step([domain]), [])
        self.guest.files[firstsetup.LOG_PATH] = FINISHED
        events = watcher.step([domain])
        self.assertEqual([e[0] for e in events], ["done"])
        state, summary, body = events[0]
        self.assertEqual(summary, "Win: Windows setup is finished, and its discs were ejected")
        self.assertTrue(body.startswith("Ejected the Windows installer disc (Win11_English_x64.iso), "
                                        "the drivers disc (virtio-win.iso) and the setup disc. "), body)
        self.assertIn("held the Windows password, was deleted", body)
        self.assertEqual(watcher.step([domain]), [], "only once")

    def test_leaves_others_alone(self):
        self.guest.files[firstsetup.LOG_PATH] = FINISHED
        watcher = firstsetup.Watcher()
        for domain in (self.machine("done"), self.machine(None), self.machine(active=False)):
            self.assertEqual(watcher.step([domain]), [])
            self.assertTrue(self.setup.exists())

    def test_a_machine_still_pending_is_finished_too(self):
        # Its first start failed and it was started again another way.
        self.guest.files[firstsetup.LOG_PATH] = FINISHED
        domain = self.machine("pending")
        self.assertEqual([e[0] for e in firstsetup.Watcher().step([domain])], ["done"])
        self.assertFalse(self.setup.exists())

    def test_says_when_it_cannot(self):
        def broken(domain):
            raise OSError("no room")
        watcher = firstsetup.Watcher(finished=lambda d: True, finish=broken)
        events = watcher.step([self.machine()])
        self.assertEqual(events[0][0], "failed")
        self.assertEqual(events[0][1], "Win: the setup discs could not be ejected")
        self.assertIn("Settings, CD and DVD drives", events[0][2])

    def test_says_it_once_and_goes_on_trying(self):
        # The window asks every five seconds, and each event is spoken.
        tries = []

        def finish(domain):
            tries.append(domain)
            if len(tries) < 3:
                raise OSError("the tray is locked")
            return ["the setup disc"], "deleted"
        watcher = firstsetup.Watcher(finished=lambda d: True, finish=finish)
        machine = self.machine()
        self.assertEqual([[e[0] for e in watcher.step([machine])] for _ in range(3)], [["failed"], [], ["done"]])

    def test_keeps_the_setup_disc_when_it_cannot_tell(self):
        # libvirt doesn't answer about the snapshots, or the other machines.
        for what in ("snapshots", "machines"):
            domain = self.machine()

            def broken(flags=0):
                raise winshares.LibvirtError("no answer")
            if what == "snapshots":
                domain.listAllSnapshots = broken
            else:
                conn = domain.connect()
                conn.listAllDomains = broken
                domain.connect = lambda conn=conn: conn
            self.assertEqual(firstsetup.finish(domain)[1], "kept", what)
            self.assertTrue(self.setup.exists(), what)

    def test_names_when_some_discs_were_taken_out_already(self):
        domain = self.machine()
        root = mx.parse(domain.xml)
        for drive in mx.list_disks(root, "cdrom")[:2]:
            mx.set_media(root, drive["target"], None)
        domain.xml = domain.live = mx.to_string(root)
        ejected, disc = firstsetup.finish(domain)
        self.assertEqual(ejected, ["the setup disc"])
        self.assertEqual(firstsetup.notice("Win", ejected, disc)[1],
                         "Ejected the setup disc. The setup disc, which held the Windows password, was deleted.")
        self.assertEqual(firstsetup.notice("Win", [], None),
                         ("Win: Windows setup is finished", "No disc was in its drives."))

    def test_spoken_list(self):
        self.assertEqual(firstsetup.spoken_list(["a"]), "a")
        self.assertEqual(firstsetup.spoken_list(["a", "b", "c"]), "a, b and c")


if __name__ == "__main__":
    unittest.main(verbosity=1)
