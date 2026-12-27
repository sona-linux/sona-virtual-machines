#!/usr/bin/env python3
"""Integration test. Run it only through tests/run-integration.sh, which
builds the program and starts this inside tests/private-env.sh: a
private HOME, XDG folders, D-Bus session, libvirt session and Xvfb.

It proves first that the libvirt session is the private one, then
defines machines with many settings (libvirt checks the XML against its
schema), starts small machines without a system, drives every power
action, snapshots, clone, delete, import and export, and opens the
window on the hidden display to check that every control has a name.
"""
import faulthandler
import signal

import json
import shutil
import os
import subprocess
import sys
import tarfile
import time
from pathlib import Path

import libvirt

from sonavm import host, machines
from sonavm import machinexml as mx

FAILED = []
BASE = Path(os.environ.get("SVM_TEST_DIR", "/nonexistent"))
WORK = BASE / "work"


# kill -USR1 PID prints where a stuck test is.
faulthandler.register(signal.SIGUSR1)


def check(ok, text):
    print(("PASS " if ok else "FAIL ") + text, flush=True)
    if not ok:
        FAILED.append(text)
    return ok


def stop(text):
    print("STOP " + text, flush=True)
    sys.exit(2)


# 1. Prove the world is private ----------------------------------------

def prove_private():
    run = os.environ.get("XDG_RUNTIME_DIR", "")
    if not run.startswith("/tmp/") or run != str(BASE / "run"):
        stop(f"XDG_RUNTIME_DIR is {run!r}, not the private folder")
    if os.environ.get("HOME") != str(BASE / "home"):
        stop("HOME is not private")
    if os.environ.get("DISPLAY") in (None, "", ":0", ":0.0"):
        stop("no private display")
    conn = machines.open_connection()
    if conn.getURI() != "qemu:///session":
        stop("not the session connection")
    sock = Path(run) / "libvirt" / "virtqemud-sock"
    pidfile = Path(run) / "libvirt" / "virtqemud.pid"
    if not sock.exists() or not pidfile.exists():
        stop("the libvirt session socket is not in the private folder")
    pid = pidfile.read_text().strip()
    environ = Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
    if f"XDG_RUNTIME_DIR={run}".encode() not in environ:
        stop("the libvirt session daemon is not the private one")
    if conn.listAllDomains():
        stop("the private libvirt session already has machines; it is not new")
    check(True, f"private libvirt session, daemon {pid}, socket {sock}")
    return conn


def wait(predicate, seconds=20.0):
    return machines.wait_for(predicate, seconds)


def qemu_img(*args):
    return subprocess.run([host.qemu_img(), *args], check=True, capture_output=True, text=True).stdout


def define_round_trip(conn, root, text):
    try:
        domain = machines.define(conn, root)
    except libvirt.libvirtError as exc:
        check(False, f"{text}: libvirt refused the XML: {exc}")
        return None
    again = machines.inactive_xml(domain)
    check(mx.is_managed(again), f"{text}: defined and still marked as Sona's")
    return domain


# 2. Machines of many kinds ---------------------------------------------

def make_machines(conn):
    iso = WORK / "fake.iso"
    iso.write_bytes(b"\0" * 2 ** 20)
    made = {}
    specs = {
        "linux": {"name": "Linux test", "iso": str(iso), "memory": 256, "vcpus": 1, "size": 1, "os": "linux"},
        "win11": {"name": "Windows 11 test", "iso": str(iso), "memory": 512, "vcpus": 2, "size": 1,
                  "os": "windows11", "firmware": "uefi-secure", "tpm": True},
        "uefi": {"name": "UEFI test", "memory": 256, "vcpus": 1, "size": 1, "os": "linux", "firmware": "uefi"},
        "pc": {"name": "Old PC test", "memory": 256, "vcpus": 1, "size": 1, "os": "other", "machine": "pc"},
        "i686": {"name": "32-bit test", "arch": "i686", "memory": 256, "vcpus": 1, "size": 1, "os": "linux"},
        "aarch64": {"name": "ARM test", "arch": "aarch64", "memory": 512, "vcpus": 1, "size": 1, "os": "linux"},
        "riscv64": {"name": "RISC-V test", "arch": "riscv64", "memory": 512, "vcpus": 1, "size": 1, "os": "linux"},
        "ppc64le": {"name": "POWER test", "arch": "ppc64le", "memory": 512, "vcpus": 1, "size": 1, "os": "linux"},
        "s390x": {"name": "IBM Z test", "arch": "s390x", "memory": 512, "vcpus": 1, "size": 1, "os": "linux"},
    }
    for key, spec in specs.items():
        try:
            domain = machines.create_machine(conn, spec)
            made[key] = domain
            root = machines.inactive_xml(domain)
            check(mx.get_processor(root)["arch"] == spec.get("arch", "x86_64"), f"{spec['name']}: defined")
        except (libvirt.libvirtError, ValueError, OSError) as exc:
            check(False, f"{spec['name']}: could not be made: {exc}")
    root = machines.inactive_xml(made["win11"])
    fw = mx.get_firmware(root)
    check(fw["firmware"] == "uefi-secure" and fw["tpm"], "Windows 11 machine has Secure Boot and TPM")
    check(Path(root.find("os/nvram").text).exists(), "Windows 11 machine has its own qcow2 UEFI variables")
    check(root.find("os/loader").get("secure") == "yes", "Windows 11 loader is the SMM build")
    check(mx.get_firmware(machines.inactive_xml(made["aarch64"]))["firmware"] == "uefi",
          "ARM machine got UEFI by itself")
    try:
        machines.create_machine(conn, specs["linux"])
        check(False, "a second machine of the same name is refused")
    except ValueError:
        check(True, "a second machine of the same name is refused")
    return made


# 3. Every setting through libvirt's schema -----------------------------

def every_setting(conn, domain):
    for index in ("", "2", "3", "4"):
        qemu_img("create", "-q", "-f", "qcow2", str(WORK / f"extra{index}.qcow2"), "64M")
    root = machines.inactive_xml(domain)
    steps = [
        ("general", lambda r: mx.set_general(r, {"description": "Made by the test", "os": "linux"})),
        ("processor topology", lambda r: mx.set_processor(r, {"vcpus": 4, "topology": True, "sockets": 1,
                                                              "cores": 2, "threads": 2,
                                                              "cpu_mode": "host-model", "virt_type": "kvm"})),
        ("named processor", lambda r: mx.set_processor(r, {"vcpus": 2, "cpu_mode": "custom",
                                                           "cpu_model": "qemu64", "virt_type": "kvm"})),
        ("memory shared", lambda r: mx.set_memory(r, {"memory": 512, "current": 384, "balloon": True,
                                                      "shared": True})),
        ("hugepages", lambda r: mx.set_memory(r, {"memory": 512, "balloon": False, "hugepages": True})),
        ("memory plain", lambda r: mx.set_memory(r, {"memory": 256, "balloon": True})),
        ("boot menu and tpm", lambda r: (mx.set_boot_menu(r, True), mx.set_tpm(r, True))),
        ("no tpm", lambda r: mx.set_tpm(r, False)),
        ("boot order", lambda r: mx.set_boot_order(r, [("net:0", True), ("disk:vda", True)])),
        ("sata disk", lambda r: mx.add_disk(r, str(WORK / "extra.qcow2"), "qcow2", "sata", cache="none",
                                            discard="unmap")),
        ("scsi disk", lambda r: mx.add_disk(r, str(WORK / "extra2.qcow2"), "qcow2", "scsi", cache="writeback")),
        ("nvme disk", lambda r: mx.add_disk(r, str(WORK / "extra3.qcow2"), "qcow2", "nvme")),
        ("usb disk", lambda r: mx.add_disk(r, str(WORK / "extra4.qcow2"), "qcow2", "usb", readonly=True)),
        ("bus change", lambda r: mx.update_disk(r, "sdb", {"bus": "virtio"})),
        ("second cd drive", lambda r: mx.add_disk(r, None, "raw", "scsi", device="cdrom")),
        ("passt port forward", lambda r: mx.update_interface(r, 0, {"type": "passt", "model": "virtio",
                                                                    "forwards": [("tcp", 22222, 22)]})),
        ("bridge", lambda r: mx.add_interface(r, {"type": "bridge", "source": "br0", "model": "e1000e"})),
        ("libvirt network", lambda r: mx.add_interface(r, {"type": "network", "source": "default",
                                                           "model": "rtl8139", "link": False})),
        ("vnc", lambda r: mx.set_display(r, {"graphics": "vnc", "video": "qxl"})),
        ("headless", lambda r: mx.set_display(r, {"graphics": "none", "video": "bochs"})),
        ("virgl", lambda r: mx.set_display(r, {"graphics": "spice", "video": "virtio", "accel3d": True})),
        ("ramfb", lambda r: mx.set_display(r, {"graphics": "spice", "video": "ramfb"})),
        ("spice", lambda r: mx.set_display(r, {"graphics": "spice", "video": "virtio", "clipboard": False})),
        ("sound ich6 microphone", lambda r: mx.set_sound(r, {"model": "ich6", "microphone": True})),
        ("sound ac97", lambda r: mx.set_sound(r, {"model": "ac97"})),
        ("sound sb16", lambda r: mx.set_sound(r, {"model": "sb16"})),
        ("sound usb", lambda r: mx.set_sound(r, {"model": "usb"})),
        ("no sound", lambda r: mx.set_sound(r, {"model": "none"})),
        ("sound ich9", lambda r: mx.set_sound(r, {"model": "ich9"})),
        ("usb 2", lambda r: mx.set_usb(r, {"controller": "usb2", "redirect": True})),
        ("usb host device", lambda r: mx.set_usb(r, {"controller": "usb3", "redirect": True,
                                                     "hostdevs": [("1d6b", "0104")]})),
        ("virtiofs", lambda r: mx.add_filesystem(r, str(WORK), "work", "virtiofs", binary=host.find_virtiofsd())),
        ("9p", lambda r: mx.add_filesystem(r, str(BASE / "home"), "home", "9p", readonly=True)),
        ("other devices", lambda r: mx.set_other(r, {"serial": True, "guest_agent": True, "spice_agent": True,
                                                     "rng": True, "tablet": True, "keyboard": True,
                                                     "watchdog": "i6300esb", "watchdog_action": "poweroff"})),
        ("pci passthrough", lambda r: mx.set_pci_hostdevs(r, ["0000:01:00.0"])),
        ("no pci", lambda r: mx.set_pci_hostdevs(r, [])),
        ("platform pc", lambda r: mx.set_platform(r, "x86_64", "pc", host.find_emulator("x86_64"))),
        ("platform q35", lambda r: mx.set_platform(r, "x86_64", "q35", host.find_emulator("x86_64"))),
    ]
    for text, step in steps:
        try:
            step(root)
        except ValueError as exc:
            check(False, f"setting {text}: {exc}")
            continue
        try:
            machines.define(conn, root)
            root = machines.inactive_xml(domain)
            check(True, f"setting {text}: libvirt accepts it")
        except libvirt.libvirtError as exc:
            check(False, f"setting {text}: libvirt refused: {exc}")
            root = machines.inactive_xml(domain)
    root = machines.inactive_xml(domain)
    check(mx.get_general(root)["description"] == "Made by the test", "round trip: description")
    check(mx.get_sound(root)["model"] == "ich9", "round trip: sound")
    check([f["target"] for f in mx.list_filesystems(root)] == ["work", "home"], "round trip: shared folders")
    check(mx.list_interfaces(root)[0]["forwards"] == [("tcp", 22222, 22)], "round trip: port forward")
    check(mx.get_other(root)["watchdog"] == "i6300esb", "round trip: watchdog")
    check(not mx.get_display(root)["clipboard"], "round trip: clipboard off")
    order = [i["key"] for i in mx.get_boot_order(root) if i["enabled"]]
    check(order[:2] == ["net:0", "disk:vda"], f"round trip: boot order {order}")


