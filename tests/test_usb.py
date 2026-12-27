#!/usr/bin/env python3
"""Unit tests of USB devices reaching the machine: enough SPICE channels,
passed through devices that may be unplugged, a plain word when this
computer gives no access to one, and remembered devices connected when
the screen opens. No libvirt, no GTK, no real USB device.

    python3 -I tests/test_usb.py
"""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from sonavm import host, usbpopup  # noqa: E402
from sonavm import machinexml as mx  # noqa: E402


def machine():
    return mx.new_machine({"name": "Test", "arch": "x86_64", "virt_type": "kvm", "emulator": "/bin/qemu",
                           "memory": 2048, "vcpus": 2, "os": "windows11", "disk": "/d/a.qcow2", "iso": None})


OLD = """<domain type="kvm"><name>Old</name><devices>
<controller type="usb" index="0" model="qemu-xhci" ports="15"/>
<redirdev bus="usb" type="spicevmc"/><redirdev bus="usb" type="spicevmc"/>
<hostdev mode="subsystem" type="usb" managed="yes"><source><vendor id="0x046d"/><product id="0xc52b"/></source></hostdev>
</devices></domain>"""


class Channels(unittest.TestCase):
    def test_four_devices_can_be_sent_from_the_screen(self):
        root = machine()
        mx.set_usb(root, {"controller": "usb3", "redirect": True})
        self.assertEqual(len(root.findall("devices/redirdev[@type='spicevmc']")), mx.USB_CHANNELS)
        self.assertEqual(mx.USB_CHANNELS, 4)

    def test_new_machines_get_them(self):
        root = machine()
        if mx.get_usb(root)["redirect"]:
            self.assertEqual(len(root.findall("devices/redirdev[@type='spicevmc']")), mx.USB_CHANNELS)

    def test_passed_through_devices_may_be_unplugged(self):
        root = machine()
        mx.set_usb(root, {"controller": "usb3", "redirect": True, "hostdevs": [("046d", "c52b")]})
        source = root.find("devices/hostdev[@type='usb']/source")
        self.assertEqual(source.get("startupPolicy"), "optional")
        self.assertEqual(mx.get_usb(root)["hostdevs"], [("0x046d", "0xc52b")])

    def test_older_machines_are_brought_up_to_date(self):
        root = mx.parse(OLD)
        self.assertTrue(mx.usb_upgrade(root))
        self.assertEqual(len(root.findall("devices/redirdev[@type='spicevmc']")), mx.USB_CHANNELS)
        self.assertEqual(root.find("devices/hostdev/source").get("startupPolicy"), "optional")
        self.assertFalse(mx.usb_upgrade(root), "the second time nothing changes")

    def test_a_machine_without_sending_gets_no_channels(self):
        root = machine()
        mx.set_usb(root, {"controller": "usb3", "redirect": False})
        self.assertFalse(mx.usb_upgrade(root))
        self.assertIsNone(root.find("devices/redirdev"))


class Access(unittest.TestCase):
    DEVICES = [{"vendor": "046d", "product": "c52b", "name": "Logitech Unifying Receiver", "bus": "1", "device": "4"},
               {"vendor": "0781", "product": "5567", "name": "SanDisk Cruzer Blade", "bus": "2", "device": "12"}]

    def test_plugged_in_and_allowed(self):
        found = host.usb_access([("0x0781", "0x5567")], self.DEVICES, access=lambda path, mode: True)
        self.assertEqual(found, {"missing": [], "denied": []})

    def test_unplugged(self):
        found = host.usb_access([("0x1234", "0x5678")], self.DEVICES, access=lambda path, mode: True)
        self.assertEqual(found["missing"], ["1234:5678"])

    def test_no_access(self):
        asked = []

        def access(path, mode):
            asked.append(path)
            return False
        found = host.usb_access([("0x0781", "0x5567")], self.DEVICES, access=access)
        self.assertEqual(asked, ["/dev/bus/usb/002/012"])
        self.assertEqual(found["denied"], [("SanDisk Cruzer Blade", "0781:5567", "/dev/bus/usb/002/012")])

    def test_the_words(self):
        text = host.usb_denied_text([("SanDisk Cruzer Blade", "0781:5567", "/dev/bus/usb/002/012")])
        self.assertIn("SanDisk Cruzer Blade", text)
        self.assertIn("/dev/bus/usb/002/012", text)
        self.assertIn('ATTR{idVendor}=="0781", ATTR{idProduct}=="5567"', text)
        self.assertIn("Settings, USB", text)


class Device:
    def __init__(self, maker, product, vendor, product_id):
        self.text = f"{maker}|{product}|{vendor:04x}|{product_id:04x}"

    def get_description(self, fmt):
        return self.text


class Remembered(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.path = Path(self.folder.name) / "usb-choices.json"

    def tearDown(self):
        self.folder.cleanup()

    def test_only_devices_remembered_for_this_machine(self):
        stick = Device("SanDisk", "Cruzer", 0x0781, 0x5567)
        mouse = Device("Logitech", "Receiver", 0x046d, 0xc52b)
        braille = Device("HumanWare", "Brailliant", 0x1c71, 0xc005)
        usbpopup.remember("m1", "0781:5567", usbpopup.CONNECT, self.path)
        usbpopup.remember("m1", "046d:c52b", usbpopup.KEEP, self.path)
        usbpopup.remember("m2", "1c71:c005", usbpopup.CONNECT, self.path)
        chosen = usbpopup.to_connect("m1", [stick, mouse, braille], path=self.path)
        self.assertEqual(chosen, [(stick, "SanDisk Cruzer")])
        self.assertEqual(usbpopup.to_connect("m3", [stick, mouse, braille], path=self.path), [])

    def test_a_device_already_connected_is_left(self):
        stick = Device("SanDisk", "Cruzer", 0x0781, 0x5567)
        usbpopup.remember("m1", "0781:5567", usbpopup.CONNECT, self.path)
        self.assertEqual(usbpopup.to_connect("m1", [stick], connected=lambda d: True, path=self.path), [])

    def test_no_free_channel_is_explained(self):
        self.assertIn("shut it down and start it again", usbpopup.help_for("No free USB channel").lower())
        self.assertIn("NixOS", usbpopup.help_for("Permission denied"))
        self.assertEqual(usbpopup.help_for("something else"), "")


if __name__ == "__main__":
    unittest.main(verbosity=1)
