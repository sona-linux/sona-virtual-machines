"""What this computer has: QEMU programs, firmware, USB and PCI devices,
disk image tools, and readers for VMware and OVA machines.

No GTK and no libvirt here. Functions that read files take the folder
to read from, so tests can hand them made-up ones.
"""
import fnmatch
import json
import os
import platform
import re
import shutil
import subprocess
import tarfile
from pathlib import Path
from xml.etree import ElementTree as ET

ARCHES = [("x86_64", "64-bit PC (x86_64)"), ("i686", "32-bit PC (i686)"),
          ("aarch64", "64-bit ARM (aarch64)"), ("armv7l", "32-bit ARM (armv7l)"),
          ("riscv64", "64-bit RISC-V (riscv64)"), ("ppc64le", "POWER, little endian (ppc64le)"),
          ("ppc64", "POWER, big endian (ppc64)"), ("s390x", "IBM Z (s390x)")]
QEMU_BINARY = {"x86_64": "qemu-system-x86_64", "i686": "qemu-system-i386",
               "aarch64": "qemu-system-aarch64", "armv7l": "qemu-system-arm",
               "riscv64": "qemu-system-riscv64", "ppc64le": "qemu-system-ppc64",
               "ppc64": "qemu-system-ppc64", "s390x": "qemu-system-s390x"}
FIRMWARE_ARCH = {"i686": "i386", "armv7l": "arm", "ppc64le": "ppc64"}
MACHINES = {"x86_64": ["q35", "pc"], "i686": ["q35", "pc"], "aarch64": ["virt"],
            "armv7l": ["virt"], "riscv64": ["virt"], "ppc64le": ["pseries"],
            "ppc64": ["pseries"], "s390x": ["s390-ccw-virtio"]}
MACHINE_LABELS = {"q35": "Q35 (modern PC, PCI Express)", "pc": "i440FX (older PC)",
                  "virt": "Generic virtual board (virt)", "pseries": "POWER pSeries",
                  "s390-ccw-virtio": "IBM Z virtio"}
IMAGE_FORMATS = [("qcow2", "QCOW2"), ("raw", "Raw"), ("vmdk", "VMware VMDK"),
                 ("vdi", "VirtualBox VDI"), ("vhdx", "Hyper-V VHDX"), ("vpc", "Virtual PC VHD")]
NATIVE_FORMATS = ("qcow2", "raw")


# Folders ---------------------------------------------------------------

def data_dir():
    base = os.environ.get("XDG_DATA_HOME") or os.path.join(os.path.expanduser("~"), ".local", "share")
    return Path(base) / "sona-virtual-machines"


def disks_dir():
    path = data_dir() / "disks"
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def links_dir():
    path = data_dir() / "links"
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def stable(path):
    """On NixOS, QEMU and the firmware live under /nix/store, in a folder
    whose name changes with every update, and the old one is deleted
    later. libvirt refuses a machine whose QEMU is gone. So machines
    point at a link in Sona's own folder, and refresh_links() points
    the links at the current files each time the program starts.
    Other paths (such as /usr/bin on Arch) stay as they are."""
    if not path or not str(path).startswith("/nix/store/"):
        return path
    link = links_dir() / os.path.basename(path)
    target = os.path.realpath(path)
    try:
        if os.path.realpath(link) == target and os.path.islink(link):
            return str(link)
    except OSError:
        pass
    temporary = link.with_name(link.name + ".new")
    temporary.unlink(missing_ok=True)
    os.symlink(target, temporary)
    os.replace(temporary, link)
    return str(link)


def refresh_links():
    """Point every link at the current QEMU, virtiofsd and firmware.
    Returns the names of links that were changed."""
    changed = []
    try:
        links = [entry for entry in links_dir().iterdir() if entry.is_symlink()]
    except OSError:
        return changed
    firmware = None
    for link in links:
        name = link.name
        if name.startswith("qemu-system-") or name == "qemu-img":
            current = which(name)
        elif name == "virtiofsd":
            current = _raw_virtiofsd()
        else:
            if firmware is None:
                firmware = {}
                for item in read_firmware(firmware_dirs()):
                    for key in ("code", "vars"):
                        if item[key]:
                            firmware.setdefault(os.path.basename(item[key]), item[key])
            current = firmware.get(name)
        if current and os.path.exists(current) and os.path.realpath(current) != os.path.realpath(link):
            stable(current)
            changed.append(name)
    return changed