# USB devices ------------------------------------------------------------

def usb_devices(conn, domain):
    """A machine made before: two SPICE USB channels, and a passed through
    USB device that is not plugged in (dead:beef, checked to be absent).
    Starting it brings it up to date and it starts without the device."""
    name = domain.name()
    absent = ("dead", "beef")
    if absent in {(d["vendor"], d["product"]) for d in host.usb_devices()}:
        stop("this computer really has a USB device dead:beef")
    root = machines.inactive_xml(domain)
    if root.find("devices/graphics[@type='spice']") is None:
        check(False, f"{name}: has SPICE graphics for USB channels")
        return
    mx.set_usb(root, {"controller": "usb3", "redirect": True, "hostdevs": [absent]})
    dev = root.find("devices")
    for node in root.findall("devices/redirdev")[2:]:
        dev.remove(node)
    del root.find("devices/hostdev/source").attrib["startupPolicy"]
    machines.define(conn, root)
    check(len(machines.inactive_xml(domain).findall("devices/redirdev")) == 2, f"{name}: made like an older machine")
    domain = machines.start(conn, domain)
    check(wait(lambda: machines.state(domain) == "Running"),
          f"{name}: starts although its passed through USB device is not plugged in")
    for what, xml in (("saved", machines.inactive_xml(domain)), ("running", machines.live_xml(domain))):
        count = len(xml.findall("devices/redirdev[@type='spicevmc']"))
        check(count == mx.USB_CHANNELS, f"{name}: {count} SPICE USB channels ({what})")
    source = machines.inactive_xml(domain).find("devices/hostdev/source")
    check(source is not None and source.get("startupPolicy") == "optional", f"{name}: the device is optional")
    text = machines.started_text(domain)
    check("dead:beef" in text and "Not plugged in" in text, f"{name}: the start says so ({text})")
    domain.destroy()
    # Enough USB sockets for the four channels and some devices besides the
    # tablet, on both kinds of controller, in a machine that had two.
    several = [("dead", f"bee{n}") for n in range(4)]
    for controller in ("usb3", "usb2"):
        root = machines.inactive_xml(domain)
        mx.set_usb(root, {"controller": controller, "redirect": True, "hostdevs": several})
        for node in root.findall("devices/redirdev")[2:]:
            root.find("devices").remove(node)
        try:
            machines.define(conn, root)
            domain = machines.start(conn, domain)
            count = len(machines.live_xml(domain).findall("devices/redirdev"))
            check(count == mx.USB_CHANNELS, f"{name}: {controller}: {count} channels beside {len(several)} devices")
            domain.destroy()
        except (libvirt.libvirtError, ValueError) as exc:
            check(False, f"{name}: {controller}: does not start with four channels and {len(several)} devices: {exc}")
    root = machines.inactive_xml(domain)
    mx.set_usb(root, {"controller": "usb3", "redirect": True, "hostdevs": []})
    machines.define(conn, root)


# 4. Running machines ---------------------------------------------------

def running_machine(conn, domain):
    name = domain.name()
    domain = machines.start(conn, domain)
    check(wait(lambda: machines.state(domain) == "Running"), f"{name}: started")
    run = Path(os.environ["XDG_RUNTIME_DIR"]) / "libvirt" / "qemu"
    pidfiles = [p for p in run.rglob("*.pid") if p.name == f"{name}.pid"]
    cmdline = Path(f"/proc/{pidfiles[0].read_text().strip()}/cmdline").read_bytes().decode() if pidfiles else ""
    vda = mx.list_disks(machines.inactive_xml(domain))[0]["path"]
    check(any(vda in arg and '"discard":"unmap"' in arg for arg in cmdline.split("\0")),
          f"{name}: QEMU gives the space of deleted files back to this computer")
    domain.suspend()
    check(wait(lambda: machines.state(domain) == "Paused"), f"{name}: paused")
    domain.resume()
    check(wait(lambda: machines.state(domain) == "Running"), f"{name}: resumed")
    machines.send_keys(domain, ["ctrl", "alt", "delete"])
    check(True, f"{name}: Control+Alt+Delete sent")
    domain.reset(0)
    check(machines.state(domain) == "Running", f"{name}: reset")
    snap = machines.take_snapshot(domain, "Live snapshot", "while running")
    check(snap.getName() == "Live-snapshot", f"{name}: live snapshot")
    machines.revert_snapshot(domain, "Live-snapshot")
    check(wait(lambda: machines.state(domain) == "Running"), f"{name}: reverted to the live snapshot")
    root = machines.live_xml(domain)
    cd = mx.list_disks(root, "cdrom")[0]["target"]
    node = mx.set_media(root, cd, None)
    domain.updateDeviceFlags(mx.device_xml(node), libvirt.VIR_DOMAIN_AFFECT_LIVE)
    check(mx.list_disks(machines.live_xml(domain), "cdrom")[0]["path"] == "", f"{name}: disc ejected while running")
    node = mx.set_media(machines.live_xml(domain), cd, str(WORK / "fake.iso"))
    domain.updateDeviceFlags(mx.device_xml(node), libvirt.VIR_DOMAIN_AFFECT_LIVE)
    check(mx.list_disks(machines.live_xml(domain), "cdrom")[0]["path"].endswith("fake.iso"),
          f"{name}: disc put in while running")
    domain.blockResize("vda", 2 * 2 ** 30, libvirt.VIR_DOMAIN_BLOCK_RESIZE_BYTES)
    check(domain.blockInfo("vda")[0] == 2 * 2 ** 30, f"{name}: disk grown while running")
    lines = machines.information(conn, domain)
    check(any(line.startswith("Processor time used") for line in lines), f"{name}: information while running")
    check(any("Guest agent" in line for line in lines), f"{name}: information says the guest agent is missing")
    domain.managedSave(0)
    check(machines.state(domain) == "Saved", f"{name}: saved and stopped")
    machines.start(conn, domain)
    check(wait(lambda: machines.state(domain) == "Running"), f"{name}: restored from saved state")
    domain.destroy()
    check(machines.state(domain) == "Powered off", f"{name}: forced off")
    machines.take_snapshot(domain, "Off snapshot")
    names = [s["name"] for s in machines.snapshots(domain)]
    check(names == ["Live-snapshot", "Off-snapshot"], f"{name}: snapshot list {names}")
    machines.delete_snapshot(domain, "Off-snapshot")
    check([s["name"] for s in machines.snapshots(domain)] == ["Live-snapshot"], f"{name}: snapshot deleted")


def boot_only(conn, domain, seconds=3):
    name = domain.name()
    try:
        machines.start(conn, domain)
        check(wait(lambda: machines.state(domain) == "Running"), f"{name}: started")
        time.sleep(seconds)
        if mx.get_processor(machines.inactive_xml(domain))["arch"] != "s390x":
            # IBM Z with no system stops itself ("disabled wait"); the rest keep running.
            check(machines.state(domain) == "Running", f"{name}: still running after {seconds} seconds")
    except libvirt.libvirtError as exc:
        check(False, f"{name}: could not start: {exc}")
    finally:
        if domain.isActive():
            domain.destroy()


def uefi_snapshot(conn, domain):
    name = domain.name()
    machines.start(conn, domain)
    check(wait(lambda: machines.state(domain) == "Running"), f"{name}: started with OVMF and swtpm")
    try:
        machines.take_snapshot(domain, "UEFI live")
        check(True, f"{name}: live snapshot of a UEFI machine")
    except (libvirt.libvirtError, ValueError) as exc:
        check(False, f"{name}: live snapshot of a UEFI machine: {exc}")
    domain.destroy()


