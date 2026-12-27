#!/usr/bin/env python3
"""Unit tests of the XML editing and host readers. No libvirt, no GTK.

    python3 -I tests/test_machinexml.py
"""
import json
import os
import shutil
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from sonavm import host  # noqa: E402
from sonavm import machinexml as mx  # noqa: E402
from sonavm import unattend  # noqa: E402

LOADER = {"code": "/fw/CODE.fd", "vars": "/fw/VARS.fd", "format": "raw", "smm": True}


def machine(**spec):
    base = {"name": "Test", "arch": "x86_64", "virt_type": "kvm", "emulator": "/bin/qemu",
            "memory": 2048, "vcpus": 2, "os": "linux", "disk": "/d/a.qcow2", "iso": None}
    base.update(spec)
    return mx.new_machine(base)


class NewMachine(unittest.TestCase):
    def test_linux_defaults(self):
        root = machine()
        self.assertTrue(mx.is_managed(root))
        self.assertEqual(root.get("type"), "kvm")
        self.assertEqual(root.findtext("name"), "Test")
        self.assertEqual(mx.get_processor(root)["cpu_mode"], "host-passthrough")
        self.assertEqual(mx.list_disks(root)[0]["bus"], "virtio")
        self.assertEqual(mx.list_disks(root)[0]["target"], "vda")
        self.assertEqual(len(mx.list_disks(root, "cdrom")), 1)
        self.assertEqual(mx.list_disks(root, "cdrom")[0]["bus"], "sata")
        self.assertEqual(mx.list_interfaces(root)[0]["model"], "virtio")
        other = mx.get_other(root)
        self.assertTrue(other["serial"] and other["guest_agent"] and other["spice_agent"] and other["rng"])
        self.assertTrue(other["tablet"])
        self.assertEqual(mx.get_display(root), {"graphics": "spice", "video": "virtio", "accel3d": False,
                                                "gl": False, "clipboard": True})
        self.assertTrue(mx.get_usb(root)["redirect"])
        self.assertEqual(mx.get_firmware(root)["firmware"], "bios")
        order = mx.get_boot_order(root)
        self.assertEqual([item["key"] for item in order if item["enabled"]], ["disk:vda", "disk:sda"])
        self.assertIsNone(root.find("os/boot"))

    def test_windows11(self):
        root = machine(os="windows11", firmware="uefi-secure", loader=LOADER, nvram="/d/v.qcow2", tpm=True)
        self.assertEqual(mx.list_disks(root)[0]["bus"], "sata")
        self.assertEqual(mx.list_interfaces(root)[0]["model"], "e1000e")
        self.assertEqual(root.find("clock").get("offset"), "localtime")
        self.assertIsNotNone(root.find("features/hyperv"))
        fw = mx.get_firmware(root)
        self.assertEqual(fw["firmware"], "uefi-secure")
        self.assertTrue(fw["tpm"])
        self.assertEqual(root.find("os/loader").text, "/fw/CODE.fd")
        self.assertEqual(root.find("os/loader").get("secure"), "yes")
        self.assertEqual(root.find("os/nvram").text, "/d/v.qcow2")
        self.assertEqual(root.find("os/nvram").get("format"), "qcow2")
        self.assertEqual(root.find("features/smm").get("state"), "on")
        self.assertEqual(root.find("devices/tpm").get("model"), "tpm-crb")
        self.assertEqual(mx.mark_get(root, "nvram-template"), "/fw/VARS.fd")

    def test_aarch64(self):
        root = machine(arch="aarch64", machine="virt", virt_type="qemu", firmware="uefi",
                       loader=dict(LOADER, smm=False), iso="/i.iso")
        self.assertEqual(mx.get_processor(root)["cpu_mode"], "maximum")
        self.assertEqual(mx.list_disks(root, "cdrom")[0]["bus"], "scsi")
        self.assertIsNotNone(root.find("devices/controller[@type='scsi']"))
        self.assertIsNone(root.find("features/apic"))
        self.assertIsNone(root.find("features/smm"))
        self.assertTrue(mx.get_other(root)["keyboard"])

    def test_bad_name(self):
        for name in ("", "  ", "a/b", "x\ny"):
            with self.assertRaises(ValueError):
                machine(name=name)

    def test_several_disks_and_no_network(self):
        root = machine(disk=None, disks=[("/a.qcow2", "qcow2", "sata"), ("/b.qcow2", "qcow2", None)],
                       network=False, sound="none")
        self.assertEqual([d["target"] for d in mx.list_disks(root)], ["sda", "vda"])
        self.assertEqual(mx.list_interfaces(root), [])
        self.assertEqual(mx.get_sound(root)["model"], "none")


class General(unittest.TestCase):
    def test_round_trip(self):
        root = machine()
        mx.set_general(root, {"title": "T", "description": "A test machine", "os": "windows"})
        self.assertEqual(mx.get_general(root)["description"], "A test machine")
        self.assertEqual(mx.get_general(root)["os"], "windows")
        mx.set_general(root, {"description": ""})
        self.assertIsNone(root.find("description"))


class Processor(unittest.TestCase):
    def test_topology(self):
        root = machine()
        mx.set_processor(root, {"vcpus": 8, "topology": True, "sockets": 1, "cores": 4, "threads": 2,
                                "cpu_mode": "host-model"})
        values = mx.get_processor(root)
        self.assertEqual((values["vcpus"], values["sockets"], values["cores"], values["threads"]), (8, 1, 4, 2))
        self.assertEqual(values["cpu_mode"], "host-model")
        with self.assertRaises(ValueError):
            mx.set_processor(root, {"vcpus": 8, "topology": True, "sockets": 1, "cores": 3, "threads": 2})

    def test_named_model(self):
        root = machine()
        mx.set_processor(root, {"vcpus": 2, "cpu_mode": "custom", "cpu_model": "Skylake-Client"})
        self.assertEqual(mx.get_processor(root)["cpu_model"], "Skylake-Client")
        self.assertEqual(mx.get_processor(root)["cpu_mode"], "custom")
        mx.set_processor(root, {"vcpus": 2, "cpu_mode": "default"})
        self.assertIsNone(root.find("cpu"))
        with self.assertRaises(ValueError):
            mx.set_processor(root, {"vcpus": 2, "cpu_mode": "custom", "cpu_model": ""})

    def test_platform_change(self):
        root = machine()
        disk = root.find("devices/disk")
        disk.append(mx.ET.Element("address", type="pci", bus="0x04"))
        mx.ET.SubElement(root.find("devices"), "controller", type="pci", model="pcie-root")
        self.assertTrue(mx.set_platform(root, "x86_64", "pc", "/bin/q"))
        self.assertIsNone(root.find(".//address"))
        self.assertIsNone(root.find("devices/controller[@type='pci']"))
        self.assertIsNotNone(root.find("devices/controller[@type='usb']"))
        self.assertFalse(mx.set_platform(root, "x86_64", "pc"))
        mx.set_platform(root, "aarch64", "virt")
        self.assertEqual(mx.list_disks(root, "cdrom")[0]["bus"], "scsi")