def downloads_dir():
    path = Path.home() / "Downloads"
    return path if path.is_dir() else Path.home()


# QEMU and helpers ------------------------------------------------------

def which(name):
    return shutil.which(name)


def find_emulator(arch):
    """The qemu-system program for ARCH, or virtiofsd for "virtiofsd"."""
    if arch == "virtiofsd":
        return find_virtiofsd()
    name = QEMU_BINARY.get(arch)
    return stable(which(name)) if name else None


def find_virtiofsd():
    return stable(_raw_virtiofsd())


def _raw_virtiofsd():
    found = which("virtiofsd")
    if found:
        return found
    for path in ("/usr/libexec/virtiofsd", "/usr/lib/virtiofsd", "/usr/lib/qemu/virtiofsd"):
        if os.access(path, os.X_OK):
            return path
    return None


def host_arch():
    machine = platform.machine()
    return {"amd64": "x86_64", "arm64": "aarch64"}.get(machine, machine)


def kvm_possible(arch, dev="/dev/kvm"):
    host = host_arch()
    native = {"x86_64": ("x86_64", "i686"), "aarch64": ("aarch64",),
              "ppc64le": ("ppc64le",), "s390x": ("s390x",)}.get(host, (host,))
    return arch in native and os.access(dev, os.R_OK | os.W_OK)


def available_arches():
    return [(arch, text) for arch, text in ARCHES if find_emulator(arch)]


def machines_from_capabilities(caps_xml, arch):
    """Machine types libvirt knows for ARCH, short aliases first."""
    try:
        root = ET.fromstring(caps_xml)
    except ET.ParseError:
        return []
    names = []
    for guest in root.findall("guest"):
        node = guest.find("arch")
        if node is None or node.get("name") != arch:
            continue
        for machine in node.findall("machine"):
            if machine.text and machine.text not in names:
                names.append(machine.text)
    preferred = [name for name in MACHINES.get(arch, []) if name in names]
    return preferred + sorted(name for name in names if name not in preferred)


# Firmware --------------------------------------------------------------

def firmware_dirs():
    dirs = [d for d in os.environ.get("SONA_VM_FIRMWARE_PATH", "").split(":") if d]
    config = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    dirs += [os.path.join(config, "qemu", "firmware"), "/etc/qemu/firmware", "/usr/share/qemu/firmware"]
    for arch in QEMU_BINARY:
        emulator = which(QEMU_BINARY[arch])
        if emulator:
            share = Path(os.path.realpath(emulator)).parent.parent / "share" / "qemu" / "firmware"
            if str(share) not in dirs:
                dirs.append(str(share))
    return dirs


def read_firmware(dirs):
    """Parse QEMU firmware descriptors (the JSON files of the QEMU
    firmware interface). The first file of a name wins, as in QEMU."""
    seen = set()
    result = []
    for folder in dirs:
        try:
            names = sorted(os.listdir(folder))
        except OSError:
            continue
        for name in names:
            if not name.endswith(".json") or name in seen:
                continue
            seen.add(name)
            try:
                with open(os.path.join(folder, name)) as handle:
                    data = json.load(handle)
            except (OSError, ValueError):
                continue
            mapping = data.get("mapping", {})
            if "uefi" not in data.get("interface-types", []) or mapping.get("device") != "flash":
                continue
            code = mapping.get("executable", {})
            vars_ = mapping.get("nvram-template", {})
            if not code.get("filename"):
                continue
            result.append({"file": name, "code": code["filename"], "format": code.get("format", "raw"),
                           "vars": vars_.get("filename"), "vars_format": vars_.get("format", "raw"),
                           "features": set(data.get("features", [])),
                           "targets": [(t.get("architecture"), t.get("machines", []))
                                       for t in data.get("targets", [])]})
    return result


def _machine_matches(patterns, machine):
    full = {"q35": "pc-q35-99.0", "pc": "pc-i440fx-99.0", "virt": "virt-99.0"}.get(machine, machine)
    return any(fnmatch.fnmatch(full, p) or fnmatch.fnmatch(machine, p) for p in patterns)