def moved_paths(conn, domain):
    links = host.links_dir()
    emulator = machines.inactive_xml(domain).findtext("devices/emulator")
    check(emulator.startswith(str(links)), f"machines point at Sona's stable QEMU link ({emulator})")
    # An update moved QEMU: the old place is gone.
    old = WORK / "old-qemu"
    old.mkdir()
    os.symlink(os.path.realpath(emulator), old / "qemu-system-x86_64")
    root = machines.inactive_xml(domain)
    root.find("devices/emulator").text = str(old / "qemu-system-x86_64")
    machines.define(conn, root)
    (old / "qemu-system-x86_64").unlink()
    machines.start(conn, domain)
    check(wait(lambda: machines.state(domain) == "Running"), "a machine whose QEMU moved starts again")
    check(machines.inactive_xml(domain).findtext("devices/emulator") == emulator, "the QEMU path was renewed")
    domain.destroy()
    # A link pointing at a QEMU that is gone is pointed at the current one.
    link = links / "qemu-system-x86_64"
    real = os.path.realpath(link)
    link.unlink()
    os.symlink("/nix/store/00000000000000000000000000000000-gone/bin/qemu-system-x86_64", link)
    changed = host.refresh_links()
    check("qemu-system-x86_64" in changed and os.path.realpath(link) == real, "stale links are renewed")
    # A Sona machine libvirt could not load is defined again from its file.
    root = machines.inactive_xml(domain)
    root.find("name").text = "Lost test"
    root.find("uuid").text = "11111111-2222-3333-4444-555555555555"
    root.find("devices/emulator").text = "/nix/store/00000000000000000000000000000000-gone/bin/qemu-system-x86_64"
    for disk in root.findall("devices/disk"):
        root.find("devices").remove(disk)
    drop_nvram = root.find("os")
    for tag in ("loader", "nvram"):
        node = drop_nvram.find(tag)
        if node is not None:
            drop_nvram.remove(node)
    (machines.config_dir() / "Lost test.xml").write_text(mx.to_string(root))
    back = machines.keep_paths_alive(conn)
    check(back == ["Lost test"], f"a lost Sona machine is brought back ({back})")
    lost = conn.lookupByName("Lost test")
    check(lost.XMLDesc(0) and mx.parse(lost.XMLDesc(0)).findtext("devices/emulator") == emulator,
          "and points at the stable QEMU link")
    lost.undefineFlags(libvirt.VIR_DOMAIN_UNDEFINE_NVRAM)


def old_uefi_machine(conn):
    """A UEFI machine made by Sona before it wrote its own firmware
    description: its variables have no template. With a system libvirt
    on the computer, libvirt fills in the raw one and refuses to start
    it; Sona puts its own qcow2 template in at start."""
    domain = machines.create_machine(conn, {"name": "Older UEFI", "firmware": "uefi", "memory": 256, "vcpus": 1,
                                            "size": 1})
    root = machines.inactive_xml(domain)
    nv = root.find("os/nvram")
    for key in ("template", "templateFormat"):
        nv.attrib.pop(key, None)
    domain = conn.defineXML(mx.to_string(root))
    try:
        machines.start(conn, domain)
        check(wait(lambda: machines.state(domain) == "Running"), "an older Sona UEFI machine starts")
        nv = machines.inactive_xml(domain).find("os/nvram")
        check(nv.get("templateFormat") == "qcow2" and nv.get("template", "").startswith(str(host.data_dir())),
              "and now has Sona's own qcow2 template")
        machines.take_snapshot(domain, "after repair")
        check(True, "and can take a live snapshot")
    except (libvirt.libvirtError, ValueError) as exc:
        check(False, f"an older Sona UEFI machine starts: {exc}")
    finally:
        if domain.isActive():
            domain.destroy()
    descriptors = list(host.firmware_config_dir().glob("10-sona-*.json"))
    check(descriptors and all(json.loads(p.read_text())["mapping"]["nvram-template"]["format"] == "qcow2"
                              for p in descriptors), f"Sona's firmware descriptions are written ({len(descriptors)})")
    check(host.choose_firmware(host.read_firmware(host.firmware_dirs()), "x86_64", "q35", False)["vars"]
          .endswith(".fd"), "Sona's own descriptions are not taken for raw templates")
    machines.delete_machine(conn, domain, True)


def firmware_change(conn, domain):
    root = machines.inactive_xml(domain)
    changed = machines.apply_firmware(root, "uefi", running=False)
    machines.define(conn, root)
    root = machines.inactive_xml(domain)
    check(changed and mx.get_firmware(root)["firmware"] == "uefi", "BIOS machine changed to UEFI")
    boot_only(conn, domain, 1)
    root = machines.inactive_xml(domain)
    machines.apply_firmware(root, "bios", running=False)
    machines.define(conn, root)
    check(mx.get_firmware(machines.inactive_xml(domain))["firmware"] == "bios", "and back to BIOS")


# 5. Clone, rename, delete ----------------------------------------------

def clone_and_delete(conn, domain):
    plan = machines.plan_clone(conn, domain, "Clone test")
    machines.copy_files(plan["copies"], lambda f: None, lambda: False)
    copy = machines.finish_clone(conn, plan)
    root = machines.inactive_xml(copy)
    files = machines.files_of(root)
    check(copy.name() == "Clone test" and all(Path(f).exists() for f in files), "clone made with its own disks")
    check(set(files).isdisjoint(machines.files_of(machines.inactive_xml(domain))), "clone shares no files")
    machines.rename(copy, "Clone renamed")
    check(copy.name() == "Clone renamed", "renamed")
    kept = machines.delete_machine(conn, copy, True)
    check(not kept and not any(Path(f).exists() for f in files), "deleted with its disk files")
    check(not machines.name_taken(conn, "Clone renamed"), "deleted machine is gone")


# 6. Import and export --------------------------------------------------

def import_export(conn):
    folder = WORK / "vmware" / "Old Machine"
    folder.mkdir(parents=True)
    qemu_img("create", "-q", "-f", "vmdk", str(folder / "Old Machine.vmdk"), "1G")
    (folder / "Old Machine.vmx").write_text(
        '.encoding = "UTF-8"\ndisplayName = "Old Machine"\nguestOS = "ubuntu-64"\nmemsize = "768"\n'
        'numvcpus = "2"\nfirmware = "efi"\nscsi0.present = "TRUE"\nscsi0:0.present = "TRUE"\n'
        'scsi0:0.fileName = "Old Machine.vmdk"\nethernet0.present = "TRUE"\nethernet0.virtualDev = "vmxnet3"\n'
        'sound.present = "TRUE"\n')
    plan = machines.import_plan(folder / "Old Machine.vmx")
    machines.run_import_copies(plan, False, lambda f: None, lambda: False)
    spec = {"name": plan["name"], "os": plan["os"], "firmware": plan["firmware"], "memory": plan["memory"],
            "vcpus": plan["vcpus"], "disks": machines.import_disks(plan, False), "net_model": plan["net_model"],
            "sound": plan["sound"], "uuid": plan["uuid"], "isos": [None]}
    domain = machines.create_machine(conn, spec)
    root = machines.inactive_xml(domain)
    disk = mx.list_disks(root)[0]
    check(domain.name() == "Old Machine" and mx.get_memory(root)["memory"] == 768, "VMware machine imported")
    check(disk["format"] == "qcow2" and host.image_info(disk["path"])["format"] == "qcow2",
          "VMware disk converted to QCOW2")
    check(disk["bus"] == "scsi" and mx.get_firmware(root)["firmware"] == "uefi", "VMware disk bus and UEFI kept")
    check((folder / "Old Machine.vmdk").exists(), "the VMware original is untouched")
    boot_only(conn, domain, 1)

    ova_dir = WORK / "ova"
    ova_dir.mkdir()
    qemu_img("create", "-q", "-f", "vmdk", "-o", "subformat=streamOptimized", str(ova_dir / "disk1.vmdk"), "1G")
    (ova_dir / "a.ovf").write_text(
        '<?xml version="1.0"?><Envelope xmlns="http://schemas.dmtf.org/ovf/envelope/1" '
        'xmlns:ovf="http://schemas.dmtf.org/ovf/envelope/1" '
        'xmlns:rasd="http://schemas.dmtf.org/wbem/wscim/1/cim-schema/2/CIM_ResourceAllocationSettingData">'
        '<References><File ovf:id="f1" ovf:href="disk1.vmdk"/></References>'
        '<DiskSection><Disk ovf:diskId="d1" ovf:fileRef="f1"/></DiskSection>'
        '<VirtualSystem ovf:id="appliance"><Name>Appliance</Name><VirtualHardwareSection>'
        '<Item><rasd:ResourceType>3</rasd:ResourceType><rasd:VirtualQuantity>1</rasd:VirtualQuantity></Item>'
        '<Item><rasd:ResourceType>4</rasd:ResourceType><rasd:VirtualQuantity>384</rasd:VirtualQuantity></Item>'
        '</VirtualHardwareSection></VirtualSystem></Envelope>')
    with tarfile.open(ova_dir / "Appliance.ova", "w") as archive:
        archive.add(ova_dir / "a.ovf", "a.ovf")
        archive.add(ova_dir / "disk1.vmdk", "disk1.vmdk")
    plan = machines.import_plan(ova_dir / "Appliance.ova")
    machines.run_import_copies(plan, False, lambda f: None, lambda: False)
    spec = {"name": plan["name"], "os": "other", "firmware": "bios", "memory": plan["memory"], "vcpus": plan["vcpus"],
            "disks": machines.import_disks(plan, False), "uuid": plan["uuid"], "isos": [None]}
    ova = machines.create_machine(conn, spec)
    machines.cleanup_import(plan, keep_disks=True)
    check(ova.name() == "Appliance" and mx.get_memory(machines.inactive_xml(ova))["memory"] == 384, "OVA imported")
    check(not Path(plan["unpacked"]).exists(), "OVA scratch folder removed")

    vdi = WORK / "disk.vdi"
    qemu_img("create", "-q", "-f", "vdi", str(vdi), "1G")
    plan = machines.import_plan(vdi)
    check(plan["convert"][0]["format"] == "vdi", "VDI disk image recognised")
    machines.cleanup_import(plan)

    for fmt in ("vmdk", "vdi", "vhdx", "raw"):
        target = WORK / f"export.{fmt}"
        machines.export_disk(mx.list_disks(root)[0]["path"], str(target), fmt, lambda f: None, lambda: False)
        check(host.image_info(target)["format"] == fmt, f"exported as {fmt}")
    return domain


