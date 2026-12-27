"""Read and change libvirt domain XML.

Pure functions only: no libvirt, no GTK, no files. Every setting of the
settings window has a get_ function that returns plain values and a set_
function that writes them back, so each one can be tested on its own
(tests/test_machinexml.py).
"""
import re
import uuid as uuidlib
from xml.etree import ElementTree as ET

NS = "urn:sona:virtual-machines"
MARKER = "{%s}machine" % NS
ET.register_namespace("sona", NS)

OS_TYPES = [("linux", "Linux"), ("windows11", "Windows 11"),
            ("windows", "Windows 10 or older"), ("other", "Other or unknown")]
CPU_MODES = [("host-passthrough", "Same as this computer (host passthrough)"),
             ("host-model", "Close to this computer (host model)"),
             ("maximum", "Every feature the emulator has (maximum)"),
             ("default", "Hypervisor default")]
FIRMWARES = [("bios", "BIOS"), ("uefi", "UEFI"), ("uefi-secure", "UEFI with Secure Boot")]
DISK_BUSES = [("virtio", "VirtIO (fastest, Linux has drivers)"), ("sata", "SATA"),
              ("scsi", "SCSI (VirtIO SCSI)"), ("nvme", "NVMe"), ("usb", "USB"), ("ide", "IDE (old)")]
CDROM_BUSES = [("sata", "SATA"), ("scsi", "SCSI (VirtIO SCSI)"), ("usb", "USB"), ("ide", "IDE (old)")]
DISK_FORMATS = [("qcow2", "QCOW2 (grows as needed, snapshots)"), ("raw", "Raw")]
CACHE_MODES = [("default", "Default"), ("none", "None"), ("writeback", "Write back"),
               ("writethrough", "Write through"), ("directsync", "Direct sync"),
               ("unsafe", "Unsafe (fast, may lose data)")]
DISCARD_MODES = [("default", "Default"), ("unmap", "Give freed space back (unmap)"), ("ignore", "Ignore")]
NET_TYPES = [("user", "User networking (NAT, works everywhere)"),
             ("passt", "User networking with passt (port forwarding)"),
             ("network", "Libvirt virtual network"),
             ("bridge", "Bridge to a host network")]
NET_MODELS = [("virtio", "VirtIO (fastest)"), ("e1000e", "Intel e1000e"),
              ("e1000", "Intel e1000"), ("rtl8139", "Realtek RTL8139")]
GRAPHICS = [("spice", "SPICE (screen, sound, clipboard)"), ("vnc", "VNC (screen only)"),
            ("none", "None, headless (use the text console)")]
VIDEO_MODELS = [("virtio", "VirtIO"), ("qxl", "QXL"), ("vga", "Standard VGA"), ("bochs", "Bochs"),
                ("ramfb", "RAM framebuffer"), ("cirrus", "Cirrus (old)"), ("none", "None")]
SOUND_MODELS = [("ich9", "Intel HD Audio, ICH9"), ("ich6", "Intel HD Audio, ICH6"),
                ("ac97", "AC97"), ("sb16", "Sound Blaster 16"), ("usb", "USB audio"),
                ("none", "None")]
HDA_MODELS = ("ich9", "ich6", "ich7")
LOCAL_AUDIO = ("pipewire", "pulseaudio")
SOUND_OUTPUTS = [("local", "Straight to this computer's sound (PipeWire), lowest delay"),
                 ("spice", "Through the screen window (SPICE)")]
AUDIO_LATENCY_US = 20000
AUDIO_TIMER_US = 5000
MAX_CPU_ARCHES = ("aarch64", "armv7l", "riscv64")
USB_CONTROLLERS = [("usb3", "USB 3"), ("usb2", "USB 2"), ("none", "None")]
# SPICE USB channels: each carries one device sent from the screen
# window. With two, a third device failed with "No free USB channel".
USB_CHANNELS = 4
WATCHDOG_MODELS = [("none", "None"), ("i6300esb", "Intel 6300ESB"), ("itco", "Intel iTCO (Q35 only)")]
WATCHDOG_ACTIONS = [("reset", "Reset the machine"), ("poweroff", "Power off"),
                    ("shutdown", "Shut down"), ("pause", "Pause"), ("none", "Nothing")]
FS_DRIVERS = [("virtiofs", "virtiofs (fast, needs shared memory)"), ("9p", "9p (older guests)")]

UNITS = {"b": 1, "bytes": 1, "KB": 10 ** 3, "k": 2 ** 10, "KiB": 2 ** 10,
         "MB": 10 ** 6, "M": 2 ** 20, "MiB": 2 ** 20, "GB": 10 ** 9, "G": 2 ** 30,
         "GiB": 2 ** 30, "TB": 10 ** 12, "T": 2 ** 40, "TiB": 2 ** 40}
PREFIX = {"virtio": "vd", "sata": "sd", "scsi": "sd", "usb": "sd", "ide": "hd", "nvme": "nvme"}
GUEST_AGENT = "org.qemu.guest_agent.0"
SPICE_AGENT = "com.redhat.spice.0"


# Small helpers ---------------------------------------------------------

def parse(text):
    return ET.fromstring(text)


def to_string(root):
    return ET.tostring(root, encoding="unicode")


def copy(root):
    return parse(to_string(root))


def child(parent, tag, **attrs):
    """The first child TAG of PARENT, made if it is missing."""
    node = parent.find(tag)
    if node is None:
        node = ET.SubElement(parent, tag, **attrs)
    return node


def drop(parent, path):
    for node in parent.findall(path):
        parent.remove(node)


def devices(root):
    return child(root, "devices")


def label(choices, key):
    return dict(choices).get(key, key)