class Memory(unittest.TestCase):
    def test_units(self):
        self.assertEqual(mx.to_mib("4194304", "KiB"), 4096)
        self.assertEqual(mx.to_mib("2", "GiB"), 2048)
        self.assertEqual(mx.to_mib("1073741824", "b"), 1024)

    def test_round_trip(self):
        root = machine()
        mx.set_memory(root, {"memory": 8192, "current": 4096, "balloon": True, "shared": True, "hugepages": False})
        self.assertEqual(mx.get_memory(root), {"memory": 8192, "current": 4096, "balloon": True,
                                               "shared": True, "hugepages": False})
        self.assertEqual(root.find("memoryBacking/source").get("type"), "memfd")
        mx.set_memory(root, {"memory": 1024, "balloon": False, "shared": False, "hugepages": True})
        values = mx.get_memory(root)
        self.assertFalse(values["balloon"])
        self.assertTrue(values["hugepages"])
        self.assertEqual(values["current"], 1024)
        self.assertEqual(root.find("devices/memballoon").get("model"), "none")


class Firmware(unittest.TestCase):
    def test_switching(self):
        root = machine()
        self.assertTrue(mx.set_firmware(root, "uefi", dict(LOADER, smm=False), "/n.qcow2"))
        self.assertEqual(mx.get_firmware(root)["firmware"], "uefi")
        self.assertIsNone(root.find("features/smm"))
        self.assertFalse(mx.set_firmware(root, "uefi", dict(LOADER, smm=False), "/n.qcow2"))
        self.assertTrue(mx.set_firmware(root, "bios"))
        self.assertIsNone(root.find("os/loader"))
        self.assertIsNone(root.find("os/nvram"))
        self.assertEqual(mx.get_firmware(root)["firmware"], "bios")

    def test_own_qcow2_template(self):
        root = machine()
        mx.set_firmware(root, "uefi", dict(LOADER, template="/d/VARS.fd.qcow2"), "/d/v.qcow2")
        nv = root.find("os/nvram")
        self.assertEqual((nv.get("template"), nv.get("templateFormat"), nv.get("format"), nv.text),
                         ("/d/VARS.fd.qcow2", "qcow2", "qcow2", "/d/v.qcow2"))

    def test_template_only(self):
        root = machine()
        mx.set_firmware(root, "uefi", LOADER)
        self.assertEqual(root.find("os/nvram").get("template"), "/fw/VARS.fd")

    def test_foreign_detection(self):
        root = mx.parse("<domain><os firmware='efi'><type>hvm</type><firmware>"
                        "<feature enabled='yes' name='secure-boot'/></firmware></os></domain>")
        self.assertEqual(mx.get_firmware(root)["firmware"], "uefi-secure")

    def test_tpm_and_menu(self):
        root = machine()
        mx.set_tpm(root, True)
        mx.set_boot_menu(root, True)
        self.assertTrue(mx.get_firmware(root)["tpm"])
        self.assertTrue(mx.get_firmware(root)["boot_menu"])
        mx.set_tpm(root, False)
        mx.set_boot_menu(root, False)
        self.assertFalse(mx.get_firmware(root)["tpm"])
        self.assertFalse(mx.get_firmware(root)["boot_menu"])


class Boot(unittest.TestCase):
    def test_old_style(self):
        root = mx.parse("""<domain><os><type>hvm</type><boot dev='cdrom'/><boot dev='hd'/></os><devices>
          <disk device='disk'><target dev='vda' bus='virtio'/></disk>
          <disk device='cdrom'><target dev='sda' bus='sata'/></disk>
          <interface type='user'/></devices></domain>""")
        order = mx.get_boot_order(root)
        self.assertEqual([(i["key"], i["enabled"]) for i in order],
                         [("disk:sda", True), ("disk:vda", True), ("net:0", False)])
        self.assertIsNone(root.find("os/boot"))

    def test_reorder(self):
        root = machine()
        mx.set_boot_order(root, [("net:0", True), ("disk:sda", True), ("disk:vda", False)])
        order = mx.get_boot_order(root)
        self.assertEqual([(i["key"], i["enabled"]) for i in order],
                         [("net:0", True), ("disk:sda", True), ("disk:vda", False)])
        self.assertEqual(len(root.findall(".//boot")), 2)


class Disks(unittest.TestCase):
    def test_add_update_remove(self):
        root = machine()
        target = mx.add_disk(root, "/d/b.qcow2", "qcow2", "virtio")
        self.assertEqual(target, "vdb")
        target = mx.add_disk(root, "/d/c.raw", "raw", "scsi", cache="none", discard="unmap")
        self.assertEqual(target, "sdb")
        self.assertIsNotNone(root.find("devices/controller[@type='scsi'][@model='virtio-scsi']"))
        disk = [d for d in mx.list_disks(root) if d["target"] == "sdb"][0]
        self.assertEqual((disk["cache"], disk["discard"], disk["format"]), ("none", "unmap", "raw"))
        new = mx.update_disk(root, "sdb", {"bus": "nvme", "cache": "default", "readonly": True})
        self.assertEqual(new, "nvme0n1")
        disk = [d for d in mx.list_disks(root) if d["target"] == new][0]
        self.assertEqual(disk["bus"], "nvme")
        self.assertEqual(disk["cache"], "default")
        self.assertTrue(disk["readonly"])
        self.assertIsNotNone(root.find("devices/controller[@type='nvme']"))
        self.assertTrue(mx.find_disk(root, new).findtext("serial").startswith("sona-"))
        self.assertNotIn("/d/c.raw", mx.disk_paths(root))
        self.assertEqual(mx.remove_disk(root, "vdb"), "/d/b.qcow2")
        self.assertEqual([d["target"] for d in mx.list_disks(root)], ["vda", "nvme0n1"])
        mx.update_disk(root, "vda", {"bus": "usb"})
        self.assertEqual(mx.list_disks(root)[0]["target"], "sdb")

    def test_target_names(self):
        self.assertEqual(mx._target_name("vd", 0), "vda")
        self.assertEqual(mx._target_name("vd", 25), "vdz")
        self.assertEqual(mx._target_name("vd", 26), "vdaa")

    def test_media(self):
        root = machine(iso="/i/one.iso")
        self.assertEqual(mx.list_disks(root, "cdrom")[0]["path"], "/i/one.iso")
        node = mx.set_media(root, "sda", None)
        self.assertIsNone(node.find("source"))
        node = mx.set_media(root, "sda", "/i/two.iso")
        self.assertIn("two.iso", mx.device_xml(node))
        target = mx.add_disk(root, None, "raw", "sata", device="cdrom")
        self.assertEqual(target, "sdb")
        self.assertTrue(mx.list_disks(root, "cdrom")[1]["readonly"])