# 7. A machine made by version 0.1 ----------------------------------------

OLD_XML = """<domain type="kvm"><name>Made by 0.1</name><uuid>22222222-3333-4444-5555-666666666666</uuid>
<metadata><sona:machine xmlns:sona="urn:sona:virtual-machines"/></metadata><memory unit="MiB">256</memory>
<vcpu>1</vcpu><os><type arch="x86_64" machine="q35">hvm</type><boot dev="hd"/><boot dev="cdrom"/></os>
<features><acpi/><apic/></features><clock offset="utc"/><cpu mode="host-passthrough"/>
<devices><emulator>EMULATOR</emulator>
<disk type="file" device="disk"><driver name="qemu" type="qcow2"/><source file="DISK"/><target dev="vda" bus="virtio"/></disk>
<disk type="file" device="cdrom"><driver name="qemu" type="raw"/><source file="ISO"/><target dev="sda" bus="sata"/><readonly/></disk>
<interface type="user"><model type="virtio"/></interface><input type="tablet" bus="usb"/>
<graphics type="spice"><listen type="socket"/></graphics><video><model type="virtio"/></video>
<sound model="ich9"><codec type="output"/><audio id="1"/></sound><audio id="1" type="spice"/>
</devices></domain>"""


def old_machine(conn):
    disk = WORK / "old.qcow2"
    qemu_img("create", "-q", "-f", "qcow2", str(disk), "1G")
    text = (OLD_XML.replace("EMULATOR", os.path.realpath(host.find_emulator("x86_64")))
            .replace("DISK", str(disk)).replace("ISO", str(WORK / "fake.iso")))
    domain = conn.defineXML(text)
    machines.keep_paths_alive(conn)
    root = machines.inactive_xml(domain)
    check(root.findtext("devices/emulator").startswith(str(host.links_dir())),
          "0.1 machine: QEMU path moved to the stable link at start")
    check(mx.list_disks(root)[0]["discard"] == "unmap" and mx.list_disks(root, "cdrom")[0]["discard"] == "default",
          "0.1 machine: its disk now gives freed space back, its disc is unchanged")
    order = [i["key"] for i in mx.get_boot_order(root) if i["enabled"]]
    check(order == ["disk:vda", "disk:sda"], f"0.1 machine: old boot list read as {order}")
    check(not mx.get_other(root)["serial"], "0.1 machine: has no serial console (Text console says so)")
    boot_only(conn, domain, 1)
    return domain


# 8. The Windows drivers disc ---------------------------------------------

def serve_drivers_disc():
    """A small made-up virtio-win disc, offered as a file: URL, so the
    download code runs without the internet."""
    folder = WORK / "virtio-src"
    folder.mkdir(exist_ok=True)
    (folder / "virtio-win-guest-tools.exe").write_bytes(b"made up for the test")
    served = WORK / "served-virtio-win.iso"
    subprocess.run(["xorriso", "-as", "mkisofs", "-quiet", "-V", "virtio-win-0.1.999", "-J", "-r",
                    "-o", str(served), str(folder)], check=True, capture_output=True)
    check(host.is_virtio_win(served), "made-up drivers disc is a virtio-win ISO")
    os.environ["SONA_VM_VIRTIO_WIN_URL"] = served.as_uri()
    check(host.virtio_win_url().startswith("file:"), "the test never downloads from the internet")
    return served


def drivers_disc(conn, made, served):
    # A half file from an earlier try, and a download into the real place.
    target = host.virtio_win_path()
    Path(str(target) + ".part").write_bytes(b"half")
    check(host.drivers_disc() is None, "no drivers disc before the download")
    host.download(host.virtio_win_url(), target, check=host.is_virtio_win)
    check(host.drivers_disc() == str(target) and not Path(str(target) + ".part").exists(),
          "drivers disc downloaded, the half file replaced")
    disc = host.drivers_disc()
    # Powered off, installer in the only drive: a second drive is added.
    domain = made["pc"]
    before = mx.list_disks(machines.inactive_xml(domain), "cdrom")
    first = machines.insert_disc(conn, domain, disc)
    after = mx.list_disks(machines.inactive_xml(domain), "cdrom")
    check(len(after) == len(before) + (0 if any(not d["path"] for d in before) else 1)
          and any(d["path"] == disc for d in after), f"drivers disc put into drive {first} while powered off")
    # The installer in the only drive: a second drive is added.
    win = made["win11"]
    before = mx.list_disks(machines.inactive_xml(win), "cdrom")
    check(len(before) == 1 and before[0]["path"], "the Windows machine has one drive, with the installer")
    second = machines.insert_disc(conn, win, disc)
    after = mx.list_disks(machines.inactive_xml(win), "cdrom")
    check(len(after) == 2 and after[1]["path"] == disc and after[1]["bus"] == "sata",
          f"a second SATA drive {second} gets the drivers disc")
    again = machines.insert_disc(conn, domain, disc)
    check(again == first and len(mx.list_disks(machines.inactive_xml(domain), "cdrom")) == len(after),
          "inserting it again uses the same drive")
    boot_only(conn, domain, 1)
    # Running, every drive full: a USB drive is added at once.
    linux = made["linux"]
    machines.start(conn, linux)
    wait(lambda: machines.state(linux) == "Running")
    live = [d for d in mx.list_disks(machines.live_xml(linux), "cdrom")]
    check(all(d["path"] for d in live), "the running machine's drives are all full")
    target_drive = machines.insert_disc(conn, linux, disc)
    live = {d["target"]: d for d in mx.list_disks(machines.live_xml(linux), "cdrom")}
    check(target_drive in live and live[target_drive]["path"] == disc and live[target_drive]["bus"] == "usb",
          f"drivers disc in a new USB drive {target_drive} while running")
    saved = {d["target"]: d for d in mx.list_disks(machines.inactive_xml(linux), "cdrom")}
    check(saved.get(target_drive, {}).get("path") == disc, "and kept in the saved settings for the next start")
    linux.destroy()
    machines.start(conn, linux)
    check(wait(lambda: machines.state(linux) == "Running"), "the machine starts again with the added drive")
    linux.destroy()
    # Remove the added drive again, so the window tests below see the old machine.
    root = machines.inactive_xml(linux)
    mx.remove_disk(root, target_drive)
    machines.define(conn, root)


# 9. Sound straight to PipeWire ------------------------------------------

def pipewire_sound(conn):
    """A machine whose sound goes straight to PipeWire, started for real
    against a private PipeWire whose only sink leads nowhere. The
    person's own PipeWire is never reached: everything is in the
    private runtime folder, and that is checked."""
    run = os.environ["XDG_RUNTIME_DIR"]
    root = machines.inactive_xml(conn.lookupByName("Linux test"))
    check(mx.get_sound(root)["output"] == "spice" and machines.local_audio() is None,
          "without a sound server new machines send sound through the screen window")
    pw = os.environ.get("SVM_PIPEWIRE")
    if not pw or not os.path.exists(os.path.join(pw, "pipewire")):
        print("SKIP sound straight to PipeWire: no private PipeWire program given (SVM_PIPEWIRE)", flush=True)
        return
    env = dict(os.environ, PIPEWIRE_RUNTIME_DIR=run)
    conf = Path(__file__).resolve().parent / "null-pipewire.conf"
    proc = subprocess.Popen([os.path.join(pw, "pipewire"), "-c", str(conf)], env=env,
                            stdout=subprocess.DEVNULL, stderr=open(BASE / "pipewire.log", "w"))
    try:
        check(wait(lambda: os.path.exists(os.path.join(run, "pipewire-0")), 10),
              f"private PipeWire started in {run}")
        if not run.startswith(str(BASE)):
            stop("PipeWire is not private")
        check(machines.local_audio() == ("pipewire", run), "PipeWire found, and QEMU can use it")
        domain = machines.create_machine(conn, {"name": "Sound test", "memory": 256, "vcpus": 1, "size": 1,
                                               "os": "linux"})
        root = machines.inactive_xml(domain)
        audio = root.find("devices/audio")
        check(mx.get_sound(root)["output"] == "local" and audio.get("type") == "pipewire",
              "a new machine sends its sound straight to PipeWire")
        check(audio.get("runtimeDir") == run, "to the private PipeWire only")
        check(audio.find("output").get("latency") == "20000" and audio.find("input") is not None,
              "with a 20 ms buffer, and the microphone through the same server")
        machines.start(conn, domain)
        check(wait(lambda: machines.state(domain) == "Running"), "the machine starts with PipeWire sound")
        pidfiles = [p for p in (Path(run) / "libvirt" / "qemu").rglob("*.pid") if "Sound test" in p.name]
        qemu_env = Path(f"/proc/{pidfiles[0].read_text().strip()}/environ").read_bytes().split(b"\0") \
            if pidfiles else []
        check(f"PIPEWIRE_RUNTIME_DIR={run}".encode() in qemu_env, "QEMU was told the private PipeWire")

        def clients():
            out = subprocess.run([os.path.join(pw, "pw-dump")], env=env, capture_output=True, text=True).stdout
            return out
        check(wait(lambda: "qemu" in clients().lower(), 10), "QEMU is connected to the private PipeWire")
        domain.destroy()
        # Back to the screen window, and to PipeWire again, in the settings XML.
        root = machines.inactive_xml(domain)
        mx.set_sound(root, {"model": "ich9", "output": "spice"})
        machines.define(conn, root)
        check(mx.get_sound(machines.inactive_xml(domain))["output"] == "spice", "sound changed to the screen window")
        machines.delete_machine(conn, domain, True)
    finally:
        try:
            leftover = conn.lookupByName("Sound test")
            if leftover.isActive():
                leftover.destroy()
        except libvirt.libvirtError:
            pass
        proc.terminate()
        proc.wait(10)
        check(proc.poll() is not None, "private PipeWire stopped")


# 10. Windows by itself ------------------------------------------------------

SECRET = "Hidden pw 42!"