def to_mib(text, unit="KiB"):
    return int(int(text) * UNITS.get(unit or "KiB", 1024) // 2 ** 20)


def valid_name(name):
    name = (name or "").strip()
    if not name or "/" in name or any(ord(char) < 32 for char in name):
        raise ValueError("Enter a machine name without slashes or control characters.")
    return name


# vmctl's machines ------------------------------------------------------

def is_vmctl(root, store="/var/lib/libvirt/images/vmctl", network="vmctl"):
    """vmctl puts no mark in a machine. Its machines are known by their
    disks in vmctl's store, or by vmctl's own network."""
    store = store.rstrip("/") + "/"
    for disk in list_disks(root) + list_disks(root, "cdrom"):
        if disk["path"].startswith(store):
            return True
    return any(i["type"] == "network" and i["source"] == network for i in list_interfaces(root))


# The Sona marker -------------------------------------------------------

def marker(root):
    return root.find("metadata/" + MARKER)


def is_managed(root):
    return marker(root) is not None


def mark(root, **attrs):
    node = marker(root)
    if node is None:
        node = ET.SubElement(child(root, "metadata"), MARKER)
    for key, value in attrs.items():
        key = key.replace("_", "-")
        if value is None:
            node.attrib.pop(key, None)
        else:
            node.set(key, str(value))
    return node


def mark_get(root, key, default=None):
    node = marker(root)
    return default if node is None else node.get(key, default)


# General ---------------------------------------------------------------

def get_general(root):
    return {"name": root.findtext("name", ""), "title": root.findtext("title", ""),
            "description": root.findtext("description", ""), "uuid": root.findtext("uuid", ""),
            "os": mark_get(root, "os", "other")}


def set_general(root, values):
    """Name changes go through libvirt's rename; only the rest is written here."""
    for tag in ("title", "description"):
        if tag not in values:
            continue
        text = (values[tag] or "").strip()
        if text:
            child(root, tag).text = text
        else:
            drop(root, tag)
    if "os" in values:
        mark(root, os=values["os"])


# Processor -------------------------------------------------------------

def get_processor(root):
    vcpus = int(root.findtext("vcpu") or 1)
    cpu = root.find("cpu")
    values = {"vcpus": vcpus, "topology": False, "sockets": 1, "cores": vcpus, "threads": 1,
              "cpu_mode": "default", "cpu_model": "", "virt_type": root.get("type", "kvm")}
    if cpu is not None:
        mode = cpu.get("mode", "custom")
        model = cpu.findtext("model", "")
        if mode == "custom" and not model:
            mode = "default"
        values["cpu_mode"] = mode
        values["cpu_model"] = model
        top = cpu.find("topology")
        if top is not None:
            values.update(topology=True, sockets=int(top.get("sockets", 1)),
                          cores=int(top.get("cores", 1)), threads=int(top.get("threads", 1)))
    ostype = root.find("os/type")
    values["arch"] = ostype.get("arch", "x86_64") if ostype is not None else "x86_64"
    values["machine"] = ostype.get("machine", "") if ostype is not None else ""
    return values


def set_processor(root, values):
    vcpus = int(values["vcpus"])
    if vcpus < 1:
        raise ValueError("A machine needs at least one processor.")
    if values.get("topology"):
        product = int(values["sockets"]) * int(values["cores"]) * int(values["threads"])
        if product != vcpus:
            raise ValueError(f"Sockets times cores times threads must equal the number of processors, "
                             f"{vcpus}. It is {product} now.")
    child(root, "vcpu").text = str(vcpus)
    drop(root, "cpu")
    mode = values.get("cpu_mode", "default")
    attrs = {}
    if mode in ("host-passthrough", "host-model", "maximum"):
        attrs["mode"] = mode
    elif mode == "custom":
        if not values.get("cpu_model"):
            raise ValueError("Choose a processor model.")
        attrs["mode"] = "custom"
        attrs["match"] = "exact"
    if attrs or values.get("topology"):
        cpu = ET.SubElement(root, "cpu", **attrs)
        if mode == "custom":
            ET.SubElement(cpu, "model", fallback="allow").text = values["cpu_model"]
        if values.get("topology"):
            ET.SubElement(cpu, "topology", sockets=str(values["sockets"]), dies="1",
                          cores=str(values["cores"]), threads=str(values["threads"]))
    if values.get("virt_type"):
        root.set("type", values["virt_type"])


def set_platform(root, arch, machine, emulator=None):
    """Change architecture or machine type. Device addresses and PCI
    controllers belong to the old machine, so they are taken out and
    libvirt makes new ones."""
    ostype = child(child(root, "os"), "type")
    if not ostype.text:
        ostype.text = "hvm"
    changed = ostype.get("arch") != arch or (ostype.get("machine") or "") != (machine or "")
    ostype.set("arch", arch)
    if machine:
        ostype.set("machine", machine)
    else:
        ostype.attrib.pop("machine", None)
    if emulator:
        child(devices(root), "emulator").text = emulator
    if changed:
        for parent in root.iter():
            for node in list(parent):
                if node.tag == "address" and parent.tag not in ("source", "hostdev"):
                    parent.remove(node)
        dev = devices(root)
        for node in dev.findall("controller"):
            if node.get("type") in ("pci", "sata", "ide", "virtio-serial") or node.get("type") == "usb":
                dev.remove(node)
        drop(dev, "watchdog[@model='itco']")
        machine_is_q35 = (machine or "").startswith(("q35", "pc-q35"))
        for disk in dev.findall("disk"):
            target = disk.find("target")
            if target is None:
                continue
            bus = target.get("bus")
            if bus == "sata" and not arch_is_x86(arch):
                change_disk_bus(root, disk, "scsi")
            elif bus == "ide" and machine_is_q35:
                change_disk_bus(root, disk, "sata")
        if not arch_is_x86(arch):
            features = root.find("features")
            if features is not None:
                drop(features, "apic")
                drop(features, "smm")
                drop(features, "hyperv")
                if arch not in ("aarch64",):
                    drop(features, "acpi")
            for node in dev.findall("input"):
                if node.get("bus") == "ps2":
                    dev.remove(node)
        ensure_usb_controller(root)
    return changed


def arch_is_x86(arch):
    return arch in ("x86_64", "i686", "i386")


# Memory ----------------------------------------------------------------

def get_memory(root):
    mem = root.find("memory")
    cur = root.find("currentMemory")
    memory = to_mib(mem.text, mem.get("unit")) if mem is not None else 1024
    current = to_mib(cur.text, cur.get("unit")) if cur is not None else memory
    balloon = root.find("devices/memballoon")
    backing = root.find("memoryBacking")
    return {"memory": memory, "current": current,
            "balloon": balloon is None or balloon.get("model") != "none",
            "shared": backing is not None and backing.find("access[@mode='shared']") is not None,
            "hugepages": backing is not None and backing.find("hugepages") is not None}


def set_memory(root, values):
    memory = int(values["memory"])
    current = min(int(values.get("current") or memory), memory)
    if memory < 16:
        raise ValueError("A machine needs at least 16 MiB of memory.")
    child(root, "memory").set("unit", "MiB")
    root.find("memory").text = str(memory)
    child(root, "currentMemory").set("unit", "MiB")
    root.find("currentMemory").text = str(current if values.get("balloon", True) else memory)
    dev = devices(root)
    drop(dev, "memballoon")
    ET.SubElement(dev, "memballoon", model="virtio" if values.get("balloon", True) else "none")
    drop(root, "memoryBacking")
    if values.get("shared") or values.get("hugepages"):
        backing = ET.SubElement(root, "memoryBacking")
        if values.get("hugepages"):
            ET.SubElement(backing, "hugepages")
        if values.get("shared"):
            if not values.get("hugepages"):
                ET.SubElement(backing, "source", type="memfd")
            ET.SubElement(backing, "access", mode="shared")


# Firmware and boot -----------------------------------------------------

def get_firmware(root):
    os_node = root.find("os")
    loader = os_node.find("loader") if os_node is not None else None
    firmware = mark_get(root, "firmware")
    if firmware not in dict(FIRMWARES):
        if os_node is not None and os_node.get("firmware") == "efi":
            secure = os_node.find("firmware/feature[@name='secure-boot']")
            firmware = "uefi-secure" if secure is not None and secure.get("enabled") == "yes" else "uefi"
        elif loader is not None and loader.get("type") == "pflash":
            firmware = "uefi-secure" if loader.get("secure") == "yes" else "uefi"
        else:
            firmware = "bios"
    bootmenu = os_node.find("bootmenu") if os_node is not None else None
    return {"firmware": firmware, "tpm": root.find("devices/tpm") is not None,
            "boot_menu": bootmenu is not None and bootmenu.get("enable") == "yes",
            "loader": loader.text if loader is not None else None,
            "nvram": os_node.findtext("nvram") if os_node is not None else None}


def set_firmware(root, firmware, loader=None, nvram=None):
    """FIRMWARE is bios, uefi or uefi-secure. LOADER is what
    host.choose_firmware found: {"code", "vars", "smm", "format"}.
    NVRAM is this machine's own qcow2 copy of the variables (Sona makes
    it, because libvirt cannot convert the raw template and internal
    snapshots need qcow2)."""
    os_node = child(root, "os")
    old_firmware = get_firmware(root)["firmware"]
    for tag in ("loader", "nvram", "firmware"):
        drop(os_node, tag)
    os_node.attrib.pop("firmware", None)
    features = child(root, "features")
    if firmware == "bios" or loader is None:
        mark(root, firmware="bios", nvram_template=None)
        drop(features, "smm")
        return old_firmware != "bios"
    attrs = {"readonly": "yes", "type": "pflash", "format": loader.get("format", "raw")}
    if loader.get("smm"):
        attrs["secure"] = "yes"
    node = ET.Element("loader", **attrs)
    node.text = loader["code"]
    os_node.insert(list(os_node).index(os_node.find("type")) + 1 if os_node.find("type") is not None else 0, node)
    if nvram:
        nv = ET.SubElement(os_node, "nvram", format="qcow2")
        if loader.get("template"):
            # Sona's own qcow2 template: libvirt then has nothing to convert.
            nv.set("template", loader["template"])
            nv.set("templateFormat", "qcow2")
        nv.text = nvram
    elif loader.get("vars"):
        ET.SubElement(os_node, "nvram", template=loader["vars"])
    if loader.get("smm"):
        child(features, "smm").set("state", "on")
    else:
        drop(features, "smm")
    previous_template = mark_get(root, "nvram-template")
    mark(root, firmware=firmware, nvram_template=loader.get("vars"))
    return old_firmware != firmware or previous_template != loader.get("vars")


def set_tpm(root, on):
    dev = devices(root)
    drop(dev, "tpm")
    if on:
        arch = get_processor(root)["arch"]
        tpm = ET.SubElement(dev, "tpm", model="tpm-crb" if arch_is_x86(arch) else "tpm-tis")
        ET.SubElement(tpm, "backend", type="emulator", version="2.0")


def set_boot_menu(root, on):
    os_node = child(root, "os")
    drop(os_node, "bootmenu")
    if on:
        ET.SubElement(os_node, "bootmenu", enable="yes", timeout="5000")


def _bootable(root):
    """(key, element, label) for every device that can boot."""
    items = []
    for disk in root.findall("devices/disk"):
        target = disk.find("target")
        if target is None:
            continue
        dev = target.get("dev")
        source = disk.find("source")
        path = source.get("file") or source.get("dev") or "" if source is not None else ""
        name = path.rsplit("/", 1)[-1]
        if disk.get("device") == "cdrom":
            text = f"CD or DVD drive {dev}" + (f", {name}" if name else ", empty")
        else:
            text = f"Disk {dev}" + (f", {name}" if name else "")
        items.append((f"disk:{dev}", disk, text))
    for index, iface in enumerate(root.findall("devices/interface")):
        model = iface.find("model")
        text = f"Network adapter {index + 1}" + (f", {model.get('type')}" if model is not None else "")
        items.append((f"net:{index}", iface, text))
    for index, host in enumerate(root.findall("devices/hostdev")):
        items.append((f"hostdev:{index}", host, f"Passed through device {index + 1}"))
    return items


def normalize_boot(root):
    """Turn the old <os><boot dev=.../> list into per-device boot order,
    which can order single disks. The two may not be mixed."""
    os_node = root.find("os")
    if os_node is None:
        return
    old = [node.get("dev") for node in os_node.findall("boot")]
    if not old:
        return
    drop(os_node, "boot")
    if any(node.find("boot") is not None for _, node, _ in _bootable(root)):
        return
    order = 1
    for dev in old:
        if dev == "hd":
            nodes = root.findall("devices/disk[@device='disk']")
        elif dev == "cdrom":
            nodes = root.findall("devices/disk[@device='cdrom']")
        elif dev == "network":
            nodes = root.findall("devices/interface")
        else:
            nodes = []
        for node in nodes[:1]:
            ET.SubElement(node, "boot", order=str(order))
            order += 1


def get_boot_order(root):
    normalize_boot(root)
    items = []
    for key, node, text in _bootable(root):
        boot = node.find("boot")
        order = int(boot.get("order")) if boot is not None else None
        items.append({"key": key, "label": text, "enabled": order is not None, "order": order})
    items.sort(key=lambda item: (item["order"] is None, item["order"] or 0))
    return items


def set_boot_order(root, entries):
    """ENTRIES: [(key, enabled)] in the wanted order."""
    normalize_boot(root)
    nodes = {key: node for key, node, _ in _bootable(root)}
    for node in nodes.values():
        drop(node, "boot")
    order = 1
    for key, enabled in entries:
        if enabled and key in nodes:
            node = nodes[key]
            boot = ET.Element("boot", order=str(order))
            # libvirt wants <boot> before <address> only by convention; any place is valid.
            node.append(boot)
            order += 1


# Disks and CD or DVD drives -------------------------------------------

def list_disks(root, device="disk"):
    result = []
    for disk in root.findall("devices/disk"):
        if (disk.get("device") or "disk") != device:
            continue
        target = disk.find("target")
        driver = disk.find("driver")
        source = disk.find("source")
        path = ""
        if source is not None:
            path = source.get("file") or source.get("dev") or source.get("name") or ""
        result.append({
            "target": target.get("dev") if target is not None else "",
            "bus": target.get("bus", "") if target is not None else "",
            "path": path, "type": disk.get("type", "file"),
            "format": driver.get("type", "raw") if driver is not None else "raw",
            "cache": driver.get("cache", "default") if driver is not None else "default",
            "discard": driver.get("discard", "default") if driver is not None else "default",
            "readonly": disk.find("readonly") is not None,
            "device": device})
    return result


def find_disk(root, target):
    for disk in root.findall("devices/disk"):
        node = disk.find("target")
        if node is not None and node.get("dev") == target:
            return disk
    raise KeyError(target)


def _target_name(prefix, index):
    if prefix == "nvme":
        return f"nvme{index}n1"
    letters = ""
    index += 1
    while index:
        index, rest = divmod(index - 1, 26)
        letters = chr(ord("a") + rest) + letters
    return prefix + letters


def next_target(root, bus):
    used = {node.get("dev") for node in root.findall("devices/disk/target")}
    prefix = PREFIX.get(bus, "sd")
    index = 0
    while _target_name(prefix, index) in used:
        index += 1
    return _target_name(prefix, index)


def ensure_controllers(root):
    dev = devices(root)
    buses = {node.get("bus") for node in root.findall("devices/disk/target")}
    if "scsi" in buses and dev.find("controller[@type='scsi']") is None:
        ET.SubElement(dev, "controller", type="scsi", index="0", model="virtio-scsi")
    for target in root.findall("devices/disk/target[@bus='nvme']"):
        index = int(re.sub(r"\D.*", "", target.get("dev")[4:]) or 0)
        if dev.find(f"controller[@type='nvme'][@index='{index}']") is None:
            ET.SubElement(dev, "controller", type="nvme", index=str(index))
    if "usb" in buses:
        ensure_usb_controller(root, required=True)


def _nvme_serial(disk):
    """libvirt wants a serial number on every NVMe disk."""
    target = disk.find("target")
    if target is not None and target.get("bus") == "nvme" and disk.find("serial") is None:
        ET.SubElement(disk, "serial").text = "sona-" + uuidlib.uuid4().hex[:12]


def add_disk(root, path, fmt="qcow2", bus="virtio", device="disk", readonly=False,
             cache="default", discard=None):
    """DISCARD None means: unmap for a disk the machine writes to, so the
    space of files deleted inside the machine goes back to this computer
    (as vmctl does), and nothing for discs and read-only disks."""
    if discard is None:
        discard = "unmap" if device == "disk" and not readonly else "default"
    target = next_target(root, bus)
    disk = ET.SubElement(devices(root), "disk", type="file", device=device)
    driver = ET.SubElement(disk, "driver", name="qemu", type=fmt)
    if cache != "default":
        driver.set("cache", cache)
    if discard != "default":
        driver.set("discard", discard)
    if path:
        ET.SubElement(disk, "source", file=path)
    ET.SubElement(disk, "target", dev=target, bus=bus)
    if readonly or device == "cdrom":
        ET.SubElement(disk, "readonly")
    _nvme_serial(disk)
    ensure_controllers(root)
    return target


def change_disk_bus(root, disk, bus):
    target = disk.find("target")
    if target.get("bus") == bus:
        return target.get("dev")
    drop(disk, "address")
    target.set("dev", "")
    target.set("dev", next_target(root, bus))
    target.set("bus", bus)
    if bus == "usb" and disk.get("device") == "cdrom":
        target.set("removable", "on")
    _nvme_serial(disk)
    ensure_controllers(root)
    return target.get("dev")


def update_disk(root, target, values):
    """VALUES may hold bus, cache, discard, readonly, format. Returns the
    (maybe new) target name."""
    disk = find_disk(root, target)
    driver = child(disk, "driver", name="qemu")
    for key in ("cache", "discard"):
        if key in values:
            if values[key] in (None, "default"):
                driver.attrib.pop(key, None)
            else:
                driver.set(key, values[key])
    if "format" in values:
        driver.set("type", values["format"])
    if "readonly" in values and disk.get("device") != "cdrom":
        drop(disk, "readonly")
        if values["readonly"]:
            ET.SubElement(disk, "readonly")
    if "bus" in values:
        target = change_disk_bus(root, disk, values["bus"])
    return target


def remove_disk(root, target):
    disk = find_disk(root, target)
    devices(root).remove(disk)
    source = disk.find("source")
    return source.get("file") if source is not None else None


def set_media(root, target, path):
    """Put PATH (an ISO file) into a CD or DVD drive, or eject with None."""
    disk = find_disk(root, target)
    drop(disk, "source")
    if path:
        source = ET.Element("source", file=path)
        disk.insert(list(disk).index(disk.find("target")), source)
    child(disk, "driver", name="qemu").set("type", "raw")
    return disk


def cdrom_bus(root):
    """The bus a new CD or DVD drive gets on this kind of machine."""
    proc = get_processor(root)
    if arch_is_x86(proc["arch"]):
        return "sata" if "q35" in proc["machine"] else "ide"
    return "scsi"


def drive_for(root, path):
    """The CD or DVD drive that already holds PATH, else the first empty
    one, else None."""
    drives = list_disks(root, "cdrom")
    for drive in drives:
        if path and drive["path"] == path:
            return drive["target"]
    for drive in drives:
        if not drive["path"]:
            return drive["target"]
    return None


def device_xml(node):
    """One device as a string for libvirt's update-device and attach."""
    return ET.tostring(node, encoding="unicode")


def disk_paths(root):
    """Writable disk files: the ones that belong to the machine."""
    return [d["path"] for d in list_disks(root) if d["path"] and not d["readonly"] and d["type"] == "file"]


# Network ---------------------------------------------------------------

def list_interfaces(root):
    result = []
    for iface in root.findall("devices/interface"):
        kind = iface.get("type", "user")
        backend = iface.find("backend")
        if kind == "user" and backend is not None and backend.get("type") == "passt":
            kind = "passt"
        source = iface.find("source")
        model = iface.find("model")
        mac = iface.find("mac")
        link = iface.find("link")
        forwards = []
        for forward in iface.findall("portForward"):
            for item in forward.findall("range"):
                forwards.append((forward.get("proto", "tcp"), int(item.get("start")),
                                 int(item.get("to") or item.get("start"))))
        result.append({"type": kind,
                       "source": (source.get("network") or source.get("bridge") or "") if source is not None else "",
                       "model": model.get("type", "virtio") if model is not None else "virtio",
                       "mac": mac.get("address", "") if mac is not None else "",
                       "link": link is None or link.get("state") != "down",
                       "forwards": forwards})
    return result


MAC_RE = re.compile(r"^([0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}$")


def _fill_interface(iface, values):
    for tag in ("source", "model", "mac", "link", "backend", "portForward"):
        drop(iface, tag)
    kind = values.get("type", "user")
    iface.set("type", "user" if kind == "passt" else kind)
    if kind == "network":
        ET.SubElement(iface, "source", network=values.get("source") or "default")
    elif kind == "bridge":
        if not values.get("source"):
            raise ValueError("Enter the name of the host bridge, for example br0.")
        ET.SubElement(iface, "source", bridge=values["source"])
    mac = (values.get("mac") or "").strip()
    if mac:
        if not MAC_RE.match(mac):
            raise ValueError("A MAC address looks like 52:54:00:12:34:56. Leave it empty for an automatic one.")
        ET.SubElement(iface, "mac", address=mac.lower())
    ET.SubElement(iface, "model", type=values.get("model") or "virtio")
    if kind == "passt":
        ET.SubElement(iface, "backend", type="passt")
        for proto, host, guest in values.get("forwards", []):
            forward = ET.SubElement(iface, "portForward", proto=proto)
            ET.SubElement(forward, "range", start=str(int(host)), to=str(int(guest)))
    elif values.get("forwards"):
        raise ValueError("Port forwarding needs the type User networking with passt.")
    if not values.get("link", True):
        ET.SubElement(iface, "link", state="down")


def add_interface(root, values):
    iface = ET.SubElement(devices(root), "interface")
    _fill_interface(iface, values)
    return len(root.findall("devices/interface")) - 1


def update_interface(root, index, values):
    iface = root.findall("devices/interface")[index]
    boot = iface.find("boot")
    address = iface.find("address")
    old_model = iface.find("model")
    old_model = old_model.get("type") if old_model is not None else None
    drop(iface, "boot")
    drop(iface, "address")
    _fill_interface(iface, values)
    if boot is not None:
        iface.append(boot)
    # A new model is a new PCI device; libvirt picks its address again.
    if address is not None and old_model == (values.get("model") or "virtio"):
        iface.append(address)


def remove_interface(root, index):
    iface = root.findall("devices/interface")[index]
    devices(root).remove(iface)


# Display ---------------------------------------------------------------

def get_display(root):
    graphics = root.find("devices/graphics")
    video = root.find("devices/video/model")
    kind = graphics.get("type") if graphics is not None else "none"
    gl = graphics.find("gl") if graphics is not None else None
    clip = graphics.find("clipboard") if graphics is not None else None
    accel = video.find("acceleration") if video is not None else None
    return {"graphics": kind if kind in ("spice", "vnc") else "none",
            "video": video.get("type", "virtio") if video is not None else "none",
            "accel3d": accel is not None and accel.get("accel3d") == "yes",
            "gl": gl is not None and gl.get("enable") == "yes",
            "clipboard": clip is None or clip.get("copypaste") != "no"}


def set_display(root, values):
    dev = devices(root)
    drop(dev, "graphics")
    kind = values.get("graphics", "spice")
    accel = bool(values.get("accel3d")) and kind == "spice" and values.get("video") == "virtio"
    if kind in ("spice", "vnc"):
        graphics = ET.SubElement(dev, "graphics", type=kind)
        if accel:
            ET.SubElement(graphics, "listen", type="none")
            ET.SubElement(graphics, "gl", enable="yes")
        else:
            ET.SubElement(graphics, "listen", type="socket")
        if kind == "spice":
            ET.SubElement(graphics, "clipboard", copypaste="yes" if values.get("clipboard", True) else "no")
    if kind != "spice":
        # SPICE channels cannot exist without SPICE graphics.
        drop(dev, "channel[@type='spicevmc']")
        drop(dev, "redirdev[@type='spicevmc']")
    elif _channel(root, SPICE_AGENT) is None:
        channel = ET.SubElement(dev, "channel", type="spicevmc")
        ET.SubElement(channel, "target", type="virtio", name=SPICE_AGENT)
    drop(dev, "video")
    video = ET.SubElement(dev, "video")
    model = ET.SubElement(video, "model", type=values.get("video") or "virtio")
    if accel:
        ET.SubElement(model, "acceleration", accel3d="yes")
    _sync_audio(root)


def _sync_audio(root):
    """Sound through the screen window needs SPICE; without SPICE that
    sound card stays silent. Sound straight to this computer (PipeWire
    or PulseAudio) does not depend on the screen and is left alone."""
    dev = devices(root)
    spice = dev.find("graphics[@type='spice']") is not None
    kind = "spice" if spice else "none"
    audios = dev.findall("audio")
    if not audios:
        if dev.find("sound") is None:
            return
        ET.SubElement(dev, "audio", id="1", type=kind)
        return
    for audio in audios:
        if audio.get("type") in ("spice", "none"):
            audio.set("type", kind)


# Sound -----------------------------------------------------------------

def _audio(root):
    return root.find("devices/audio[@id='1']")


def get_sound(root):
    """MODEL is the sound card. OUTPUT is where its sound goes: "local"
    straight into this computer's sound server (PipeWire or
    PulseAudio, BACKEND), with the least delay and also while no
    screen is open; or "spice" through the screen window."""
    audio = _audio(root)
    kind = audio.get("type") if audio is not None else "spice"
    local = kind in LOCAL_AUDIO
    values = {"output": "local" if local else "spice", "backend": kind if local else None}
    sound = root.find("devices/sound")
    if sound is None:
        return dict(values, model="none", microphone=False)
    codec = sound.find("codec")
    model = sound.get("model", "ich9")
    microphone = codec is not None and codec.get("type") in ("duplex", "micro")
    if model not in HDA_MODELS:
        microphone = mark_get(root, "microphone", "no") == "yes"
    return dict(values, model=model, microphone=microphone)


def set_audio_output(root, output, backend="pipewire", runtime_dir=None, stream=None):
    """Write the machine's audio backend (libvirt <audio id="1">).
    "local": PipeWire or PulseAudio with a small buffer (20 ms) for
    screen readers and audio games, the microphone through the same
    server. "spice": through the screen window."""
    dev = devices(root)
    old = _audio(root)
    index = list(dev).index(old) if old is not None else len(dev)
    if old is not None:
        dev.remove(old)
    if output == "local":
        backend = backend if backend in LOCAL_AUDIO else "pipewire"
        audio = ET.Element("audio", id="1", type=backend, timerPeriod=str(AUDIO_TIMER_US))
        if backend == "pipewire" and runtime_dir:
            audio.set("runtimeDir", runtime_dir)
        if backend == "pulseaudio" and runtime_dir:
            audio.set("serverName", f"unix:{runtime_dir}/pulse/native")
        stream = stream or root.findtext("name") or "Virtual machine"
        ET.SubElement(audio, "input", latency=str(AUDIO_LATENCY_US), streamName=f"{stream} microphone")
        ET.SubElement(audio, "output", latency=str(AUDIO_LATENCY_US), streamName=stream)
    else:
        audio = ET.Element("audio", id="1", type="spice")
    dev.insert(index, audio)
    _sync_audio(root)


def set_sound(root, values):
    """VALUES: model, microphone, and optionally output, backend,
    runtime_dir. Without output the machine keeps where its sound goes."""
    dev = devices(root)
    drop(dev, "sound")
    model = values.get("model", "ich9")
    mark(root, microphone="yes" if values.get("microphone") else "no")
    if "output" in values:
        set_audio_output(root, values["output"], values.get("backend") or "pipewire",
                         values.get("runtime_dir"), values.get("stream"))
    if model == "none":
        return
    if model == "usb":
        ensure_usb_controller(root, required=True)
    sound = ET.SubElement(dev, "sound", model=model)
    if model in HDA_MODELS:
        ET.SubElement(sound, "codec", type="duplex" if values.get("microphone") else "output")
    ET.SubElement(sound, "audio", id="1")
    if _audio(root) is None:
        ET.SubElement(dev, "audio", id="1", type="spice")
    _sync_audio(root)


# USB -------------------------------------------------------------------

def get_usb(root):
    controllers = root.findall("devices/controller[@type='usb']")
    models = {node.get("model", "") for node in controllers}
    if not controllers:
        kind = "usb3"
    elif "none" in models:
        kind = "none"
    elif any("xhci" in model for model in models):
        kind = "usb3"
    else:
        kind = "usb2"
    hostdevs = []
    for host in root.findall("devices/hostdev[@type='usb']"):
        vendor = host.find("source/vendor")
        product = host.find("source/product")
        if vendor is not None and product is not None:
            hostdevs.append((vendor.get("id").lower(), product.get("id").lower()))
    return {"controller": kind,
            "redirect": root.find("devices/redirdev[@type='spicevmc']") is not None,
            "hostdevs": hostdevs}


def ensure_usb_controller(root, required=False):
    dev = devices(root)
    controllers = dev.findall("controller[@type='usb']")
    if controllers and not (required and any(c.get("model") == "none" for c in controllers)):
        return
    for node in controllers:
        dev.remove(node)
    ET.SubElement(dev, "controller", type="usb", index="0", model="qemu-xhci", ports="15")


def set_usb(root, values):
    dev = devices(root)
    drop(dev, "controller[@type='usb']")
    kind = values.get("controller", "usb3")
    arch = get_processor(root)["arch"]
    if kind == "usb3" or (kind == "usb2" and not arch_is_x86(arch)):
        ET.SubElement(dev, "controller", type="usb", index="0", model="qemu-xhci", ports="15")
    elif kind == "usb2":
        ET.SubElement(dev, "controller", type="usb", index="0", model="ich9-ehci1")
        for number, port in ((1, 0), (2, 2), (3, 4)):
            companion = ET.SubElement(dev, "controller", type="usb", index="0", model=f"ich9-uhci{number}")
            ET.SubElement(companion, "master", startport=str(port))
    else:
        ET.SubElement(dev, "controller", type="usb", index="0", model="none")
        uses_usb = [node for node in dev if node.get("bus") == "usb" and node.tag != "redirdev"]
        uses_usb += dev.findall("disk/target[@bus='usb']") + dev.findall("sound[@model='usb']")
        if uses_usb or values.get("hostdevs"):
            raise ValueError("Other devices use USB: the tablet, keyboard, a USB disk, USB sound or a "
                             "passed through USB device. Change those first, or keep a USB controller.")
        values = dict(values, redirect=False)
    drop(dev, "redirdev")
    if values.get("redirect"):
        for _ in range(USB_CHANNELS):
            ET.SubElement(dev, "redirdev", bus="usb", type="spicevmc")
    drop(dev, "hostdev[@type='usb']")
    for vendor, product in values.get("hostdevs", []):
        host = ET.SubElement(dev, "hostdev", mode="subsystem", type="usb", managed="yes")
        # Optional: the machine starts without the device when it is not
        # plugged in, instead of not starting at all.
        source = ET.SubElement(host, "source", startupPolicy="optional")
        ET.SubElement(source, "vendor", id=_hex(vendor))
        ET.SubElement(source, "product", id=_hex(product))


def usb_upgrade(root):
    """Machines made before: as many SPICE USB channels as new machines
    get, and passed through USB devices that may be unplugged. True when
    something changed."""
    changed = False
    dev = devices(root)
    channels = dev.findall("redirdev[@type='spicevmc']")
    if channels:
        place = list(dev).index(channels[-1]) + 1
        for _ in range(USB_CHANNELS - len(channels)):
            dev.insert(place, ET.Element("redirdev", bus="usb", type="spicevmc"))
            changed = True
    for source in dev.findall("hostdev[@type='usb']/source"):
        if source.find("vendor") is not None and source.get("startupPolicy") is None:
            source.set("startupPolicy", "optional")
            changed = True
    return changed


def _hex(value):
    value = str(value).lower()
    return value if value.startswith("0x") else "0x" + value


# Shared folders --------------------------------------------------------

def list_filesystems(root):
    result = []
    for fs in root.findall("devices/filesystem"):
        driver = fs.find("driver")
        source = fs.find("source")
        target = fs.find("target")
        result.append({"driver": "virtiofs" if driver is not None and driver.get("type") == "virtiofs" else "9p",
                       "source": source.get("dir", "") if source is not None else "",
                       "target": target.get("dir", "") if target is not None else "",
                       "readonly": fs.find("readonly") is not None})
    return result


TAG_RE = re.compile(r"^[A-Za-z0-9_.-]{1,36}$")


def add_filesystem(root, source, target, driver="virtiofs", readonly=False, binary=None):
    """Returns True when shared memory had to be turned on for virtiofs."""
    if not TAG_RE.match(target or ""):
        raise ValueError("The share name may have letters, digits, dot, dash and underscore, at most 36.")
    if any(fs["target"] == target for fs in list_filesystems(root)):
        raise ValueError(f"There is already a shared folder named {target}.")
    fs = ET.SubElement(devices(root), "filesystem", type="mount", accessmode="passthrough")
    if driver == "virtiofs":
        ET.SubElement(fs, "driver", type="virtiofs")
        if binary:
            ET.SubElement(fs, "binary", path=binary)
    ET.SubElement(fs, "source", dir=source)
    ET.SubElement(fs, "target", dir=target)
    if readonly:
        ET.SubElement(fs, "readonly")
    if driver == "virtiofs" and not get_memory(root)["shared"]:
        values = get_memory(root)
        values["shared"] = True
        set_memory(root, values)
        return True
    return False


def remove_filesystem(root, index):
    fs = root.findall("devices/filesystem")[index]
    devices(root).remove(fs)


# Other devices ---------------------------------------------------------

def _channel(root, name):
    for node in root.findall("devices/channel"):
        target = node.find("target")
        if target is not None and target.get("name") == name:
            return node
    return None


def _input(root, kind):
    for node in root.findall("devices/input"):
        if node.get("type") == kind and node.get("bus") != "ps2":
            return node
    return None


def get_other(root):
    watchdog = root.find("devices/watchdog")
    return {"serial": root.find("devices/serial") is not None or root.find("devices/console") is not None,
            "guest_agent": _channel(root, GUEST_AGENT) is not None,
            "spice_agent": _channel(root, SPICE_AGENT) is not None,
            "rng": root.find("devices/rng") is not None,
            "tablet": _input(root, "tablet") is not None,
            "keyboard": _input(root, "keyboard") is not None,
            "watchdog": watchdog.get("model") if watchdog is not None else "none",
            "watchdog_action": watchdog.get("action", "reset") if watchdog is not None else "reset"}


def set_other(root, values):
    dev = devices(root)
    have_usb = get_usb(root)["controller"] != "none"
    if values.get("serial") and dev.find("serial") is None and dev.find("console") is None:
        if get_processor(root)["arch"] == "s390x":
            # IBM Z has one operator console (SCLP) and no serial port.
            console = ET.SubElement(dev, "console", type="pty")
            ET.SubElement(console, "target", type="sclp")
        else:
            ET.SubElement(dev, "serial", type="pty")
            ET.SubElement(dev, "console", type="pty")
    elif not values.get("serial"):
        drop(dev, "serial")
        drop(dev, "console")
    for name, key, kind in ((GUEST_AGENT, "guest_agent", "unix"), (SPICE_AGENT, "spice_agent", "spicevmc")):
        node = _channel(root, name)
        if values.get(key) and node is None:
            channel = ET.SubElement(dev, "channel", type=kind)
            ET.SubElement(channel, "target", type="virtio", name=name)
        elif not values.get(key) and node is not None:
            dev.remove(node)
    drop(dev, "rng")
    if values.get("rng"):
        rng = ET.SubElement(dev, "rng", model="virtio")
        ET.SubElement(rng, "backend", model="random").text = "/dev/urandom"
    for kind in ("tablet", "keyboard"):
        node = _input(root, kind)
        if node is not None:
            dev.remove(node)
        if values.get(kind):
            ET.SubElement(dev, "input", type=kind, bus="usb" if have_usb else "virtio")
    drop(dev, "watchdog")
    model = values.get("watchdog", "none")
    if model != "none":
        ET.SubElement(dev, "watchdog", model=model, action=values.get("watchdog_action", "reset"))


# PCI passthrough -------------------------------------------------------

PCI_RE = re.compile(r"^([0-9a-fA-F]{4}):([0-9a-fA-F]{2}):([0-9a-fA-F]{2})\.([0-7])$")


def list_pci_hostdevs(root):
    result = []
    for host in root.findall("devices/hostdev[@type='pci']"):
        address = host.find("source/address")
        if address is None:
            continue
        parts = [int(address.get(key, "0"), 16) for key in ("domain", "bus", "slot", "function")]
        result.append("%04x:%02x:%02x.%x" % tuple(parts))
    return result


def set_pci_hostdevs(root, addresses):
    dev = devices(root)
    drop(dev, "hostdev[@type='pci']")
    for text in addresses:
        match = PCI_RE.match(text)
        if not match:
            raise ValueError(f"{text} is not a PCI address like 0000:01:00.0.")
        host = ET.SubElement(dev, "hostdev", mode="subsystem", type="pci", managed="yes")
        source = ET.SubElement(host, "source")
        domain, bus, slot, function = match.groups()
        ET.SubElement(source, "address", domain="0x" + domain, bus="0x" + bus, slot="0x" + slot,
                      function="0x" + function)


# New machines ----------------------------------------------------------

def new_machine(spec):
    """Build the XML of a new machine. SPEC keys: name, arch, machine,
    virt_type, emulator, memory, vcpus, os, disk (path or None),
    disk_format, iso (path or None), firmware, loader, nvram, tpm,
    clipboard. Everything else gets a sensible default for the system
    type (Windows has no VirtIO drivers on its install disc)."""
    name = valid_name(spec["name"])
    arch = spec.get("arch", "x86_64")
    os_type = spec.get("os", "linux")
    windows = os_type.startswith("windows")
    x86 = arch_is_x86(arch)
    root = ET.Element("domain", type=spec.get("virt_type", "kvm"))
    ET.SubElement(root, "name").text = name
    ET.SubElement(root, "uuid").text = spec.get("uuid") or str(uuidlib.uuid4())
    mark(root, os=os_type, thin_disks="yes")
    os_node = ET.SubElement(root, "os")
    ET.SubElement(os_node, "type", arch=arch, machine=spec.get("machine") or default_machine(arch)).text = "hvm"
    features = ET.SubElement(root, "features")
    if x86 or arch == "aarch64":
        ET.SubElement(features, "acpi")
    if x86:
        ET.SubElement(features, "apic")
    if windows and x86 and root.get("type") == "kvm":
        hyperv = ET.SubElement(features, "hyperv", mode="custom")
        for tag in ("relaxed", "vapic"):
            ET.SubElement(hyperv, tag, state="on")
        ET.SubElement(hyperv, "spinlocks", state="on", retries="8191")
    clock = ET.SubElement(root, "clock", offset="localtime" if windows else "utc")
    if windows and x86 and root.get("type") == "kvm":
        ET.SubElement(clock, "timer", name="hypervclock", present="yes")
    dev = ET.SubElement(root, "devices")
    if spec.get("emulator"):
        ET.SubElement(dev, "emulator").text = spec["emulator"]
    set_memory(root, {"memory": spec.get("memory", 2048), "balloon": True})
    mode = "host-passthrough" if root.get("type") == "kvm" else ("maximum" if arch in MAX_CPU_ARCHES else "default")
    set_processor(root, {"vcpus": spec.get("vcpus", 2), "cpu_mode": mode, "virt_type": root.get("type")})
    ensure_usb_controller(root)
    disk_bus = spec.get("disk_bus") or ("sata" if windows and x86 else "virtio")
    disks = list(spec.get("disks") or [])
    if spec.get("disk"):
        disks.insert(0, (spec["disk"], spec.get("disk_format", "qcow2"), disk_bus))
    for path, fmt, bus in disks:
        add_disk(root, path, fmt, bus or disk_bus)
    cd_bus = "sata" if x86 and get_processor(root)["machine"].startswith(("q35", "pc-q35")) else (
        "ide" if x86 else "scsi")
    for iso in spec.get("isos", [spec.get("iso")] if spec.get("iso") else [None]):
        add_disk(root, iso, "raw", cd_bus, device="cdrom")
    boot = [("disk:" + d["target"], True) for d in list_disks(root)]
    boot += [("disk:" + d["target"], True) for d in list_disks(root, "cdrom")]
    if spec.get("network", True):
        add_interface(root, {"type": "user", "model": spec.get("net_model") or ("e1000e" if windows else "virtio")})
    set_boot_order(root, boot)
    set_firmware(root, spec.get("firmware", "bios"), spec.get("loader"), spec.get("nvram"))
    if spec.get("tpm"):
        set_tpm(root, True)
    graphics = spec.get("graphics", "spice")
    video = spec.get("video") or ("vga" if windows and x86 else ("virtio" if x86 or arch in ("aarch64", "riscv64") else "vga"))
    if arch == "s390x":
        graphics, video = "none", "none"
    set_display(root, {"graphics": graphics, "video": video, "clipboard": spec.get("clipboard", True)})
    if arch != "s390x":
        set_sound(root, {"model": spec.get("sound") or ("ich9" if x86 or arch == "aarch64" else "usb"),
                         "microphone": spec.get("microphone", False),
                         "output": spec.get("sound_output") or "spice",
                         "backend": spec.get("sound_backend"), "runtime_dir": spec.get("audio_runtime_dir")})
    set_other(root, {"serial": True, "guest_agent": True, "spice_agent": graphics == "spice", "rng": True,
                     "tablet": arch != "s390x", "keyboard": not x86 and arch != "s390x",
                     "watchdog": "none"})
    if graphics == "spice" and spec.get("usb_redirect", True) and arch != "s390x":
        values = get_usb(root)
        values["redirect"] = True
        set_usb(root, values)
    return root


def default_machine(arch):
    return {"x86_64": "q35", "i686": "q35", "aarch64": "virt", "armv7l": "virt", "riscv64": "virt",
            "ppc64": "pseries", "ppc64le": "pseries", "s390x": "s390-ccw-virtio"}.get(arch, "virt")


def clone_xml(root, name, disk_map, nvram=None):
    """A copy of ROOT for a clone. DISK_MAP maps old disk files to the new
    copies. MAC addresses, the UUID and device paths libvirt made are
    taken out so libvirt makes new ones."""
    new = copy(root)
    new.find("name").text = valid_name(name)
    new.find("uuid").text = str(uuidlib.uuid4())
    for disk in new.findall("devices/disk"):
        source = disk.find("source")
        if source is not None and source.get("file") in disk_map:
            source.set("file", disk_map[source.get("file")])
    for iface in new.findall("devices/interface"):
        drop(iface, "mac")
        drop(iface, "target")
    for listen in new.findall("devices/graphics/listen"):
        listen.attrib.pop("socket", None)
    for path in ("devices/serial/source", "devices/console/source", "devices/channel/source"):
        for node in new.findall(path):
            node.attrib.pop("path", None)
    os_node = new.find("os")
    nv = os_node.find("nvram") if os_node is not None else None
    if nv is not None:
        if nvram:
            nv.text = nvram
            nv.set("format", "qcow2")
            nv.attrib.pop("template", None)
        else:
            nv.text = None
    drop(new, "title")
    return new


# Snapshots -------------------------------------------------------------

SNAPSHOT_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


def snapshot_name(text):
    """QEMU uses the name in a job ID, which may only have letters,
    digits, dot, dash and underscore. Spaces become dashes."""
    name = SNAPSHOT_NAME_RE.sub("-", (text or "").strip()).strip("-.")
    if not name:
        raise ValueError("Enter a snapshot name with letters or digits.")
    if not name[0].isalpha():
        name = "Snapshot-" + name
    return name


def snapshot_xml(name, description="", disks=None):
    root = ET.Element("domainsnapshot")
    ET.SubElement(root, "name").text = snapshot_name(name)
    if description:
        ET.SubElement(root, "description").text = description
    if disks:
        node = ET.SubElement(root, "disks")
        for target, mode in disks:
            ET.SubElement(node, "disk", name=target, snapshot=mode)
    return to_string(root)


def parse_snapshot(text):
    root = parse(text)
    created = root.findtext("creationTime")
    return {"name": root.findtext("name", ""), "description": root.findtext("description", ""),
            "created": int(created) if created else 0, "state": root.findtext("state", ""),
            "parent": root.findtext("parent/name", "")}


SNAPSHOT_STATES = {"running": "Running", "shutoff": "Powered off", "paused": "Paused",
                   "disk-snapshot": "Disks only", "pmsuspended": "Suspended"}


# Keeping store paths alive --------------------------------------------

def thin_upgrade(root):
    """Machines made before disks gave freed space back: set discard to
    unmap on each disk file the machine writes to that has no discard
    setting yet. Done once (the mark thin-disks), so a disk set back to
    Default in Settings stays so. Returns True when something changed."""
    if mark_get(root, "thin-disks") == "yes":
        return False
    for disk in root.findall("devices/disk"):
        driver = disk.find("driver")
        if (disk.get("device") or "disk") != "disk" or disk.get("type", "file") != "file" or \
                disk.find("readonly") is not None or driver is None or driver.get("discard"):
            continue
        if driver.get("type", "raw") in ("qcow2", "raw"):
            driver.set("discard", "unmap")
    mark(root, thin_disks="yes")
    return True


def refresh_paths(root, find_emulator, find_loader, stale):
    """After an update the QEMU and firmware files move (on NixOS they
    live in the store under a new name). Point the machine at the
    current ones. FIND_EMULATOR(arch) and FIND_LOADER(arch, machine,
    firmware) give the files to use; STALE(path) says a path must be
    renewed (it is gone, or it is a store path that will go). Returns
    True when something changed."""
    changed = False
    arch = get_processor(root)["arch"]
    emulator = root.find("devices/emulator")
    if emulator is not None and emulator.text and stale(emulator.text):
        new = find_emulator(arch)
        if new and new != emulator.text:
            emulator.text = new
            changed = True
    loader = root.find("os/loader")
    template = mark_get(root, "nvram-template")
    nv = root.find("os/nvram")
    if loader is not None and loader.text and (stale(loader.text) or (template and stale(template)) or
                                               (nv is not None and nv.get("template") and stale(nv.get("template")))):
        info = find_loader(arch, get_processor(root)["machine"], get_firmware(root)["firmware"])
        if info and (info["code"] != loader.text or (template and info["vars"] != template)):
            loader.text = info["code"]
            if nv is not None and nv.get("template"):
                nv.set("template", info["vars"])
            if template:
                mark(root, nvram_template=info["vars"])
            changed = True
    for fs in root.findall("devices/filesystem"):
        binary = fs.find("binary")
        if binary is not None and binary.get("path") and stale(binary.get("path")):
            new = find_emulator("virtiofsd")
            if new and new != binary.get("path"):
                binary.set("path", new)
                changed = True
    return changed