class Network(unittest.TestCase):
    def test_types(self):
        root = machine()
        mx.update_interface(root, 0, {"type": "passt", "model": "e1000e", "mac": "52:54:00:AA:BB:CC",
                                      "forwards": [("tcp", 2222, 22), ("udp", 5000, 5000)], "link": False})
        iface = mx.list_interfaces(root)[0]
        self.assertEqual(iface, {"type": "passt", "source": "", "model": "e1000e", "mac": "52:54:00:aa:bb:cc",
                                 "link": False, "forwards": [("tcp", 2222, 22), ("udp", 5000, 5000)]})
        index = mx.add_interface(root, {"type": "bridge", "source": "br0", "model": "virtio"})
        self.assertEqual(mx.list_interfaces(root)[index]["source"], "br0")
        mx.update_interface(root, index, {"type": "network", "source": "", "model": "rtl8139"})
        self.assertEqual(mx.list_interfaces(root)[index]["source"], "default")
        with self.assertRaises(ValueError):
            mx.update_interface(root, index, {"type": "bridge", "source": ""})
        with self.assertRaises(ValueError):
            mx.update_interface(root, index, {"type": "user", "mac": "nonsense"})
        with self.assertRaises(ValueError):
            mx.update_interface(root, index, {"type": "user", "forwards": [("tcp", 1, 2)]})
        mx.remove_interface(root, 0)
        self.assertEqual(len(mx.list_interfaces(root)), 1)

    def test_boot_kept(self):
        root = machine()
        mx.set_boot_order(root, [("net:0", True)])
        mx.update_interface(root, 0, {"type": "user", "model": "e1000"})
        mx.update_interface(root, 0, {"type": "user", "model": "e1000"})
        self.assertEqual(len(root.findall("devices/interface/boot")), 1)


class Display(unittest.TestCase):
    def test_modes(self):
        root = machine()
        mx.set_display(root, {"graphics": "vnc", "video": "qxl"})
        self.assertEqual(mx.get_display(root)["graphics"], "vnc")
        self.assertFalse(mx.get_other(root)["spice_agent"])
        self.assertIsNone(root.find("devices/redirdev"))
        self.assertEqual(root.find("devices/audio").get("type"), "none")
        mx.set_display(root, {"graphics": "none", "video": "virtio"})
        self.assertIsNone(root.find("devices/graphics"))
        mx.set_display(root, {"graphics": "spice", "video": "virtio", "accel3d": True, "clipboard": False})
        values = mx.get_display(root)
        self.assertTrue(values["accel3d"] and values["gl"])
        self.assertFalse(values["clipboard"])
        self.assertEqual(root.find("devices/graphics/listen").get("type"), "none")
        self.assertEqual(root.find("devices/audio").get("type"), "spice")
        self.assertTrue(mx.get_other(root)["spice_agent"])
        mx.set_display(root, {"graphics": "spice", "video": "vga", "accel3d": True})
        self.assertFalse(mx.get_display(root)["accel3d"])


class Sound(unittest.TestCase):
    def test_models(self):
        root = machine()
        mx.set_sound(root, {"model": "ich6", "microphone": True})
        self.assertEqual(mx.get_sound(root), {"model": "ich6", "microphone": True, "output": "spice",
                                              "backend": None})
        self.assertEqual(root.find("devices/sound/codec").get("type"), "duplex")
        mx.set_sound(root, {"model": "ac97", "microphone": False})
        self.assertEqual(mx.get_sound(root)["model"], "ac97")
        self.assertFalse(mx.get_sound(root)["microphone"])
        mx.set_sound(root, {"model": "none"})
        self.assertIsNone(root.find("devices/sound"))

    def test_output(self):
        root = machine()
        self.assertEqual(mx.get_sound(root)["output"], "spice")
        mx.set_sound(root, {"model": "ich9", "microphone": True, "output": "local", "backend": "pipewire",
                            "runtime_dir": "/run/user/1000"})
        audio = root.find("devices/audio")
        self.assertEqual(len(root.findall("devices/audio")), 1)
        self.assertEqual((audio.get("type"), audio.get("runtimeDir"), audio.get("timerPeriod")),
                         ("pipewire", "/run/user/1000", "5000"))
        self.assertEqual(audio.find("output").get("latency"), "20000")
        self.assertEqual(audio.find("output").get("streamName"), "Test")
        self.assertEqual(audio.find("input").get("streamName"), "Test microphone")
        values = mx.get_sound(root)
        self.assertEqual((values["output"], values["backend"], values["microphone"]), ("local", "pipewire", True))
        self.assertEqual(root.find("devices/sound/audio").get("id"), "1")
        # Without SPICE the local sound stays; the screen does not matter.
        mx.set_display(root, {"graphics": "vnc", "video": "virtio"})
        self.assertEqual(root.find("devices/audio").get("type"), "pipewire")
        # Changing only the card keeps where the sound goes.
        mx.set_sound(root, {"model": "ich6"})
        self.assertEqual(mx.get_sound(root)["output"], "local")
        mx.set_sound(root, {"model": "ich9", "output": "local", "backend": "pulseaudio", "runtime_dir": "/r"})
        self.assertEqual(root.find("devices/audio").get("serverName"), "unix:/r/pulse/native")
        mx.set_display(root, {"graphics": "spice", "video": "virtio"})
        mx.set_sound(root, {"model": "ich9", "output": "spice"})
        self.assertEqual(root.find("devices/audio").get("type"), "spice")
        self.assertIsNone(root.find("devices/audio/output"))

    def test_new_machine_output(self):
        root = machine(sound_output="local", sound_backend="pipewire", audio_runtime_dir="/run/user/5")
        self.assertEqual(mx.get_sound(root)["output"], "local")
        self.assertEqual(root.find("devices/audio").get("runtimeDir"), "/run/user/5")
        self.assertEqual(mx.get_sound(machine())["output"], "spice")