def choose_firmware(descriptors, arch, machine, secure, exists=os.path.exists):
    """The best UEFI firmware for ARCH and MACHINE. SECURE asks for Secure
    Boot with Microsoft keys enrolled (what Windows 11 wants)."""
    want = FIRMWARE_ARCH.get(arch, arch)
    best = None
    for item in descriptors:
        if item["format"] != "raw" or not item["vars"] or item["vars_format"] != "raw":
            continue
        if not any(a == want and _machine_matches(m, machine) for a, m in item["targets"]):
            continue
        if not exists(item["code"]) or not exists(item["vars"]):
            continue
        features = item["features"]
        if "amd-sev-snp" in features and "secure-boot" not in features and "enrolled-keys" not in features:
            continue
        if secure:
            if "secure-boot" not in features or "enrolled-keys" not in features:
                continue
            score = 0
        else:
            # No keys: Secure Boot stays off, whatever the build can do.
            if "enrolled-keys" in features:
                continue
            score = ("secure-boot" in features) + ("requires-smm" in features)
        if best is None or score < best[0]:
            best = (score, item)
    if best is None:
        return None
    item = best[1]
    return {"code": item["code"], "vars": item["vars"], "format": item["format"],
            "features": sorted(item["features"]), "arch": want,
            "smm": "requires-smm" in item["features"],
            "secure_boot": "secure-boot" in item["features"] and "enrolled-keys" in item["features"]}


def find_loader(arch, machine, firmware):
    if firmware not in ("uefi", "uefi-secure"):
        return None
    found = choose_firmware(read_firmware(firmware_dirs()), arch, machine, firmware == "uefi-secure")
    if found:
        found = dict(found, code=stable(found["code"]), vars=stable(found["vars"]))
    return found


# Disk images -----------------------------------------------------------

def qemu_img():
    found = which("qemu-img")
    if not found:
        raise OSError("The qemu-img program was not found.")
    return found


def image_info(path):
    result = subprocess.run([qemu_img(), "info", "--output=json", "-U", str(path)],
                            capture_output=True, text=True)
    if result.returncode:
        raise OSError(result.stderr.strip() or f"qemu-img could not read {path}.")
    return json.loads(result.stdout)


def create_image(path, fmt, size_gib):
    subprocess.run([qemu_img(), "create", "-q", "-f", fmt, str(path), f"{int(size_gib)}G"],
                   check=True, capture_output=True, text=True)


def resize_image(path, size_gib, fmt):
    subprocess.run([qemu_img(), "resize", "-q", "-f", fmt, str(path), f"{int(size_gib)}G"],
                   check=True, capture_output=True, text=True)


PROGRESS_RE = re.compile(r"\((\d+(?:\.\d+)?)/100%\)")


def convert_image(source, target, out_format, in_format=None, progress=None, cancelled=None):
    """Copy or convert a disk image. PROGRESS(fraction) is called from the
    copying thread. Returns the qemu-img exit code."""
    command = [qemu_img(), "convert", "-p", "-O", out_format]
    if in_format:
        command += ["-f", in_format]
    command += [str(source), str(target)]
    proc = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1)
    buffer = ""
    while True:
        char = proc.stdout.read(1)
        if not char:
            break
        buffer += char
        if char in "\r\n":
            match = PROGRESS_RE.search(buffer)
            if match and progress:
                progress(float(match.group(1)) / 100)
            buffer = ""
        if cancelled and cancelled():
            proc.terminate()
    proc.wait()
    if proc.returncode and not (cancelled and cancelled()):
        raise OSError(proc.stderr.read().strip() or "Copying the disk failed.")
    return proc.returncode


def firmware_config_dir():
    config = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return Path(config) / "qemu" / "firmware"


def qcow2_template(vars_path):
    """A qcow2 copy of a raw UEFI variables template, made again when the
    raw one changed (after an update)."""
    folder = data_dir() / "firmware"
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    target = folder / (os.path.basename(vars_path) + ".qcow2")
    source = os.path.realpath(vars_path)
    if not target.exists() or target.stat().st_mtime < os.stat(source).st_mtime:
        make_nvram(source, target)
    return str(target)