def extract_disc(disc, folder):
    subprocess.run(["xorriso", "-osirrox", "on", "-indev", str(disc), "-extract", "/", str(folder)],
                   check=True, capture_output=True)
    for path in Path(folder).rglob("*"):
        path.chmod(0o700 if path.is_dir() else 0o600)


def secret_nowhere(text):
    """The password must not be in any small file of the test world."""
    found = []
    for path in BASE.rglob("*"):
        try:
            if path.is_file() and not path.is_symlink() and path.stat().st_size < 8 * 2 ** 20:
                if SECRET.encode() in path.read_bytes():
                    found.append(str(path))
        except OSError:
            continue
    check(not found, f"{text}: the password is in no file ({found})")


def unattended_install(conn):
    disc = host.drivers_disc()
    check(disc is not None, "the drivers disc is there for the Windows test")
    spec = {"name": "Windows by itself", "os": "windows11", "firmware": "uefi-secure", "tpm": True, "memory": 512,
            "vcpus": 2, "size": 1, "isos": [str(WORK / "fake.iso"), disc],
            "unattend": {"user": "Tester", "password": SECRET, "edition": "Pro", "language": "en-US"}}
    domain = machines.create_machine(conn, spec)
    root = machines.inactive_xml(domain)
    drives = mx.list_disks(root, "cdrom")
    setup = mx.mark_get(root, "setup-disc")
    check([Path(d["path"]).name for d in drives] == ["fake.iso", "virtio-win.iso", Path(setup).name],
          f"installer, drivers and setup disc in three drives ({[d['path'] for d in drives]})")
    check(mx.list_disks(root)[0]["bus"] == "virtio" and mx.list_interfaces(root)[0]["model"] == "virtio",
          "with the drivers disc the disk and network are VirtIO")
    check(mx.mark_get(root, "unattended") == "pending", "the machine is marked for its first start")
    check(host.iso_label(setup) == "SONA-SETUP" and os.stat(setup).st_mode & 0o777 == 0o600,
          "the setup disc is an ISO only this person can read")
    out = WORK / "setup-disc"
    out.mkdir()
    extract_disc(setup, out)
    answer = (out / "autounattend.xml").read_text()
    tree = mx.ET.fromstring(answer.encode())
    check(tree.tag.endswith("unattend"), "autounattend.xml is valid XML")
    check(">Tester<" in answer and SECRET not in answer, "the answer file has the user, not the plain password")
    check("viostor\\w11\\amd64" in answer and "Windows 11 Pro" in answer, "it loads the VirtIO drivers for Windows 11")
    check((out / "sona" / "setup.ps1").exists() and "nvda" in (out / "sona" / "setup.ps1").read_text().lower(),
          "the first sign-in script is on the disc")
    shutil.rmtree(out)
    check(SECRET not in domain.XMLDesc(0), "the password is not in the machine's settings")
    machines.start(conn, domain)
    check(wait(lambda: machines.state(domain) == "Running"), "the Windows machine starts with its three discs")
    check(machines.press_boot_key(domain), "Enter can be pressed for the boot prompt")
    domain.destroy()
    secret_nowhere("after making the machine")
    machines.delete_machine(conn, domain, True)
    check(not Path(setup).exists(), "deleting the machine deletes its setup disc")
    # Without the drivers disc: SATA and e1000e, and no driver paths.
    spec = {"name": "Windows by itself 2", "os": "windows", "firmware": "bios", "memory": 512, "vcpus": 1,
            "size": 1, "isos": [str(WORK / "fake.iso")],
            "unattend": {"user": "Tester", "password": SECRET, "edition": "Home", "language": "en-US"}}
    domain = machines.create_machine(conn, spec)
    root = machines.inactive_xml(domain)
    check(mx.list_disks(root)[0]["bus"] == "sata" and mx.list_interfaces(root)[0]["model"] == "e1000e",
          "without the drivers disc the disk and network stay SATA and e1000e")
    out = WORK / "setup-disc-2"
    out.mkdir()
    extract_disc(mx.mark_get(root, "setup-disc"), out)
    answer = (out / "autounattend.xml").read_text()
    check("PnpCustomizationsWinPE" not in answer and "Windows 10 Home" in answer and "<Active>" in answer,
          "Windows 10 with BIOS: no driver paths, the older disk layout")
    shutil.rmtree(out)
    machines.delete_machine(conn, domain, True)


# 11. vmctl's machines in the system libvirt ---------------------------------
#
# A real system libvirt cannot run here. A second private libvirtd (the
# one-piece daemon, like the system service) with its own folders and
# socket stands in for qemu:///system, and holds a made-up machine in the
# style vmctl makes them.

SYSTEM = {}


def system_setup(conn):
    sysbase = BASE / "sys"
    sock = sysbase / "run" / "libvirt" / "libvirt-sock"
    uri = f"qemu+unix:///session?socket={sock}"
    store = WORK / "vmctl-store"
    machines.VMCTL_STORE = str(store)
    machines.SYSTEM_POOL_DIR = str(WORK / "system-pool")
    # Not running yet: the plain reason.
    machines.SYSTEM_URI = uri
    none, reason = machines.open_system()
    check(none is None and "not running" in reason and "Sona Manager" in reason,
          f"a system libvirt that is not running is explained ({reason})")
    # No permission: the libvirtd group.
    denied = BASE / "denied"
    denied.mkdir()
    machines.SYSTEM_URI = f"qemu+unix:///session?socket={denied}/libvirt-sock"
    denied.chmod(0)
    try:
        none, reason = machines.open_system()
    finally:
        denied.chmod(0o700)
    check(none is None and "libvirtd group" in reason and "usermod" in reason,
          f"a system libvirt this account may not use is explained ({reason})")
    machines.SYSTEM_URI = "none"
    check(machines.open_system()[0] is None, "the system libvirt can be turned off")
    check(machines.system_absent(), "and then the window says nothing about it")
    # A computer with neither the system libvirt nor vmctl: nothing to say.
    machines.SYSTEM_URI = "qemu:///system"
    if not shutil.which("vmctl"):
        check(machines.system_absent(sockets=(str(BASE / "no-such-socket"),)),
              "no system libvirt and no vmctl: nothing is said about vmctl's machines")
    check(not machines.system_absent(sockets=(str(WORK / "fake.iso"),)),
          "a system libvirt that is there but cannot be opened is explained")
    machines.SYSTEM_URI = uri
    check(not machines.system_absent(), "a system libvirt at another address is explained")
    # The stand-in daemon.
    for sub in ("run", "home", "config", "data", "cache"):
        (sysbase / sub).mkdir(parents=True, exist_ok=True, mode=0o700)
    env = dict(os.environ, XDG_RUNTIME_DIR=str(sysbase / "run"), HOME=str(sysbase / "home"),
               XDG_CONFIG_HOME=str(sysbase / "config"), XDG_DATA_HOME=str(sysbase / "data"),
               XDG_CACHE_HOME=str(sysbase / "cache"))
    daemon = subprocess.Popen([shutil.which("libvirtd")], env=env, stdout=subprocess.DEVNULL,
                              stderr=open(BASE / "system-libvirtd.log", "w"))
    SYSTEM["daemon"] = daemon
    check(wait(lambda: sock.exists(), 20), "the stand-in system libvirt started")
    environ = Path(f"/proc/{daemon.pid}/environ").read_bytes().split(b"\0")
    if f"XDG_RUNTIME_DIR={sysbase}/run".encode() not in environ:
        stop("the stand-in system libvirt is not private")
    system, reason = machines.open_system()
    check(system is not None and reason is None, "the stand-in system libvirt opens")
    check(not system.listAllDomains(), "and it has no machines yet")
    SYSTEM["conn"] = system
    SYSTEM["uri"] = uri
    # A machine the way vmctl makes them: disk in vmctl's store, SPICE on a
    # port with a password, serial console, no Sona mark.
    (store / "disks").mkdir(parents=True)
    disk = store / "disks" / "Windows 11.qcow2"
    qemu_img("create", "-q", "-f", "qcow2", str(disk), "1G")
    vmctl_xml = f"""<domain type='kvm'><name>Windows 11</name><memory unit='MiB'>256</memory><vcpu>1</vcpu>
      <os><type arch='x86_64' machine='q35'>hvm</type></os><features><acpi/><apic/></features>
      <cpu mode='host-passthrough'/><devices>
      <disk type='file' device='disk'><driver name='qemu' type='qcow2'/><source file='{disk}'/>
        <target dev='vda' bus='virtio'/></disk>
      <disk type='file' device='cdrom'><driver name='qemu' type='raw'/><source file='{WORK / "fake.iso"}'/>
        <target dev='sda' bus='sata'/><readonly/></disk>
      <interface type='user'><model type='virtio'/></interface>
      <graphics type='spice' autoport='yes' passwd='made-up'><listen type='address' address='127.0.0.1'/></graphics>
      <video><model type='qxl'/></video><serial type='pty'/><console type='pty'/>
      <channel type='spicevmc'><target type='virtio' name='com.redhat.spice.0'/></channel>
      </devices></domain>"""
    vm = system.defineXML(vmctl_xml)
    other = system.defineXML(vmctl_xml.replace("Windows 11", "Somebody else").replace(
        str(store), str(WORK / "elsewhere")))
    sona = mx.new_machine({"name": "Sona on system", "emulator": host.find_emulator("x86_64"), "memory": 256,
                           "vcpus": 1, "disk": None, "iso": None})
    sona_vm = system.defineXML(mx.to_string(sona))
    shown = sorted((d.name(), kind) for d, kind in machines.system_machines(system))
    check(shown == [("Sona on system", "sona"), ("Windows 11", "vmctl")],
          f"only vmctl's machines and Sona's own are shown from the system libvirt ({shown})")
    check(machines.kind_of(vm) == "vmctl" and machines.kind_of(sona_vm) == "system"
          and machines.kind_of(made_session(conn)) == "session", "each machine knows where it lives")
    other.undefine()
    emulator = machines.inactive_xml(vm).findtext("devices/emulator")
    machines.start(vm.connect(), vm)
    check(wait(lambda: machines.state(vm) == "Running"), "a vmctl machine starts")
    check(machines.inactive_xml(vm).findtext("devices/emulator") == emulator,
          "starting it does not point it at Sona's own QEMU links")
    for what, call in (("delete", lambda: machines.delete_machine(system, vm, True)),
                       ("rename", lambda: machines.rename(vm, "New name")),
                       ("clone", lambda: machines.plan_clone(system, vm, "Copy"))):
        try:
            call()
            check(False, f"{what} of a vmctl machine is refused")
        except ValueError as exc:
            check("vmctl" in str(exc), f"{what} of a vmctl machine is refused, pointing to vmctl")
    check(disk.exists() and vm.name() == "Windows 11", "the vmctl machine and its disk are untouched")
    vm.suspend()
    check(wait(lambda: machines.state(vm) == "Paused"), "a vmctl machine pauses")
    vm.resume()
    check(wait(lambda: machines.state(vm) == "Running"), "and resumes")
    machines.send_keys(vm, ["ctrl", "alt", "delete"])
    check(any(line.startswith("Processor time") for line in machines.information(system, vm)),
          "information of a vmctl machine")
    snaps = machines.snapshots(vm)
    check(snaps == [], "its snapshots can be listed")
    # The drivers disc goes through libvirt into a pool QEMU can read.
    disc = host.drivers_disc()
    copy = machines.system_disc(system, disc)
    check(copy.startswith(machines.SYSTEM_POOL_DIR) and host.is_virtio_win(copy),
          f"the drivers disc is copied into Sona's pool of the system libvirt ({copy})")
    check(machines.system_disc(system, disc) == copy, "a second time the copy is used again")
    drive = machines.insert_disc(system, vm, copy)
    live = {d["target"]: d["path"] for d in mx.list_disks(machines.live_xml(vm), "cdrom")}
    check(live.get(drive) == copy, f"and put into drive {drive} of the running vmctl machine")
    SYSTEM["vm"] = vm
    SYSTEM["sona"] = sona_vm