class Usb(unittest.TestCase):
    def test_controllers(self):
        root = machine()
        mx.set_usb(root, {"controller": "usb2", "redirect": False, "hostdevs": [("046d", "c52b")]})
        values = mx.get_usb(root)
        self.assertEqual(values["controller"], "usb2")
        self.assertFalse(values["redirect"])
        self.assertEqual(values["hostdevs"], [("0x046d", "0xc52b")])
        self.assertEqual(len(root.findall("devices/controller[@type='usb']")), 4)
        with self.assertRaises(ValueError):
            mx.set_usb(root, {"controller": "none"})
        mx.set_other(root, dict(mx.get_other(root), tablet=False))
        mx.set_usb(root, {"controller": "none", "redirect": True})
        self.assertEqual(mx.get_usb(root)["controller"], "none")
        self.assertFalse(mx.get_usb(root)["redirect"])


class Shares(unittest.TestCase):
    def test_virtiofs_turns_on_shared_memory(self):
        root = machine()
        self.assertTrue(mx.add_filesystem(root, "/home/x", "home", "virtiofs", binary="/bin/virtiofsd"))
        self.assertTrue(mx.get_memory(root)["shared"])
        self.assertFalse(mx.add_filesystem(root, "/srv", "srv", "9p", readonly=True))
        self.assertEqual(mx.list_filesystems(root), [
            {"driver": "virtiofs", "source": "/home/x", "target": "home", "readonly": False},
            {"driver": "9p", "source": "/srv", "target": "srv", "readonly": True}])
        with self.assertRaises(ValueError):
            mx.add_filesystem(root, "/x", "home")
        with self.assertRaises(ValueError):
            mx.add_filesystem(root, "/x", "bad name")
        mx.remove_filesystem(root, 0)
        self.assertEqual(len(mx.list_filesystems(root)), 1)


class Other(unittest.TestCase):
    def test_round_trip(self):
        root = machine()
        values = {"serial": False, "guest_agent": False, "spice_agent": False, "rng": False,
                  "tablet": False, "keyboard": True, "watchdog": "i6300esb", "watchdog_action": "poweroff"}
        mx.set_other(root, values)
        self.assertEqual(mx.get_other(root), values)
        values = dict(values, serial=True, guest_agent=True, watchdog="none")
        mx.set_other(root, values)
        self.assertEqual(mx.get_other(root)["serial"], True)
        self.assertEqual(mx.get_other(root)["watchdog"], "none")

    def test_pci(self):
        root = machine()
        mx.set_pci_hostdevs(root, ["0000:01:00.0", "0000:01:00.1"])
        self.assertEqual(mx.list_pci_hostdevs(root), ["0000:01:00.0", "0000:01:00.1"])
        with self.assertRaises(ValueError):
            mx.set_pci_hostdevs(root, ["1:0"])
        mx.set_pci_hostdevs(root, [])
        self.assertEqual(mx.list_pci_hostdevs(root), [])


class Clone(unittest.TestCase):
    def test_clone(self):
        root = machine(firmware="uefi", loader=LOADER, nvram="/d/old_VARS.qcow2")
        mx.ET.SubElement(root.find("devices/interface"), "mac", address="52:54:00:00:00:01")
        new = mx.clone_xml(root, "Copy", {"/d/a.qcow2": "/d/b.qcow2"}, "/d/new_VARS.qcow2")
        self.assertEqual(new.findtext("name"), "Copy")
        self.assertNotEqual(new.findtext("uuid"), root.findtext("uuid"))
        self.assertEqual(mx.list_disks(new)[0]["path"], "/d/b.qcow2")
        self.assertIsNone(new.find("devices/interface/mac"))
        self.assertEqual(new.find("os/nvram").text, "/d/new_VARS.qcow2")
        self.assertEqual(mx.list_disks(root)[0]["path"], "/d/a.qcow2")


class Snapshots(unittest.TestCase):
    def test_xml(self):
        text = mx.snapshot_xml("Before update", "Clean system")
        self.assertIn("<name>Before-update</name>", text)
        self.assertEqual(mx.snapshot_name(" 2026 é x "), "Snapshot-2026-x")
        with self.assertRaises(ValueError):
            mx.snapshot_name(" !! ")
        info = mx.parse_snapshot("<domainsnapshot><name>a</name><description>d</description>"
                                 "<state>running</state><creationTime>1700000000</creationTime>"
                                 "<parent><name>p</name></parent></domainsnapshot>")
        self.assertEqual(info, {"name": "a", "description": "d", "created": 1700000000,
                                "state": "running", "parent": "p"})


class RefreshPaths(unittest.TestCase):
    def test_moved_store_paths(self):
        root = machine(firmware="uefi", loader=LOADER, nvram="/d/v.qcow2")
        mx.add_filesystem(root, "/x", "x", binary="/old/virtiofsd")
        found = {"x86_64": "/new/qemu", "virtiofsd": "/new/virtiofsd"}
        changed = mx.refresh_paths(root, found.get,
                                   lambda *a: {"code": "/new/CODE.fd", "vars": "/new/VARS.fd"},
                                   lambda path: not (path.startswith("/new") or path.startswith("/d")))
        self.assertTrue(changed)
        self.assertEqual(root.findtext("devices/emulator"), "/new/qemu")
        self.assertEqual(root.findtext("os/loader"), "/new/CODE.fd")
        self.assertEqual(mx.mark_get(root, "nvram-template"), "/new/VARS.fd")
        self.assertEqual(root.find("devices/filesystem/binary").get("path"), "/new/virtiofsd")
        self.assertFalse(mx.refresh_paths(root, found.get, lambda *a: None, lambda path: False))
        self.assertFalse(mx.refresh_paths(root, found.get,
                                          lambda *a: {"code": "/new/CODE.fd", "vars": "/new/VARS.fd"},
                                          lambda path: True))