def firmware_descriptor(loader):
    """libvirt looks up every UEFI machine's firmware in QEMU's firmware
    descriptions, and with a system libvirt installed (on NixOS in
    /run/libvirt/nix-ovmf) it finds the raw template, fills it in, and
    then refuses to start a machine with qcow2 variables. So Sona
    describes its own firmware, with a qcow2 template, in the place
    libvirt reads first for this person (~/.config/qemu/firmware).
    Returns the qcow2 template."""
    template = qcow2_template(loader["vars"])
    data = {"description": "Sona Virtual Machines: " + os.path.basename(loader["code"]) + " with qcow2 variables",
            "interface-types": ["uefi"],
            "mapping": {"device": "flash", "mode": "split",
                        "executable": {"filename": loader["code"], "format": loader.get("format", "raw")},
                        "nvram-template": {"filename": template, "format": "qcow2"}},
            "targets": [{"architecture": loader.get("arch") or "x86_64", "machines": ["*"]}],
            "features": list(loader.get("features") or (["requires-smm"] if loader.get("smm") else [])),
            "tags": []}
    folder = firmware_config_dir()
    folder.mkdir(parents=True, exist_ok=True)
    name = "10-sona-" + os.path.basename(loader["code"]) + "-" + os.path.basename(loader["vars"]) + ".json"
    path = folder / name
    text = json.dumps(data, indent=2) + "\n"
    if not path.exists() or path.read_text() != text:
        part = path.with_name(path.name + ".part")
        part.write_text(text)
        os.replace(part, path)
    return template


def make_nvram(template, target):
    """libvirt cannot turn the raw UEFI variables template into qcow2, and
    snapshots of a running UEFI machine need qcow2. So Sona makes it."""
    Path(target).unlink(missing_ok=True)
    subprocess.run([qemu_img(), "convert", "-q", "-f", "raw", "-O", "qcow2", str(template), str(target)],
                   check=True, capture_output=True, text=True)


# The system libvirt ----------------------------------------------------

def system_reason(text):
    """A plain reason, with the fix, for a system libvirt that cannot be
    opened."""
    low = text.lower()
    if any(word in low for word in ("permission denied", "access denied", "authentication", "not authorized",
                                    "polkit", "authorization")):
        return ("your account may not use the system libvirt. Add it to the libvirtd group with "
                "sudo usermod -aG libvirtd $USER (Sona Manager does this when vmctl is turned on), then log "
                "out and in again.")
    if any(word in low for word in ("no such file", "connection refused", "failed to connect socket")):
        return ("the system libvirt service is not running. Turn on vmctl in Sona Manager, or start it with "
                "sudo systemctl start libvirtd.")
    return text


# Sound -----------------------------------------------------------------

def sound_server(runtime=None):
    """pipewire or pulseaudio when that sound server runs for this
    person (its socket is in XDG_RUNTIME_DIR), else None."""
    runtime = runtime or os.environ.get("XDG_RUNTIME_DIR")
    if not runtime:
        return None
    if os.path.exists(os.path.join(runtime, "pipewire-0")):
        return "pipewire"
    if os.path.exists(os.path.join(runtime, "pulse", "native")):
        return "pulseaudio"
    return None


_AUDIO_DRIVERS = {}


def qemu_audio_drivers(emulator):
    """The audio drivers QEMU was built with (qemu -audiodev help)."""
    if not emulator:
        return set()
    real = os.path.realpath(emulator)
    if real not in _AUDIO_DRIVERS:
        env = {k: v for k, v in os.environ.items() if k not in ("DISPLAY", "WAYLAND_DISPLAY")}
        try:
            out = subprocess.run([real, "-audiodev", "help"], capture_output=True, text=True, timeout=20,
                                 env=env).stdout
        except (OSError, subprocess.SubprocessError):
            out = ""
        names = out.split(":", 1)[1].split() if ":" in out else []
        _AUDIO_DRIVERS[real] = set(names)
    return _AUDIO_DRIVERS[real]


# The Windows drivers disc ---------------------------------------------

VIRTIO_WIN_URL = ("https://fedorapeople.org/groups/virt/virtio-win/direct-downloads/"
                  "stable-virtio/virtio-win.iso")


def virtio_win_url():
    return os.environ.get("SONA_VM_VIRTIO_WIN_URL") or VIRTIO_WIN_URL


def virtio_win_path():
    return data_dir() / "virtio-win.iso"


def iso_label(path):
    """The volume name of an ISO 9660 disc, or None if PATH is not one."""
    try:
        with open(path, "rb") as handle:
            handle.seek(16 * 2048)
            block = handle.read(2048)
    except OSError:
        return None
    if len(block) < 72 or block[1:6] != b"CD001":
        return None
    return block[40:72].decode("ascii", "replace").strip()