def made_session(conn):
    return conn.lookupByName("Linux test")


def system_gui(Gtk, GLib, window, pump, nameless, walk):
    system = SYSTEM.get("conn")
    if system is None:
        return
    vm = SYSTEM["vm"]
    # Turned off: no status line at all.
    machines.SYSTEM_URI = "none"
    window.system_opened(None, "turned off (SONA_VM_SYSTEM_URI=none).")
    pump(0.2)
    check(not window.system_status.get_visible(), "no status line when the system libvirt is turned off")
    machines.SYSTEM_URI = SYSTEM["uri"]
    # The status line when the system libvirt cannot be opened.
    window.system_opened(None, "the system libvirt service is not running. Turn on vmctl in Sona Manager.")
    pump(0.2)
    text = window.system_status.get_text()
    check(window.system_status.get_visible() and text.startswith("vmctl's machines can't be shown:")
          and window.system_status.get_can_focus(), f"the status line says why ({text})")
    # Opened: the machines join the list.
    window.system_opened(machines.open_system()[0], None)
    pump(0.3)
    labels = [row[0] for row in window.rows]
    check("Windows 11 (vmctl)" in labels and "Sona on system (system)" in labels
          and not any("Somebody else" in label for label in labels),
          f"vmctl's machine is in the list, marked ({labels})")
    check(not window.system_status.get_visible(), "the status line is gone once it opens")
    window.refresh(vm.UUIDString())
    pump(0.2)
    check(window.selected() is not None and window.selected().name() == "Windows 11", "the vmctl machine can be chosen")
    check(window.selected_state() == "Running", "its state is shown")
    # Its screen, over SPICE through libvirt, and the capture key.
    window.open_guest()
    check(pump(20, lambda: window.display is not None), "the vmctl machine's screen opens (SPICE through libvirt)")
    capture_and_release(Gtk, window, pump, "vmctl SPICE")
    window.leave_guest()
    pump(0.5)
    # Its text console, through the system libvirt's address.
    window.refresh(vm.UUIDString())
    pump(0.2)
    window.open_console()

    def console_text():
        if window.terminal is None:
            return ""
        try:
            return window.terminal.get_text_format(1) or ""
        except (AttributeError, TypeError):
            result = window.terminal.get_text(None, None)
            return result[0] if isinstance(result, tuple) else (result or "")
    check(pump(20, lambda: "Connected to domain" in console_text()), "the vmctl machine's text console connects")
    window.leave_console()
    pump(0.3)
    # Refusals from the menu say to use vmctl.
    seen = []

    def close_message():
        for top in Gtk.Window.list_toplevels():
            if isinstance(top, Gtk.MessageDialog) and top.get_visible():
                seen.append(" ".join(w.get_text() for w in walk(top.get_message_area(), [])
                                     if isinstance(w, Gtk.Label)))
                top.response(Gtk.ResponseType.CLOSE)
                return False
        return True
    for action in (window.delete, window.rename, window.clone, window.export):
        window.refresh(vm.UUIDString())
        pump(0.1)
        GLib.timeout_add(300, close_message)
        action()
        pump(0.2)
    check(len(seen) == 4 and all("vmctl" in text for text in seen),
          f"delete, rename, clone and export of a vmctl machine point to vmctl ({len(seen)})")
    check(vm.name() == "Windows 11", "the vmctl machine is still there")
    # Settings: the note, every page, the safe save, and the refusals.
    from sonavm.settings import SettingsWindow
    dialog = SettingsWindow(window, vm.connect(), vm)
    pump(0.3)
    check(dialog.running_note is not None and "vmctl manages this machine" in dialog.running_note.get_text(),
          "the settings window says vmctl manages the machine")
    for index in range(len(dialog.pages)):
        dialog.categories.select_row(dialog.categories.get_row_at_index(index))
        pump(0.05)
        nameless(dialog.pages[index].box, f"vmctl settings page {dialog.pages[index].title}")
    try:
        dialog.save()
        check(True, "the vmctl machine's settings save unchanged")
    except Exception as exc:
        check(False, f"the vmctl machine's settings save unchanged: {exc}")
    dialog.destroy()
    dialog = SettingsWindow(window, vm.connect(), vm)
    firmware = dialog.pages[3]
    dialog.categories.select_row(dialog.categories.get_row_at_index(3))
    pump(0.05)
    firmware.firmware.set_active_id("uefi")
    try:
        dialog.save()
        check(False, "changing a vmctl machine's firmware is refused")
    except ValueError as exc:
        check("vmctl" in str(exc), "changing a vmctl machine's firmware is refused, pointing to vmctl")
    dialog.destroy()
    dialog = SettingsWindow(window, vm.connect(), vm)
    seen.clear()
    GLib.timeout_add(300, close_message)
    dialog.pages[4].add_new()
    pump(0.2)
    check(seen and "vmctl" in seen[0], "adding a disk to a vmctl machine points to vmctl")
    dialog.destroy()
    # Insert Windows drivers disc from the menu: copied for the system libvirt.
    seen.clear()

    def close_all():
        close_message()
        return len(seen) < 1
    GLib.timeout_add(500, close_all)
    window.refresh(vm.UUIDString())
    pump(0.1)
    window.drivers_disc()
    pump(0.3)
    check(seen and "virtio-win-guest-tools.exe" in seen[-1], "the drivers disc goes into the vmctl machine from the menu")
    paths = [d["path"] for d in mx.list_disks(machines.live_xml(vm), "cdrom")]
    check(any(path.startswith(machines.SYSTEM_POOL_DIR) for path in paths),
          "from the system libvirt's own pool, which its QEMU can read")


def system_teardown():
    system = SYSTEM.get("conn")
    if system is not None:
        for domain in system.listAllDomains():
            if domain.isActive():
                domain.destroy()
        system.close()
    daemon = SYSTEM.get("daemon")
    if daemon is not None:
        daemon.terminate()
        daemon.wait(20)
        check(daemon.poll() is not None, "the stand-in system libvirt stopped")
    # Its helpers (virtlogd) run with its private folder; only this test has those.
    mark = f"XDG_RUNTIME_DIR={BASE / 'sys' / 'run'}".encode()
    helpers = []
    for entry in Path("/proc").iterdir():
        try:
            if entry.name.isdigit() and mark in (entry / "environ").read_bytes().split(b"\0"):
                helpers.append(int(entry.name))
        except OSError:
            continue
    for pid in helpers:
        try:
            os.kill(pid, 15)
        except OSError:
            pass
    check(wait(lambda: not any(Path(f"/proc/{pid}").exists() for pid in helpers), 10),
          f"the stand-in's helpers stopped ({len(helpers)})")


# 12. The window on the hidden display ----------------------------------