class StableLinks(unittest.TestCase):
    def test_links(self):
        with tempfile.TemporaryDirectory() as folder:
            old = os.environ.get("XDG_DATA_HOME")
            os.environ["XDG_DATA_HOME"] = folder
            try:
                self.assertEqual(host.stable("/usr/bin/qemu-system-x86_64"), "/usr/bin/qemu-system-x86_64")
                self.assertIsNone(host.stable(None))
                real = os.path.realpath(sys.executable)
                if real.startswith("/nix/store/"):
                    link = host.stable(real)
                    self.assertTrue(link.startswith(folder) and os.path.islink(link))
                    self.assertEqual(os.path.realpath(link), real)
                    self.assertEqual(host.stable(real), link)
            finally:
                if old is None:
                    os.environ.pop("XDG_DATA_HOME")
                else:
                    os.environ["XDG_DATA_HOME"] = old


class Firmware_Descriptors(unittest.TestCase):
    def test_choose(self):
        with tempfile.TemporaryDirectory() as folder:
            for name in ("CODE.fd", "VARS.fd", "VARS.ms.fd", "PLAIN.fd", "ARM.fd", "ARMV.fd"):
                Path(folder, name).write_text("x")

            def write(name, code, vars_, features, arch="x86_64", machines=("pc-q35-*",)):
                Path(folder, name).write_text(json.dumps({
                    "interface-types": ["uefi"], "features": features,
                    "mapping": {"device": "flash", "executable": {"filename": f"{folder}/{code}", "format": "raw"},
                                "nvram-template": {"filename": f"{folder}/{vars_}", "format": "raw"}},
                    "targets": [{"architecture": arch, "machines": list(machines)}]}))
            write("40-sb-enrolled.json", "CODE.fd", "VARS.ms.fd", ["secure-boot", "requires-smm", "enrolled-keys"])
            write("50-sb.json", "CODE.fd", "VARS.fd", ["secure-boot", "requires-smm"])
            write("60-plain.json", "PLAIN.fd", "VARS.fd", [], machines=("pc-i440fx-*", "pc-q35-*"))
            write("60-arm.json", "ARM.fd", "ARMV.fd", [], arch="aarch64", machines=("virt-*",))
            found = host.read_firmware([folder])
            self.assertEqual(len(found), 4)
            secure = host.choose_firmware(found, "x86_64", "q35", True)
            self.assertTrue(secure["code"].endswith("CODE.fd") and secure["vars"].endswith("VARS.ms.fd"))
            self.assertTrue(secure["smm"] and secure["secure_boot"])
            plain = host.choose_firmware(found, "x86_64", "q35", False)
            self.assertTrue(plain["code"].endswith("PLAIN.fd"))
            self.assertFalse(plain["smm"])
            self.assertTrue(host.choose_firmware(found, "x86_64", "pc", False)["code"].endswith("PLAIN.fd"))
            self.assertIsNone(host.choose_firmware(found, "x86_64", "pc", True))
            self.assertTrue(host.choose_firmware(found, "aarch64", "virt", False)["code"].endswith("ARM.fd"))
            self.assertIsNone(host.choose_firmware(found, "riscv64", "virt", False))


class HostDevices(unittest.TestCase):
    def test_usb_and_pci(self):
        with tempfile.TemporaryDirectory() as root:
            usb = Path(root, "bus/usb/devices")
            for name, values in {"1-1": {"idVendor": "046d", "idProduct": "c52b", "bDeviceClass": "00",
                                         "product": "Unifying Receiver", "manufacturer": "Logitech"},
                                 "usb1": {"idVendor": "1d6b", "idProduct": "0002", "bDeviceClass": "09"},
                                 "1-2": {"idVendor": "abcd", "idProduct": "1234", "bDeviceClass": "00"},
                                 "1-1:1.0": {}}.items():
                folder = usb / name
                folder.mkdir(parents=True)
                for key, value in values.items():
                    (folder / key).write_text(value + "\n")
            ids = Path(root, "usb.ids")
            ids.write_text("# comment\nabcd  Made Up Inc\n\t1234  Thing\n")
            found = host.usb_devices(root, str(ids))
            self.assertEqual([d["name"] for d in found], ["Logitech Unifying Receiver", "Made Up Inc Thing"])
            pci = Path(root, "bus/pci/devices/0000:01:00.0")
            pci.mkdir(parents=True)
            (pci / "vendor").write_text("0x10de\n")
            (pci / "device").write_text("0x2c05\n")
            (pci / "class").write_text("0x030000\n")
            bridge = Path(root, "bus/pci/devices/0000:00:00.0")
            bridge.mkdir(parents=True)
            (bridge / "class").write_text("0x060000\n")
            (bridge / "vendor").write_text("0x8086\n")
            (bridge / "device").write_text("0x0001\n")
            pids = Path(root, "pci.ids")
            pids.write_text("10de  NVIDIA Corporation\n\t2c05  Made Up GPU\n")
            found = host.pci_devices(root, str(pids))
            self.assertEqual(found, [{"address": "0000:01:00.0", "name": "Display: NVIDIA Corporation Made Up GPU",
                                      "group": "", "driver": ""}])
            self.assertFalse(host.iommu_enabled(root))
            Path(root, "kernel/iommu_groups/1").mkdir(parents=True)
            self.assertTrue(host.iommu_enabled(root))


VMX = """.encoding = "UTF-8"
config.version = "8"
displayName = "Old Windows"
guestOS = "windows9-64"
memsize = "4096"
numvcpus = "4"
firmware = "efi"
uefi.secureBoot.enabled = "TRUE"
nvme0.present = "TRUE"
nvme0:0.present = "TRUE"
nvme0:0.fileName = "Old Windows.vmdk"
sata0.present = "TRUE"
sata0:1.present = "TRUE"
sata0:1.deviceType = "cdrom-image"
sata0:1.fileName = "/nonexistent/win.iso"
ethernet0.present = "TRUE"
ethernet0.virtualDev = "e1000e"
sound.present = "TRUE"
vtpm.present = "TRUE"
"""