def is_virtio_win(path):
    label = iso_label(path)
    return label is not None and label.lower().startswith("virtio-win")


def drivers_disc():
    """The downloaded Windows drivers disc, or None."""
    path = virtio_win_path()
    return str(path) if path.is_file() and is_virtio_win(path) else None


def download(url, target, progress=None, cancelled=None, check=None):
    """Download URL to TARGET through TARGET.part, going on from a part
    left by an earlier try when the server allows it. Only a whole file
    that passes CHECK(path) gets the real name; a file that fails is
    deleted. Never leaves a half file under the real name."""
    import urllib.request
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    part = target.with_name(target.name + ".part")
    have = part.stat().st_size if part.exists() else 0
    request = urllib.request.Request(url, headers={"User-Agent": "sona-virtual-machines"})
    if have and url.startswith(("http://", "https://")):
        request.add_header("Range", f"bytes={have}-")
    with urllib.request.urlopen(request, timeout=60) as response:
        status = getattr(response, "status", None)
        if have and status != 206:
            have = 0
        length = response.headers.get("Content-Length")
        total = int(length) + have if length and length.isdigit() else None
        done = have
        with open(part, "ab" if have else "wb") as out:
            while True:
                if cancelled and cancelled():
                    raise InterruptedError("Stopped. The part already downloaded is kept for the next try.")
                chunk = response.read(1 << 20)
                if not chunk:
                    break
                out.write(chunk)
                done += len(chunk)
                if progress:
                    progress(done / total if total else None)
    if total and done < total:
        raise OSError("The download stopped before the end. Try again; it goes on where it stopped.")
    if check and not check(part):
        part.unlink(missing_ok=True)
        raise OSError("The downloaded file is not the expected disc, so it was deleted.")
    os.replace(part, target)
    return str(target)


# Host devices ----------------------------------------------------------

def _read(path):
    try:
        with open(path) as handle:
            return handle.read().strip()
    except OSError:
        return ""


def read_ids(path):
    """Vendor and device names from a usb.ids or pci.ids file."""
    vendors, devices = {}, {}
    try:
        handle = open(path, encoding="utf-8", errors="replace")
    except OSError:
        return vendors, devices
    vendor = None
    with handle:
        for line in handle:
            if line.startswith("C ") or line.startswith("# List of known device classes"):
                break
            if not line.strip() or line.startswith("#"):
                continue
            if not line.startswith("\t"):
                vendor, _, name = line.strip().partition("  ")
                vendors[vendor.lower()] = name.strip()
            elif not line.startswith("\t\t") and vendor:
                device, _, name = line.strip().partition("  ")
                devices[(vendor.lower(), device.lower())] = name.strip()
    return vendors, devices


def ids_file(name):
    for folder in [os.environ.get("SONA_VM_HWDATA", ""), "/usr/share/hwdata", "/usr/share/misc",
                   "/usr/share"]:
        if folder and os.path.exists(os.path.join(folder, name)):
            return os.path.join(folder, name)
    return ""


def usb_devices(sysfs="/sys", ids=None):
    """USB devices plugged into this computer, without hubs."""
    vendors, names = read_ids(ids if ids is not None else ids_file("usb.ids"))
    result = []
    base = Path(sysfs) / "bus" / "usb" / "devices"
    try:
        entries = sorted(base.iterdir())
    except OSError:
        return result
    for entry in entries:
        vendor = _read(entry / "idVendor").lower()
        product = _read(entry / "idProduct").lower()
        if not vendor or _read(entry / "bDeviceClass") == "09":
            continue
        maker = _read(entry / "manufacturer") or vendors.get(vendor, "")
        name = _read(entry / "product") or names.get((vendor, product), "")
        text = " ".join(part for part in (maker, name) if part) or "Unknown USB device"
        result.append({"vendor": vendor, "product": product, "name": text,
                       "bus": _read(entry / "busnum"), "device": _read(entry / "devnum")})
    return result