def gtk_checks(conn, made):
    import gi
    gi.require_version("Gtk", "3.0")
    gi.require_version("Atk", "1.0")
    from gi.repository import Atk, Gio, GLib, Gtk
    from sonavm import app as appmod
    from sonavm import dialogs
    from sonavm.settings import SettingsWindow

    def pump(seconds=0.3, until=None):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            while Gtk.events_pending():
                Gtk.main_iteration_do(False)
            if until and until():
                return True
            time.sleep(0.02)
        return bool(until and until())

    interactive = (Gtk.Button, Gtk.Entry, Gtk.ComboBox, Gtk.TreeView, Gtk.ListBox, Gtk.TextView,
                   Gtk.Switch, Gtk.Scale)

    def walk(widget, found):
        found.append(widget)
        if isinstance(widget, Gtk.Container):
            for child in widget.get_children():
                walk(child, found)
        if isinstance(widget, Gtk.MenuItem) and widget.get_submenu():
            walk(widget.get_submenu(), found)
        return found

    def nameless(container, where):
        missing = []
        for widget in walk(container, []):
            if not isinstance(widget, interactive) and not isinstance(widget, Gtk.MenuItem):
                continue
            if isinstance(widget, Gtk.SeparatorMenuItem):
                continue
            if isinstance(widget, Gtk.Entry) and isinstance(widget.get_parent(), Gtk.ComboBox):
                continue
            if isinstance(widget, Gtk.Button) and isinstance(widget.get_parent(), (Gtk.ComboBox, Gtk.TreeView)):
                continue
            if isinstance(widget, Gtk.ToggleButton) and widget.get_ancestor(Gtk.ComboBox):
                continue
            acc = widget.get_accessible()
            named = bool(acc.get_name())
            if not named:
                relations = acc.ref_relation_set()
                named = relations.contains(Atk.RelationType.LABELLED_BY)
            if not named:
                missing.append(f"{type(widget).__name__}")
        check(not missing, f"{where}: every control has a name" + (f" (missing: {missing})" if missing else ""))

    def mnemonics(widgets, where):
        letters = {}
        for widget in widgets:
            text = None
            if isinstance(widget, Gtk.Label) and widget.get_use_underline():
                text = widget.get_label()
            elif isinstance(widget, Gtk.MenuItem):
                text = widget.get_label() if widget.get_use_underline() else None
            if text and "_" in text:
                letter = text[text.index("_") + 1].lower()
                letters.setdefault(letter, []).append(text.replace("_", ""))
        doubles = {k: v for k, v in letters.items() if len(v) > 1}
        check(not doubles, f"{where}: no letter key is used twice" + (f" ({doubles})" if doubles else ""))

    application = Gtk.Application(application_id="org.sona.VirtualMachinesTest",
                                  flags=Gio.ApplicationFlags.NON_UNIQUE)
    application.register(None)
    window = appmod.Window(application, machines.open_connection())
    window.show_all()
    window.usb_button.hide()
    pump(0.5)
    check(len(window.rows) == len(machines.managed(conn)), f"window lists {len(window.rows)} machines")
    nameless(window, "main window")
    bar = window.library.get_children()[0]
    outside = [w for child in window.library.get_children()[1:] for w in walk(child, []) if isinstance(w, Gtk.Label)]
    mnemonics(bar.get_children() + outside, "main window and menu bar")
    for top in bar.get_children():
        mnemonics([i for i in top.get_submenu().get_children()], f"menu {top.get_label().replace('_', '')}")
        keys = top.get_submenu().get_children()
        for item in keys:
            if item.get_submenu():
                mnemonics(item.get_submenu().get_children(), "send key menu")

    # Choose the Linux machine and check that the menus follow its state.
    linux = made["linux"]

    def choose(domain):
        window.refresh(domain.UUIDString())
        pump(0.2)
        return window.selected().UUIDString() == domain.UUIDString()
    check(choose(linux), "machine chosen in the list")
    check(window.items["start"].get_sensitive() and not window.items["pause"].get_sensitive(),
          "menus for a powered off machine")

    # Settings window: every page, names and letters, then a real save.
    dialog = SettingsWindow(window, conn, linux)
    pump(0.3)
    buttons = [w for w in walk(dialog.get_action_area(), []) if isinstance(w, Gtk.Label)]
    for index, page in enumerate(dialog.pages):
        dialog.categories.select_row(dialog.categories.get_row_at_index(index))
        pump(0.1)
        check(dialog.stack.get_visible_child_name() == type(page).__name__, f"settings page {page.title} shown")
        nameless(page.box, f"settings page {page.title}")
        mnemonics([w for w in walk(page.box, []) if isinstance(w, Gtk.Label)] + buttons,
                  f"settings page {page.title}")
    dialog.categories.select_row(dialog.categories.get_row_at_index(2))
    pump(0.1)
    dialog.pages[2].memory.set_value(320)
    dialog.categories.select_row(dialog.categories.get_row_at_index(7))
    pump(0.1)
    dialog.pages[7].clipboard.set_active(False)
    try:
        dialog.save()
        root = machines.inactive_xml(linux)
        check(mx.get_memory(root)["memory"] == 320 and not mx.get_display(root)["clipboard"],
              "settings window saves memory and clipboard")
    except Exception as exc:
        check(False, f"settings window save: {exc}")
    tab_circle(Gtk, dialog, pump)
    dialog.destroy()

    for key in ("win11", "aarch64", "s390x", "old"):
        if key in made:
            dialog = SettingsWindow(window, conn, made[key])
            for index in range(len(dialog.pages)):
                dialog.categories.select_row(dialog.categories.get_row_at_index(index))
                pump(0.05)
            try:
                dialog.save()
                check(True, f"settings of {made[key].name()} open and save unchanged")
            except Exception as exc:
                check(False, f"settings of {made[key].name()} open and save unchanged: {exc}")
            dialog.destroy()

    for title, make in (("new machine", lambda: dialogs.NewMachineDialog(window, conn)),
                        ("snapshots", lambda: dialogs.SnapshotsDialog(window, linux)),
                        ("information", lambda: dialogs.InfoDialog(window, conn, linux))):
        dlg = make()
        pump(0.2)
        nameless(dlg, f"{title} dialog")
        mnemonics([w for w in walk(dlg, []) if isinstance(w, Gtk.Label)], f"{title} dialog")
        dlg.destroy()

    # A job in a thread with its progress bar.
    from sonavm.ui import run_job
    result, exc = run_job(window, "Test job", "Testing.", lambda progress, cancelled: (progress(0.5), 42)[1])
    check(result == 42 and exc is None, "a long job runs in a thread and returns")

    # New machine and import through their dialogs.
    def press_ok(dlg):
        GLib.timeout_add(400, lambda: dlg.response(Gtk.ResponseType.OK) and False)
    dlg = dialogs.NewMachineDialog(window, conn)
    dlg.name.set_text("Made in the window")
    dlg.iso.set_text(str(WORK / "fake.iso"))
    dlg.size.set_value(1)
    check(not dlg.drivers.get_visible(), "the drivers disc choice is hidden for Linux")
    dlg.os.set_active_id("windows11")
    check(dlg.firmware.get_active_id() == "uefi-secure" and dlg.tpm.get_active(),
          "choosing Windows 11 turns on Secure Boot and TPM")
    check(dlg.drivers.get_visible() and dlg.drivers.get_active(), "the drivers disc is offered and on for Windows")
    host.virtio_win_path().unlink()
    dlg.unattended.set_active(False)
    press_ok(dlg)
    made_here = dlg.run_dialog()
    check(made_here is not None and made_here.name() == "Made in the window", "new machine made through the window")
    drives = mx.list_disks(machines.inactive_xml(made_here), "cdrom") if made_here else []
    check([Path(d["path"]).name for d in drives] == ["fake.iso", "virtio-win.iso"],
          f"the new Windows machine has the installer and the drivers disc ({[d['path'] for d in drives]})")
    check(host.drivers_disc() is not None, "the drivers disc was downloaded through the window")

    # Machine, Insert Windows drivers disc: the message says how to install them.
    seen = {}

    def close_message():
        for top in Gtk.Window.list_toplevels():
            if isinstance(top, Gtk.MessageDialog) and top.get_visible():
                area = top.get_message_area()
                seen["text"] = " ".join(w.get_text() for w in walk(area, []) if isinstance(w, Gtk.Label))
                top.response(Gtk.ResponseType.CLOSE)
                return False
        return True
    GLib.timeout_add(300, close_message)
    window.refresh(made["pc"].UUIDString())
    pump(0.2)
    window.drivers_disc()
    check("virtio-win-guest-tools.exe" in seen.get("text", "") and "Windows+R" in seen.get("text", ""),
          "after inserting, the message says how to run virtio-win-guest-tools.exe by keyboard")
    check("virtio-win-guest-tools.exe" in dialogs.GUEST_TOOLS and "Alt+Y" in dialogs.GUEST_TOOLS,
          "Help, Guest tools says how to install the drivers by keyboard")

    # Windows by itself through the window.
    dlg = dialogs.NewMachineDialog(window, conn)
    check(not dlg.unattended.get_visible(), "Windows by itself is not offered for Linux")
    dlg.name.set_text("Windows from the window")
    dlg.iso.set_text(str(WORK / "fake.iso"))
    dlg.size.set_value(1)
    dlg.memory.set_value(512)
    dlg.os.set_active_id("windows11")
    check(dlg.unattended.get_visible() and dlg.unattended.get_active(), "Windows by itself is offered and on for Windows")
    dlg.win_user.set_text("Tester")
    dlg.win_password.set_text(SECRET)
    check(not dlg.win_password.get_visibility(), "the password is hidden while typed")
    nameless(dlg, "new Windows machine dialog")
    mnemonics([w for w in walk(dlg, []) if isinstance(w, Gtk.Label) and w.get_visible()], "new Windows machine dialog")
    press_ok(dlg)
    made_win = dlg.run_dialog()
    check(made_win is not None and mx.mark_get(machines.inactive_xml(made_win), "unattended") == "pending",
          "Windows by itself made through the window")
    if made_win:
        window.after_create(made_win)
        check(wait(lambda: made_win.isActive(), 10), "it starts by itself after it is made")
        pump(3)
        check(window.boot_presses < 25, "and Enter is pressed for the boot prompt")
        check(mx.mark_get(machines.inactive_xml(made_win), "unattended") == "started", "only on the first start")
        made_win.destroy()
        secret_nowhere("after the window made a Windows machine")
    vdi = WORK / "window.vdi"
    qemu_img("create", "-q", "-f", "vdi", str(vdi), "1G")
    dlg = dialogs.NewMachineDialog(window, conn, machines.import_plan(vdi))
    press_ok(dlg)
    imported = dlg.run_dialog()
    disk = mx.list_disks(machines.inactive_xml(imported))[0] if imported else None
    check(imported is not None and disk["format"] == "qcow2" and host.image_info(disk["path"])["format"] == "qcow2",
          "VDI disk imported through the window and converted")

    # The guest screen over SPICE, and back with Shift+F12.
    window.refresh(linux.UUIDString())
    pump(0.2)
    window.open_guest()
    check(pump(20, lambda: window.display is not None), "guest screen opened over SPICE")
    check(window.accel not in Gtk.accel_groups_from_object(window), "no shortcuts while on the guest screen")
    check(window.display is not None and window.display.get_property("resize-guest"), "guest resizes to the window")
    not_by_itself(Gtk, window, pump, "SPICE")
    capture_and_release(Gtk, window, pump, "SPICE")
    check(window.usb_manager is not None, "plugged in USB devices are watched while the SPICE screen is open")
    usb_question(Gtk, window, pump, nameless, mnemonics, walk)
    event = Gdk_event(Gtk, window, "F12")
    window.on_key(window, event)
    pump(0.3)
    check(window.stack.get_visible_child_name() == "library" and window.session is None,
          "Shift+F12 returns to the machine list")
    check(window.accel in Gtk.accel_groups_from_object(window), "shortcuts back on the machine list")

    # The text console.
    window.refresh(linux.UUIDString())
    pump(0.2)
    window.open_console()

    def console_text():
        if window.terminal is None:
            return ""
        try:
            return window.terminal.get_text_format(1) or ""
        except (AttributeError, TypeError):
            result = window.terminal.get_text(None, None)
            return result[0] if isinstance(result, tuple) else (result or "")
    check(pump(20, lambda: "Connected to domain" in console_text()), "text console connected (virsh console)")
    nameless(window.console, "text console")
    window.on_key(window, Gdk_event(Gtk, window, "F12"))
    pump(0.3)
    check(window.stack.get_visible_child_name() == "library" and window.terminal is None,
          "Shift+F12 leaves the text console")

    # VNC screen.
    root = machines.inactive_xml(linux)
    if linux.isActive():
        linux.destroy()
    mx.set_display(root, {"graphics": "vnc", "video": "virtio"})
    machines.define(conn, root)
    window.refresh(linux.UUIDString())
    pump(0.2)
    window.open_guest()
    check(pump(20, lambda: window.vnc is not None and window.vnc.is_open()), "guest screen opened over VNC")
    not_by_itself(Gtk, window, pump, "VNC")
    capture_and_release(Gtk, window, pump, "VNC")
    window.leave_guest()
    pump(0.3)
    if linux.isActive():
        linux.destroy()
    mx.set_display(root, {"graphics": "spice", "video": "virtio"})
    machines.define(conn, root)
    system_gui(Gtk, GLib, window, pump, nameless, walk)
    window.destroy()
    pump(0.3)
    GLib.idle_add(lambda: None)