class VMware(unittest.TestCase):
    def test_vmx(self):
        values = host.parse_vmx(VMX)
        self.assertEqual(values["displayname"], "Old Windows")
        info = host.vmx_machine(values, "/vm/Old Windows")
        self.assertEqual(info["name"], "Old Windows")
        self.assertEqual((info["memory"], info["vcpus"]), (4096, 4))
        self.assertEqual(info["firmware"], "uefi-secure")
        self.assertEqual(info["os"], "windows")
        self.assertEqual(info["disks"], [("/vm/Old Windows/Old Windows.vmdk", "nvme")])
        self.assertEqual(info["isos"], [])
        self.assertEqual(info["net_model"], "e1000e")
        self.assertEqual(info["sound"], "ich9")
        self.assertTrue(info["tpm"])

    def test_linux_vmx(self):
        info = host.vmx_machine(host.parse_vmx('guestOS = "ubuntu-64"\nscsi0:0.present = "TRUE"\n'
                                               'scsi0:0.fileName = "disk.vmdk"\nethernet0.present = "TRUE"\n'
                                               'ethernet0.virtualDev = "vmxnet3"\n'), "/vm/Ubuntu")
        self.assertEqual(info["name"], "Ubuntu")
        self.assertEqual(info["os"], "linux")
        self.assertEqual(info["firmware"], "bios")
        self.assertEqual(info["disks"], [("/vm/Ubuntu/disk.vmdk", "scsi")])
        self.assertEqual(info["net_model"], "virtio")
        self.assertEqual(info["sound"], "none")

    def test_ova(self):
        ovf = """<?xml version="1.0"?>
<Envelope xmlns="http://schemas.dmtf.org/ovf/envelope/1" xmlns:ovf="http://schemas.dmtf.org/ovf/envelope/1"
 xmlns:rasd="http://schemas.dmtf.org/wbem/wscim/1/cim-schema/2/CIM_ResourceAllocationSettingData">
 <References><File ovf:id="file1" ovf:href="disk1.vmdk"/></References>
 <DiskSection><Disk ovf:diskId="vmdisk1" ovf:fileRef="file1"/></DiskSection>
 <VirtualSystem ovf:id="vm"><Name>Appliance</Name><VirtualHardwareSection>
  <Item><rasd:ResourceType>3</rasd:ResourceType><rasd:VirtualQuantity>2</rasd:VirtualQuantity></Item>
  <Item><rasd:AllocationUnits>byte * 2^20</rasd:AllocationUnits><rasd:ResourceType>4</rasd:ResourceType>
   <rasd:VirtualQuantity>3072</rasd:VirtualQuantity></Item>
 </VirtualHardwareSection></VirtualSystem></Envelope>"""
        with tempfile.TemporaryDirectory() as folder:
            Path(folder, "a.ovf").write_text(ovf)
            Path(folder, "disk1.vmdk").write_bytes(b"not really a disk")
            ova = os.path.join(folder, "a.ova")
            with tarfile.open(ova, "w") as archive:
                archive.add(os.path.join(folder, "a.ovf"), "a.ovf")
                archive.add(os.path.join(folder, "disk1.vmdk"), "disk1.vmdk")
            out = Path(folder, "out")
            out.mkdir()
            info = host.open_ova(ova, out)
            self.assertEqual((info["name"], info["vcpus"], info["memory"]), ("Appliance", 2, 3072))
            self.assertEqual(info["disks"], [(str(out / "disk1.vmdk"), "sata")])
            self.assertEqual((out / "disk1.vmdk").read_bytes(), b"not really a disk")


def fake_iso(path, label):
    """Enough of an ISO 9660 disc for the label check."""
    data = bytearray(18 * 2048)
    block = 16 * 2048
    data[block] = 1
    data[block + 1:block + 6] = b"CD001"
    data[block + 40:block + 72] = label.encode().ljust(32)
    Path(path).write_bytes(bytes(data))


class DriversDisc(unittest.TestCase):
    def test_label_and_download(self):
        with tempfile.TemporaryDirectory() as folder:
            good = Path(folder, "served.iso")
            fake_iso(good, "virtio-win-0.1.999")
            self.assertEqual(host.iso_label(good), "virtio-win-0.1.999")
            self.assertTrue(host.is_virtio_win(good))
            other = Path(folder, "other.iso")
            fake_iso(other, "LINUX MINT")
            self.assertFalse(host.is_virtio_win(other))
            self.assertIsNone(host.iso_label(Path(folder, "missing.iso")))
            Path(folder, "text.iso").write_text("no disc")
            self.assertIsNone(host.iso_label(Path(folder, "text.iso")))
            target = Path(folder, "out", "virtio-win.iso")
            target.parent.mkdir()
            # A half file from an earlier try that a file URL cannot go on from.
            Path(str(target) + ".part").write_bytes(b"junk" * 100)
            seen = []
            host.download(good.as_uri(), target, seen.append, check=host.is_virtio_win)
            self.assertTrue(host.is_virtio_win(target))
            self.assertEqual(target.read_bytes(), good.read_bytes())
            self.assertFalse(Path(str(target) + ".part").exists())
            self.assertEqual(seen[-1], 1.0)
            bad = Path(folder, "out", "bad.iso")
            with self.assertRaises(OSError):
                host.download(other.as_uri(), bad, check=host.is_virtio_win)
            self.assertFalse(bad.exists() or Path(str(bad) + ".part").exists())
            with self.assertRaises(InterruptedError):
                host.download(good.as_uri(), Path(folder, "out", "stop.iso"), cancelled=lambda: True)
            self.assertFalse(Path(folder, "out", "stop.iso").exists())

    def test_drive_for(self):
        root = machine(iso="/i/installer.iso")
        self.assertIsNone(mx.drive_for(root, "/d/virtio-win.iso"))
        self.assertEqual(mx.cdrom_bus(root), "sata")
        target = mx.add_disk(root, None, "raw", mx.cdrom_bus(root), device="cdrom")
        self.assertEqual(mx.drive_for(root, "/d/virtio-win.iso"), target)
        mx.set_media(root, target, "/d/virtio-win.iso")
        self.assertEqual(mx.drive_for(root, "/d/virtio-win.iso"), target)
        self.assertEqual(mx.cdrom_bus(machine(machine="pc")), "ide")
        self.assertEqual(mx.cdrom_bus(machine(arch="aarch64", machine="virt", virt_type="qemu")), "scsi")

    def test_new_windows_with_drivers(self):
        root = machine(os="windows11", isos=["/i/win.iso", "/d/virtio-win.iso"])
        drives = mx.list_disks(root, "cdrom")
        self.assertEqual([d["path"] for d in drives], ["/i/win.iso", "/d/virtio-win.iso"])
        self.assertEqual(mx.list_disks(root)[0]["bus"], "sata")