def usb_access(hostdevs, devices=None, access=os.access):
    """For passed through USB devices ([("0xvvvv", "0xpppp")]): which are
    not plugged in ("vvvv:pppp"), and which this person may not open
    ((name, "vvvv:pppp", /dev/bus/usb path)). QEMU in the session runs as
    this person, so a device it cannot open stops the machine starting."""
    devices = usb_devices() if devices is None else devices
    missing, denied = [], []
    for vendor, product in hostdevs:
        vendor, product = vendor.lower().replace("0x", ""), product.lower().replace("0x", "")
        found = [d for d in devices if d["vendor"] == vendor and d["product"] == product]
        if not found:
            missing.append(f"{vendor}:{product}")
            continue
        for dev in found:
            try:
                path = f"/dev/bus/usb/{int(dev['bus']):03d}/{int(dev['device']):03d}"
            except (TypeError, ValueError):
                continue
            if not access(path, os.R_OK | os.W_OK):
                denied.append((dev["name"], f"{vendor}:{product}", path))
    return {"missing": missing, "denied": denied}


def usb_denied_text(denied):
    names = ", ".join(f"{name} ({path})" for name, _ident, path in denied)
    rules = "\n".join(f'SUBSYSTEM=="usb", ATTR{{idVendor}}=="{ident.split(":")[0]}", '
                      f'ATTR{{idProduct}}=="{ident.split(":")[1]}", TAG+="uaccess"'
                      for _name, ident, _path in denied)
    return (f"The machine was not started: this computer does not let you open {names}, which is passed "
            "through to it. Take it out in Settings, USB, or send it from the screen window instead "
            "(USB devices). To pass it through, an administrator adds a udev rule like this, then plugs "
            f"the device in again:\n{rules}")


PCI_CLASSES = {"01": "Storage", "02": "Network", "03": "Display", "04": "Multimedia",
               "06": "Bridge", "07": "Communication", "08": "System", "0c": "Serial bus",
               "0d": "Wireless", "12": "Processing accelerator"}


def pci_devices(sysfs="/sys", ids=None):
    vendors, names = read_ids(ids if ids is not None else ids_file("pci.ids"))
    result = []
    base = Path(sysfs) / "bus" / "pci" / "devices"
    try:
        entries = sorted(base.iterdir())
    except OSError:
        return result
    for entry in entries:
        vendor = _read(entry / "vendor").lower().replace("0x", "")
        device = _read(entry / "device").lower().replace("0x", "")
        cls = _read(entry / "class").lower().replace("0x", "")
        if cls.startswith("06"):
            continue
        group = ""
        link = entry / "iommu_group"
        if link.exists():
            group = os.path.basename(os.path.realpath(link))
        driver = os.path.basename(os.path.realpath(entry / "driver")) if (entry / "driver").exists() else ""
        kind = PCI_CLASSES.get(cls[:2], "Device")
        name = " ".join(part for part in (vendors.get(vendor, vendor), names.get((vendor, device), device)) if part)
        result.append({"address": entry.name, "name": f"{kind}: {name}", "group": group, "driver": driver})
    return result


def iommu_enabled(sysfs="/sys"):
    try:
        with os.scandir(os.path.join(sysfs, "kernel", "iommu_groups")) as entries:
            return any(entries)
    except OSError:
        return False


# VMware and OVA machines -----------------------------------------------

def parse_vmx(text):
    """A .vmx file is lines of key = "value"."""
    values = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] == '"':
            value = value[1:-1]
        values[key.strip().lower()] = value
    return values


def _true(value):
    return str(value).strip().lower() in ("true", "1", "yes")