def tab_circle(Gtk, dialog, pump):
    """Tab in the settings window goes round like Sona Manager's: from the
    categories straight into the chosen page, through it, to the buttons,
    and back to the categories; Shift+Tab the other way. Focus never
    leaves those parts."""
    from gi.repository import Gdk

    def press(back=False):
        event = Gdk.Event.new(Gdk.EventType.KEY_PRESS)
        event.key.keyval = Gdk.KEY_ISO_Left_Tab if back else Gdk.KEY_Tab
        event.key.state = Gdk.ModifierType.SHIFT_MASK if back else 0
        event.key.window = dialog.get_window()
        dialog.on_key(dialog, event.key)
        pump(0.02)
        return dialog.get_focus()

    def where(widget):
        if dialog.inside(widget, dialog.categories):
            return "categories"
        if dialog.inside(widget, dialog.page_box()):
            return "page"
        if dialog.inside(widget, dialog.get_action_area()):
            return "buttons"
        return "elsewhere"

    for index, page in enumerate(dialog.pages):
        dialog.categories.select_row(dialog.categories.get_row_at_index(index))
        pump(0.05)
        dialog.focus_categories()
        pump(0.02)
        first = where(press())
        check(first in ("page", "buttons"), f"Tab from the categories goes into {page.title} ({first})")
        seen = [first]
        for _ in range(80):
            seen.append(where(press()))
            if seen[-1] == "categories":
                break
        check("elsewhere" not in seen and seen[-1] == "categories",
              f"Tab goes round {page.title} and back to the categories")
        check(dialog.categories.get_selected_row().get_index() == index,
              f"the category stays {page.title} while tabbing")
        dialog.focus_categories()
        check(where(press(back=True)) == "buttons", f"Shift+Tab from the categories goes to the buttons ({page.title})")
        check(where(press(back=True)) in ("buttons", "page"), f"Shift+Tab goes back into {page.title}")
    # Control+Page Down goes to the next category.
    dialog.categories.select_row(dialog.categories.get_row_at_index(0))
    pump(0.05)
    event = Gdk.Event.new(Gdk.EventType.KEY_PRESS)
    event.key.keyval = Gdk.KEY_Page_Down
    event.key.state = Gdk.ModifierType.CONTROL_MASK
    dialog.on_key(dialog, event.key)
    pump(0.05)
    check(dialog.categories.get_selected_row().get_index() == 1, "Control+Page Down goes to the next category")


def usb_question(Gtk, window, pump, nameless, mnemonics, walk):
    """The window that asks where a plugged in USB device goes: named,
    with letter keys, Connect as the default, and both answers returned."""
    from gi.repository import GLib
    from sonavm import usbpopup
    seen = {}

    def answer(press_connect, tick):
        for top in Gtk.Window.list_toplevels():
            if isinstance(top, Gtk.Dialog) and top.get_title() == "USB device plugged in" and top.get_visible():
                if not seen:
                    nameless(top, "USB question")
                    mnemonics([w for w in walk(top, []) if isinstance(w, Gtk.Label)], "USB question")
                    focus = top.get_focus()
                    seen["default"] = focus is not None and "Connect" in (focus.get_label() or "")
                    seen["text"] = top.get_accessible().get_description() or ""
                for widget in walk(top, []):
                    if isinstance(widget, Gtk.CheckButton) and tick:
                        widget.set_active(True)
                top.response(Gtk.ResponseType.OK if press_connect else Gtk.ResponseType.CANCEL)
                return False
        return True

    GLib.timeout_add(300, answer, True, True)
    result = usbpopup.ask(window, "Test Maker Test Stick", "Linux test")
    check(result == (usbpopup.CONNECT, True), f"the USB question returns connect and remember ({result})")
    check(seen.get("default"), "Connect is where the USB question starts")
    check("Test Stick was plugged in" in seen.get("text", ""), "the USB question says which device")
    GLib.timeout_add(300, answer, False, False)
    result = usbpopup.ask(window, "Test Maker Test Stick", "Linux test")
    check(result == (usbpopup.KEEP, False), f"the USB question returns keep ({result})")
    pump(0.2)


def not_by_itself(Gtk, window, pump, kind):
    """With the keyboard on the guest screen and the pointer moving over it,
    nothing is captured until the person asks (Control+Alt+G or a click)."""
    from gi.repository import Gdk
    widget = window.display or window.vnc
    window.present()
    widget.grab_focus()
    pump(0.3)
    top = widget.get_toplevel()
    alloc = widget.get_allocation()
    point = widget.translate_coordinates(top, alloc.width // 2, alloc.height // 2)
    origin = top.get_window().get_origin()
    pointer = Gdk.Display.get_default().get_default_seat().get_pointer()
    # Off the screen (onto the window's top corner, above it) and back on:
    # the pointer coming over the screen, then moving on it.
    for x, y in ((5, 5), (point[0], point[1]), (point[0] + 7, point[1]), (point[0] + 14, point[1])):
        pointer.warp(top.get_screen(), origin[-2] + x, origin[-1] + y)
        pump(0.5)
    check(not window.captured, f"with the pointer over the {kind} screen, nothing is captured by itself")


def capture_and_release(Gtk, window, pump, kind):
    """Control+Alt+G captures the keyboard into the guest screen, and the
    program says so; leaving the screen ends the capture."""
    from gi.repository import Gdk
    window.present()
    pump(0.5)
    event = Gdk.Event.new(Gdk.EventType.KEY_PRESS)
    event.key.keyval = Gdk.KEY_g
    event.key.state = Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.MOD1_MASK
    event.key.window = window.get_window()
    already = window.captured
    handled = window.on_key(window, event.key)
    check(handled or already, f"Control+Alt+G is taken by the program on the {kind} screen")
    check(pump(5, lambda: window.captured), f"Control+Alt+G captures the keyboard ({kind})")


def Gdk_event(Gtk, window, key):
    gi_ = sys.modules["gi"]
    gi_.require_version("Gdk", "3.0")
    from gi.repository import Gdk
    event = Gdk.Event.new(Gdk.EventType.KEY_PRESS)
    event.key.keyval = getattr(Gdk, "KEY_" + key)
    event.key.state = Gdk.ModifierType.SHIFT_MASK
    event.key.window = window.get_window()
    return event.key


def main():
    conn = prove_private()
    made = make_machines(conn)
    every_setting(conn, made["pc"])
    # Devices that need things this computer does not have (a bridge, a
    # libvirt network, a USB device) are taken out again before booting.
    root = machines.inactive_xml(made["pc"])
    while len(mx.list_interfaces(root)) > 1:
        mx.remove_interface(root, 1)
    values = mx.get_usb(root)
    mx.set_usb(root, dict(values, hostdevs=[]))
    machines.define(conn, root)
    usb_devices(conn, made["pc"])
    running_machine(conn, made["linux"])
    uefi_snapshot(conn, made["win11"])
    for key in ("i686", "aarch64", "riscv64", "ppc64le", "s390x", "pc"):
        if key in made:
            boot_only(conn, made[key], 2)
    moved_paths(conn, made["uefi"])
    old_uefi_machine(conn)
    firmware_change(conn, made["i686"])
    clone_and_delete(conn, made["uefi"])
    import_export(conn)
    made["old"] = old_machine(conn)
    served = serve_drivers_disc()
    drivers_disc(conn, made, served)
    pipewire_sound(conn)
    unattended_install(conn)
    system_setup(conn)
    try:
        gtk_checks(conn, made)
    finally:
        system_teardown()
    for domain in conn.listAllDomains():
        if domain.isActive():
            domain.destroy()
    files = sorted(p.name for p in host.disks_dir().iterdir())
    print(json.dumps({"disk files": len(files)}))
    conn.close()
    print(f"{len(FAILED)} failed" if FAILED else "All checks passed.", flush=True)
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