class Unattended(unittest.TestCase):
    OPTS = {"user": "Chase", "password": "Secret pass 9!", "language": "en-US", "timezone": "Eastern Standard Time",
            "edition": "Pro", "version": "11", "uefi": True, "drivers": True, "computer": "Windows 11 test"}
    U = "{urn:schemas-microsoft-com:unattend}"

    def test_answer_file(self):
        text = unattend.answer_file(self.OPTS)
        root = mx.ET.fromstring(text)
        self.assertEqual(root.tag, self.U + "unattend")
        self.assertNotIn("Secret pass 9!", text)
        self.assertIn(unattend.encode_password("Secret pass 9!"), text)
        self.assertIn("<PlainText>false</PlainText>", text)
        texts = [node.text for node in root.iter() if node.text and node.text.strip()]
        self.assertIn("Chase", texts)
        self.assertIn("Windows 11 Pro", texts)
        self.assertIn("Eastern Standard Time", texts)
        self.assertIn("Windows-11-test", texts)
        self.assertIn("E:\\viostor\\w11\\amd64", texts)
        self.assertIn("D:\\NetKVM\\w11\\amd64", texts)
        self.assertIn(unattend.GENERIC_KEYS["Pro"], texts)
        self.assertIn("EFI", texts)
        self.assertTrue(any("setup.ps1" in t for t in texts))
        passes = [node.get("pass") for node in root.findall(self.U + "settings")]
        self.assertEqual(passes, ["windowsPE", "specialize", "oobeSystem"])
        keys = [node.get("{http://schemas.microsoft.com/WMIConfig/2002/State}keyValue")
                for node in root.iter(self.U + "PathAndCredentials")]
        self.assertEqual(len(keys), len(set(keys)))

    def test_bios_windows10_no_drivers(self):
        text = unattend.answer_file(dict(self.OPTS, version="10", uefi=False, drivers=False, edition="Home",
                                         password=""))
        self.assertIn("Windows 10 Home", text)
        self.assertNotIn("PnpCustomizationsWinPE", text)
        self.assertNotIn(">EFI<", text)
        self.assertIn("<Active>true</Active>", text)
        self.assertIn(unattend.encode_password(""), text)

    def test_checks(self):
        for bad in ("", "a/b", "Administrator", "x" * 21, "at@home", "dot."):
            with self.assertRaises(ValueError):
                unattend.valid_user(bad)
        self.assertEqual(unattend.valid_user(" Chase "), "Chase")
        with self.assertRaises(ValueError):
            unattend.valid_language("english")
        self.assertEqual(unattend.computer_name("My Windows 11 machine!"), "My-Windows-11-m")
        self.assertEqual(unattend.computer_name("123"), "SONA-PC")
        self.assertEqual(unattend.windows_timezone("America/Chicago"), "Central Standard Time")
        self.assertEqual(unattend.windows_timezone("Mars/Olympus"), "UTC")
        self.assertEqual(base64_text(unattend.encode_password("ab")), "abPassword")

    def test_host(self):
        old = {k: os.environ.get(k) for k in ("LC_ALL", "LC_MESSAGES", "LANG", "TZ")}
        try:
            for key in old:
                os.environ.pop(key, None)
            os.environ["LANG"] = "de_DE.UTF-8"
            self.assertEqual(unattend.host_language(), "de-DE")
            os.environ["LANG"] = "C.UTF-8"
            self.assertEqual(unattend.host_language(), "en-US")
            os.environ["TZ"] = ":Europe/Berlin"
            self.assertEqual(unattend.host_timezone(), "Europe/Berlin")
        finally:
            for key, value in old.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value

    def test_script(self):
        script = unattend.setup_script()
        self.assertIn("\r\n", script)
        for word in ("virtio-win-guest-tools.exe", "--install-silent", "--enable-start-on-logon=True",
                     "launcherHash", "Narrator.exe", "COM1", "nvda_nvda_v1"):
            self.assertIn(word, script)
        self.assertNotIn("Password", script.replace("password", ""))

    def test_disc(self):
        if not shutil.which("xorriso"):
            self.skipTest("xorriso is not here; the integration test builds the disc")
        with tempfile.TemporaryDirectory() as folder:
            disc = unattend.build_disc(Path(folder, "setup.iso"), unattend.answer_file(self.OPTS))
            self.assertEqual(host.iso_label(disc), unattend.SETUP_LABEL)
            self.assertEqual(os.stat(disc).st_mode & 0o777, 0o600)
            self.assertEqual(sorted(p.name for p in Path(folder).iterdir()), ["setup.iso"])


def base64_text(value):
    import base64
    return base64.b64decode(value).decode("utf-16-le")


VMCTL_XML = """<domain type='kvm'><name>Windows 11</name><uuid>33333333-4444-5555-6666-777777777777</uuid>
<memory unit='MiB'>4096</memory><vcpu>2</vcpu><os><type arch='x86_64' machine='q35'>hvm</type></os>
<devices><disk type='file' device='disk'><driver name='qemu' type='qcow2'/>
<source file='/var/lib/libvirt/images/vmctl/disks/Windows 11.qcow2'/><target dev='vda' bus='virtio'/></disk>
<interface type='network'><source network='vmctl'/><model type='virtio'/></interface>
<graphics type='spice' port='5910' passwd='secret'><listen type='address' address='0.0.0.0'/></graphics>
</devices></domain>"""