def vmx_machine(values, folder):
    """Turn .vmx settings into what the new machine dialog needs:
    name, memory, vcpus, firmware, os, disks [(path, bus)], isos,
    net_model, sound."""
    folder = Path(folder)
    guest = values.get("guestos", "").lower()
    if "windows11" in guest or "windows2019srvnext" in guest or "windows2022" in guest:
        os_type = "windows11"
    elif guest.startswith("win") or "windows" in guest:
        os_type = "windows"
    elif any(word in guest for word in ("linux", "ubuntu", "debian", "fedora", "rhel", "centos",
                                         "suse", "mint", "arch", "other5", "other6", "other4", "other3")):
        os_type = "linux"
    else:
        os_type = "other"
    vcpus = int(values.get("numvcpus", "1") or 1)
    memory = int(values.get("memsize", "1024") or 1024)
    firmware = "uefi" if values.get("firmware", "").lower() == "efi" else "bios"
    if firmware == "uefi" and _true(values.get("uefi.secureboot.enabled", "false")):
        firmware = "uefi-secure"
    disks, isos = [], []
    controllers = re.compile(r"^(scsi|sata|ide|nvme)(\d+):(\d+)\.present$")
    for key in sorted(values):
        match = controllers.match(key)
        if not match or not _true(values[key]):
            continue
        prefix = key[: -len(".present")]
        kind, filename = values.get(prefix + ".devicetype", "").lower(), values.get(prefix + ".filename", "")
        bus = {"scsi": "scsi", "sata": "sata", "ide": "sata", "nvme": "nvme"}[match.group(1)]
        if "cdrom" in kind:
            path = (folder / filename) if filename and not os.path.isabs(filename) else Path(filename)
            if filename and kind == "cdrom-image" and path.is_file():
                isos.append(str(path))
            continue
        if filename.lower().endswith(".vmdk"):
            path = folder / filename if not os.path.isabs(filename) else Path(filename)
            disks.append((str(path), bus))
    net_model = None
    if _true(values.get("ethernet0.present", "false")):
        net_model = {"vmxnet3": "virtio", "e1000e": "e1000e", "e1000": "e1000"}.get(
            values.get("ethernet0.virtualdev", "").lower(), "e1000e")
    sound = "ich9" if _true(values.get("sound.present", "false")) else "none"
    if os_type == "linux" and net_model:
        net_model = "virtio"
    tpm = _true(values.get("vtpm.present", "false"))
    return {"name": values.get("displayname") or folder.name, "memory": memory, "vcpus": max(1, vcpus),
            "firmware": firmware, "os": os_type, "disks": disks, "isos": isos,
            "net_model": net_model, "network": net_model is not None, "sound": sound, "tpm": tpm}


OVF = "{http://schemas.dmtf.org/ovf/envelope/1}"
RASD = "{http://schemas.dmtf.org/wbem/wscim/1/cim-schema/2/CIM_ResourceAllocationSettingData}"


def parse_ovf(text):
    """Name, processors, memory and disk files of an OVF description."""
    root = ET.fromstring(text)
    files = {}
    for ref in root.iter(OVF + "File"):
        files[ref.get(OVF + "id")] = ref.get(OVF + "href")
    disks = []
    for disk in root.iter(OVF + "Disk"):
        href = files.get(disk.get(OVF + "fileRef"))
        if href:
            disks.append(href)
    system = next(root.iter(OVF + "VirtualSystem"), None)
    name = system.get(OVF + "id") if system is not None else "Imported machine"
    if system is not None:
        name = system.findtext(OVF + "Name") or name
    vcpus, memory, firmware = 1, 1024, "bios"
    for item in root.iter():
        if not item.tag.endswith("}Item"):
            continue
        kind = item.findtext(RASD + "ResourceType")
        quantity = item.findtext(RASD + "VirtualQuantity")
        if kind == "3" and quantity:
            vcpus = int(quantity)
        elif kind == "4" and quantity:
            units = (item.findtext(RASD + "AllocationUnits") or "byte * 2^20").replace(" ", "")
            factor = {"byte*2^20": 1, "MB": 1, "byte*2^30": 1024, "GB": 1024}.get(units, 1)
            memory = int(quantity) * factor
    for config in root.iter():
        if config.tag.endswith("}Config") and config.get("{http://www.vmware.com/schema/ovf}key") == "firmware":
            if config.get("{http://www.vmware.com/schema/ovf}value") == "efi":
                firmware = "uefi"
    return {"name": name, "vcpus": vcpus, "memory": memory, "firmware": firmware, "disk_files": disks}


def open_ova(path, folder):
    """Unpack the OVF description and the disk files of an OVA into
    FOLDER (only plain files, never paths that leave FOLDER)."""
    folder = Path(folder)
    with tarfile.open(path) as archive:
        members = [m for m in archive.getmembers() if m.isfile()]
        ovf = next((m for m in members if m.name.lower().endswith(".ovf")), None)
        if ovf is None:
            raise ValueError("This OVA file has no OVF description in it.")
        info = parse_ovf(archive.extractfile(ovf).read().decode("utf-8", "replace"))
        disks = []
        for name in info["disk_files"]:
            member = next((m for m in members if os.path.basename(m.name) == os.path.basename(name)), None)
            if member is None:
                raise ValueError(f"The disk {name} is missing from the OVA file.")
            target = folder / os.path.basename(member.name)
            with archive.extractfile(member) as source, open(target, "wb") as out:
                shutil.copyfileobj(source, out, 1 << 20)
            disks.append(str(target))
    info["disks"] = [(disk, "sata") for disk in disks]
    return info