class Vmctl(unittest.TestCase):
    def test_detection(self):
        root = mx.parse(VMCTL_XML)
        self.assertTrue(mx.is_vmctl(root))
        self.assertFalse(mx.is_managed(root))
        # Only the network.
        only_net = mx.parse(VMCTL_XML.replace("/var/lib/libvirt/images/vmctl/", "/elsewhere/"))
        self.assertTrue(mx.is_vmctl(only_net))
        # Neither: some other system machine.
        other = mx.parse(VMCTL_XML.replace("/var/lib/libvirt/images/vmctl/", "/elsewhere/")
                         .replace("network='vmctl'", "network='default'"))
        self.assertFalse(mx.is_vmctl(other))
        self.assertFalse(mx.is_vmctl(machine()))
        self.assertTrue(mx.is_vmctl(other, store="/elsewhere"))

    def test_reasons(self):
        text = host.system_reason("Failed to connect socket to '/var/run/libvirt/libvirt-sock': No such file "
                                  "or directory")
        self.assertIn("not running", text)
        self.assertIn("Sona Manager", text)
        text = host.system_reason("Failed to connect socket to '/var/run/libvirt/libvirt-sock': Permission denied")
        self.assertIn("libvirtd group", text)
        self.assertIn("usermod -aG libvirtd", text)
        self.assertIn("log out", text)
        self.assertIn("libvirtd group", host.system_reason("authentication unavailable: no polkit agent"))
        self.assertEqual(host.system_reason("something else"), "something else")


class Capabilities(unittest.TestCase):
    def test_machines(self):
        caps = """<capabilities><guest><arch name='x86_64'><machine>pc-i440fx-11.1</machine>
          <machine canonical='pc-q35-11.1'>q35</machine><machine>pc</machine><machine>pc-q35-11.1</machine>
          </arch></guest><guest><arch name='aarch64'><machine>virt</machine></arch></guest></capabilities>"""
        self.assertEqual(host.machines_from_capabilities(caps, "x86_64"),
                         ["q35", "pc", "pc-i440fx-11.1", "pc-q35-11.1"])
        self.assertEqual(host.machines_from_capabilities(caps, "riscv64"), [])


class UsbChoices(unittest.TestCase):
    """The answers remembered by the USB pop-up (sonavm/usbpopup.py)."""

    def test_remember_and_forget(self):
        from sonavm import usbpopup
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "sona-virtual-machines" / "usb-choices.json"
            self.assertIsNone(usbpopup.remembered("m1", "046d:c52b", path))
            usbpopup.remember("m1", "046d:c52b", usbpopup.CONNECT, path)
            usbpopup.remember("m1", "0781:5581", usbpopup.KEEP, path)
            usbpopup.remember("m2", "046d:c52b", usbpopup.KEEP, path)
            self.assertEqual(usbpopup.remembered("m1", "046d:c52b", path), usbpopup.CONNECT)
            self.assertEqual(usbpopup.remembered("m1", "0781:5581", path), usbpopup.KEEP)
            self.assertEqual(usbpopup.remembered("m2", "046d:c52b", path), usbpopup.KEEP)
            usbpopup.forget("m1", path)
            self.assertIsNone(usbpopup.remembered("m1", "046d:c52b", path))
            self.assertEqual(usbpopup.remembered("m2", "046d:c52b", path), usbpopup.KEEP)
            usbpopup.forget(None, path)
            self.assertIsNone(usbpopup.remembered("m2", "046d:c52b", path))

    def test_damaged_file_asks_again(self):
        from sonavm import usbpopup
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "usb-choices.json"
            path.write_text("not json")
            self.assertIsNone(usbpopup.remembered("m1", "046d:c52b", path))
            path.write_text('{"m1": {"046d:c52b": "something else"}}')
            self.assertIsNone(usbpopup.remembered("m1", "046d:c52b", path))

    def test_describe(self):
        from sonavm import usbpopup

        class Device:
            def get_description(self, fmt):
                return "Logitech|USB Receiver|046d|c52b"
        self.assertEqual(usbpopup.describe(Device()), ("Logitech USB Receiver", "046d:c52b"))

        class Broken:
            def get_description(self, fmt):
                raise RuntimeError("no")
        self.assertEqual(usbpopup.describe(Broken()), ("A USB device", ""))


class ThinDisks(unittest.TestCase):
    """Disks start small and give back the space of deleted files."""

    def test_new_machine_disks_give_space_back(self):
        root = machine(os="windows", disks=[("/b.raw", "raw", None)], iso="/w.iso")
        disks = mx.list_disks(root)
        self.assertEqual([d["discard"] for d in disks], ["unmap", "unmap"])
        self.assertEqual([d["discard"] for d in mx.list_disks(root, "cdrom")], ["default"])
        self.assertEqual(mx.mark_get(root, "thin-disks"), "yes")
        self.assertFalse(mx.thin_upgrade(root))

    def test_added_disks(self):
        root = machine()
        target = mx.add_disk(root, "/c.qcow2")
        self.assertEqual(mx.find_disk(root, target).find("driver").get("discard"), "unmap")
        target = mx.add_disk(root, "/r.qcow2", readonly=True)
        self.assertIsNone(mx.find_disk(root, target).find("driver").get("discard"))
        target = mx.add_disk(root, "/i.qcow2", discard="ignore")
        self.assertEqual(mx.find_disk(root, target).find("driver").get("discard"), "ignore")

    def test_old_machine_upgraded_once(self):
        root = mx.parse("""<domain type='kvm'><name>old</name><devices>
          <disk type='file' device='disk'><driver name='qemu' type='qcow2'/>
            <source file='/a.qcow2'/><target dev='vda' bus='virtio'/></disk>
          <disk type='file' device='disk'><driver name='qemu' type='qcow2' discard='ignore'/>
            <source file='/b.qcow2'/><target dev='vdb' bus='virtio'/></disk>
          <disk type='file' device='disk'><driver name='qemu' type='qcow2'/>
            <source file='/c.qcow2'/><target dev='vdc' bus='virtio'/><readonly/></disk>
          <disk type='file' device='cdrom'><driver name='qemu' type='raw'/>
            <source file='/d.iso'/><target dev='sda' bus='sata'/><readonly/></disk>
        </devices></domain>""")
        self.assertTrue(mx.thin_upgrade(root))
        self.assertEqual([d["discard"] for d in mx.list_disks(root)], ["unmap", "ignore", "default"])
        self.assertEqual(mx.list_disks(root, "cdrom")[0]["discard"], "default")
        mx.update_disk(root, "vda", {"discard": "default"})
        self.assertFalse(mx.thin_upgrade(root))
        self.assertEqual(mx.list_disks(root)[0]["discard"], "default")


if __name__ == "__main__":
    unittest.main(verbosity=1)
