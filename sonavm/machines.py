"""Machine operations through libvirt, without GTK.

Long copying work (clone, import, export) is split in three: a plan in
the main thread, the copying (plain qemu-img, safe in a thread) and a
finish step in the main thread that talks to libvirt again.
"""
import os
import shutil
import time
import uuid as uuidlib
from pathlib import Path

import libvirt

from . import host
from . import machinexml as mx

URI = os.environ.get("SONA_VM_URI", "qemu:///session")
# The system libvirt, where vmctl keeps its machines. "none" turns it off;
# tests point it at a stand-in.
SYSTEM_URI = os.environ.get("SONA_VM_SYSTEM_URI", "qemu:///system")
VMCTL_STORE = os.environ.get("SONA_VM_VMCTL_STORE", "/var/lib/libvirt/images/vmctl")
VMCTL_NETWORK = "vmctl"
SYSTEM_POOL = "sona-virtual-machines"
SYSTEM_POOL_DIR = os.environ.get("SONA_VM_SYSTEM_POOL_DIR", "/var/lib/libvirt/images/sona-virtual-machines")

STATE_NAMES = {libvirt.VIR_DOMAIN_RUNNING: "Running", libvirt.VIR_DOMAIN_SHUTOFF: "Powered off",
               libvirt.VIR_DOMAIN_PAUSED: "Paused", libvirt.VIR_DOMAIN_SHUTDOWN: "Shutting down",
               libvirt.VIR_DOMAIN_CRASHED: "Crashed", libvirt.VIR_DOMAIN_PMSUSPENDED: "Suspended",
               libvirt.VIR_DOMAIN_BLOCKED: "Running", libvirt.VIR_DOMAIN_NOSTATE: "Busy"}

# Linux input key codes for Send key.
KEYS = {"ctrl": 29, "alt": 56, "shift": 42, "super": 125, "delete": 111, "backspace": 14,
        "print": 99, "sysrq": 99, "tab": 15, "esc": 1, "enter": 28, "space": 57,
        **{f"f{n}": code for n, code in zip(range(1, 11), range(59, 69))}, "f11": 87, "f12": 88}
SEND_KEYS = [("Control+Alt+Delete", ["ctrl", "alt", "delete"]),
             ("Control+Alt+Backspace", ["ctrl", "alt", "backspace"]),
             *[(f"Control+Alt+F{n}", ["ctrl", "alt", f"f{n}"]) for n in range(1, 13)],
             ("Print Screen", ["print"]), ("Alt+Print Screen", ["alt", "print"]),
             ("Alt+Tab", ["alt", "tab"]), ("Alt+F4", ["alt", "f4"]), ("Super (Windows key)", ["super"]),
             ("Escape", ["esc"])]


def open_connection():
    libvirt.registerErrorHandler(lambda *_: None, None)
    return libvirt.open(URI)


def is_session(conn):
    try:
        return conn.getURI() == URI or conn.getURI().startswith("qemu:///session")
    except libvirt.libvirtError:
        return False


# The system libvirt and vmctl -------------------------------------------

def open_system():
    """(connection, None), or (None, a plain reason and how to fix it).
    Never asks for a password itself; polkit may ask through the
    desktop's own password window."""
    if SYSTEM_URI in ("", "none"):
        return None, "turned off (SONA_VM_SYSTEM_URI=none)."

    def refuse(credentials, _):
        return -1
    auth = [[libvirt.VIR_CRED_AUTHNAME, libvirt.VIR_CRED_PASSPHRASE], refuse, None]
    try:
        return libvirt.openAuth(SYSTEM_URI, auth, 0), None
    except libvirt.libvirtError as exc:
        return None, system_reason(str(exc))


def system_reason(text):
    return host.system_reason(text)


SYSTEM_SOCKETS = ("/run/libvirt/libvirt-sock", "/run/libvirt/virtqemud-sock")


def system_absent(sockets=SYSTEM_SOCKETS):
    """True when there is nothing of the system libvirt to show or to
    explain: it is turned off, or this computer has neither the system
    libvirt service nor vmctl. Then the window says nothing about it."""
    if SYSTEM_URI in ("", "none"):
        return True
    if SYSTEM_URI != "qemu:///system" or shutil.which("vmctl"):
        return False
    return not any(os.path.exists(path) for path in sockets)


def is_vmctl(root):
    return mx.is_vmctl(root, VMCTL_STORE, VMCTL_NETWORK)


def system_machines(conn):
    """[(domain, "vmctl" or "sona")]: vmctl's machines and Sona's own in
    the system libvirt, none of the others."""
    result = []
    for domain in conn.listAllDomains():
        try:
            root = inactive_xml(domain)
        except libvirt.libvirtError:
            continue
        if is_vmctl(root):
            result.append((domain, "vmctl"))
        elif mx.is_managed(root):
            result.append((domain, "sona"))
    return result


def kind_of(domain):
    """"session" for this person's own machines, "vmctl" or "system" for
    machines in the system libvirt."""
    try:
        conn = domain.connect()
        if is_session(conn):
            return "session"
        return "vmctl" if is_vmctl(inactive_xml(domain)) else "system"
    except libvirt.libvirtError:
        return "session"


def system_disc(conn, path, progress=None, cancelled=None):
    """QEMU of the system libvirt runs as its own user and cannot read
    files in a home folder. So a disc for a system machine is copied
    through libvirt into a storage pool of Sona's (or vmctl's own
    drivers disc is used). Returns the path QEMU can read."""
    name = os.path.basename(path)
    if host.is_virtio_win(path):
        theirs = os.path.join(VMCTL_STORE, "isos", "virtio-win.iso")
        if os.access(theirs, os.R_OK) and host.is_virtio_win(theirs):
            return theirs
    try:
        pool = conn.storagePoolLookupByName(SYSTEM_POOL)
    except libvirt.libvirtError:
        xml = (f"<pool type='dir'><name>{SYSTEM_POOL}</name><target><path>{SYSTEM_POOL_DIR}</path>"
               "</target></pool>")
        pool = conn.storagePoolDefineXML(xml, 0)
        pool.build(0)
        pool.setAutostart(1)
    if not pool.isActive():
        pool.create(0)
    size = os.path.getsize(path)
    try:
        vol = pool.storageVolLookupByName(name)
        if vol.info()[1] == size:
            return vol.path()
        vol.delete(0)
    except libvirt.libvirtError:
        pass
    vol = pool.createXML(f"<volume><name>{name}</name><capacity unit='bytes'>{size}</capacity>"
                         "<target><format type='raw'/></target></volume>", 0)
    stream = conn.newStream(0)
    vol.upload(stream, 0, size, 0)
    sent = 0
    try:
        with open(path, "rb") as handle:
            while True:
                if cancelled and cancelled():
                    raise InterruptedError("Stopped.")
                chunk = handle.read(1 << 20)
                if not chunk:
                    break
                while chunk:
                    done = stream.send(chunk)
                    chunk = chunk[done:]
                    sent += done
                if progress:
                    progress(sent / size if size else None)
        stream.finish()
    except BaseException:
        try:
            stream.abort()
        finally:
            vol.delete(0)
        raise
    return vol.path()


def inactive_xml(domain):
    return mx.parse(domain.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE))


def live_xml(domain):
    return mx.parse(domain.XMLDesc(0))


def managed(conn):
    result = []
    for domain in conn.listAllDomains():
        try:
            if mx.is_managed(inactive_xml(domain)):
                result.append(domain)
        except libvirt.libvirtError:
            continue
    return result


def state(domain):
    code = domain.state()[0]
    if code == libvirt.VIR_DOMAIN_SHUTOFF and domain.hasManagedSaveImage(0):
        return "Saved"
    return STATE_NAMES.get(code, "Busy")


def define(conn, root):
    return conn.defineXMLFlags(mx.to_string(root), libvirt.VIR_DOMAIN_DEFINE_VALIDATE)


def name_taken(conn, name):
    try:
        conn.lookupByName(name)
        return True
    except libvirt.libvirtError:
        return False


def nvram_path(identifier):
    return str(host.disks_dir() / f"{identifier}_VARS.qcow2")


def firmware_for(arch, machine, firmware):
    """The loader for FIRMWARE, or a plain error when there is none."""
    if firmware == "bios":
        return None
    loader = host.find_loader(arch, machine, firmware)
    if loader is None:
        what = "UEFI with Secure Boot" if firmware == "uefi-secure" else "UEFI"
        raise ValueError(f"No {what} firmware was found for {arch} with the {machine} machine type.")
    loader["template"] = host.firmware_descriptor(loader)
    return loader


def ensure_firmware(root):
    """A Sona UEFI machine keeps its variables in qcow2. Make sure libvirt
    finds Sona's own description of the firmware and a qcow2 template
    (see host.firmware_descriptor). Returns True if ROOT changed."""
    nvram = root.find("os/nvram")
    loader_node = root.find("os/loader")
    if nvram is None or loader_node is None or nvram.get("format") != "qcow2":
        return False
    proc = mx.get_processor(root)
    loader = host.find_loader(proc["arch"], proc["machine"], mx.get_firmware(root)["firmware"])
    if loader is None:
        return False
    template = host.firmware_descriptor(loader)
    wanted = {"template": template, "templateFormat": "qcow2"}
    changed = loader_node.text != loader["code"] or any(nvram.get(k) != v for k, v in wanted.items())
    loader_node.text = loader["code"]
    for key, value in wanted.items():
        nvram.set(key, value)
    if mx.mark_get(root, "nvram-template") != loader["vars"]:
        mx.mark(root, nvram_template=loader["vars"])
        changed = True
    return changed


def needs_uefi(arch):
    return arch in ("aarch64", "armv7l")


# Sound -----------------------------------------------------------------

def local_audio(arch="x86_64"):
    """(backend, runtime folder) for sound straight to this computer's
    sound server, or None when there is no server QEMU can use."""
    server = host.sound_server()
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    if not server or not runtime:
        return None
    drivers = host.qemu_audio_drivers(host.find_emulator(arch))
    if server == "pipewire" and "pipewire" in drivers:
        return "pipewire", runtime
    if "pa" in drivers and os.path.exists(os.path.join(runtime, "pulse", "native")):
        return "pulseaudio", runtime
    return None


# New machines ----------------------------------------------------------

def create_machine(conn, spec):
    """SPEC as for machinexml.new_machine, plus size (GiB of a new empty
    disk) and arch. Makes the disk and the UEFI variables, then defines."""
    name = mx.valid_name(spec["name"])
    if name_taken(conn, name):
        raise ValueError(f"There is already a machine named {name}.")
    spec = dict(spec, name=name)
    arch = spec.get("arch", "x86_64")
    spec.setdefault("machine", mx.default_machine(arch))
    spec["uuid"] = spec.get("uuid") or str(uuidlib.uuid4())
    emulator = host.find_emulator(arch)
    if not emulator:
        raise ValueError(f"QEMU for {arch} is not installed.")
    spec["emulator"] = emulator
    spec["virt_type"] = "kvm" if host.kvm_possible(arch) else "qemu"
    if "sound_output" not in spec:
        local = local_audio(arch)
        if local:
            spec.update(sound_output="local", sound_backend=local[0], audio_runtime_dir=local[1])
    if needs_uefi(arch) and spec.get("firmware", "bios") == "bios":
        spec["firmware"] = "uefi"
    for iso in spec.get("isos") or ([spec["iso"]] if spec.get("iso") else []):
        if iso and not Path(iso).is_file():
            raise ValueError(f"The file {iso} could not be found.")
    made = []
    try:
        loader = firmware_for(arch, spec["machine"], spec.get("firmware", "bios"))
        if loader:
            spec["loader"] = loader
            spec["nvram"] = nvram_path(spec["uuid"])
            host.make_nvram(loader["vars"], spec["nvram"])
            made.append(spec["nvram"])
        if spec.get("size") and not spec.get("disk") and not spec.get("disks"):
            disk = host.disks_dir() / (spec["uuid"] + ".qcow2")
            host.create_image(disk, "qcow2", spec["size"])
            made.append(str(disk))
            spec["disk"] = str(disk)
            spec["disk_format"] = "qcow2"
        made += spec.pop("made", [])
        setup_disc = None
        if spec.get("unattend"):
            setup_disc = make_setup_disc(spec)
            made.append(setup_disc)
        root = mx.new_machine(spec)
        if setup_disc:
            mx.mark(root, unattended="pending", setup_disc=setup_disc)
        return define(conn, root)
    except Exception:
        for path in made:
            Path(path).unlink(missing_ok=True)
        raise


def make_setup_disc(spec):
    """Windows by itself: write the answer file and the first sign-in
    script onto a small disc, add it as the last drive, and give the
    machine VirtIO disk and network when the drivers disc is there
    (Windows Setup loads those drivers from it by itself)."""
    from . import unattend
    isos = [iso for iso in spec.get("isos") or ([spec["iso"]] if spec.get("iso") else []) if iso]
    drivers = any(host.is_virtio_win(iso) for iso in isos)
    opts = dict(spec["unattend"], version="11" if spec.get("os") == "windows11" else "10",
                uefi=spec.get("firmware", "bios") != "bios", drivers=drivers, computer=spec["name"],
                timezone=unattend.windows_timezone(unattend.host_timezone()))
    answer = unattend.answer_file(opts)
    disc = unattend.build_disc(host.disks_dir() / f"{spec['uuid']}-setup.iso", answer)
    spec["isos"] = isos + [disc]
    if drivers:
        spec["disk_bus"] = spec.get("disk_bus") or "virtio"
        spec["net_model"] = spec.get("net_model") or "virtio"
    spec.pop("unattend")
    return disc


def press_boot_key(domain):
    """The Windows disc asks to press a key to start from it; Enter."""
    if domain.isActive():
        send_keys(domain, ["enter"])
        return True
    return False


# Starting and keeping paths right -------------------------------------

def stale(path):
    return not os.path.exists(path) or path.startswith("/nix/store/")


def refresh_paths(conn, domain):
    root = inactive_xml(domain)
    changed = mx.refresh_paths(root, host.find_emulator, host.find_loader, stale)
    changed = mx.usb_upgrade(root) or changed
    changed = mx.thin_upgrade(root) or changed
    if ensure_firmware(root) or changed:
        domain = define(conn, root)
    return domain


def config_dir():
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return Path(base) / "libvirt" / "qemu"


def keep_paths_alive(conn):
    """At start: renew the links, point every Sona machine at them, and
    define again any Sona machine libvirt could not load because its
    QEMU was gone (its file is still in libvirt's folder). Returns the
    names of machines brought back."""
    host.refresh_links()
    known = set()
    for domain in conn.listAllDomains():
        known.add(domain.UUIDString())
        try:
            if mx.is_managed(inactive_xml(domain)):
                refresh_paths(conn, domain)
        except (libvirt.libvirtError, OSError):
            continue
    back = []
    try:
        files = sorted(config_dir().glob("*.xml"))
    except OSError:
        files = []
    for path in files:
        try:
            root = mx.parse(path.read_text())
        except (OSError, mx.ET.ParseError):
            continue
        if root.tag != "domain" or not mx.is_managed(root) or root.findtext("uuid") in known:
            continue
        mx.refresh_paths(root, host.find_emulator, host.find_loader, stale)
        ensure_firmware(root)
        try:
            define(conn, root)
            back.append(root.findtext("name"))
        except libvirt.libvirtError:
            continue
    return back


def start(conn, domain, paused=False):
    """Start or restore a machine. Before that, point it at the current
    QEMU and firmware, and make fresh UEFI variables if the firmware was
    changed in the settings."""
    if domain.isActive():
        return domain
    root = inactive_xml(domain)
    # Only Sona's own machines in this person's session get Sona's links;
    # system QEMU cannot read a home folder.
    if mx.is_managed(root) and is_session(conn):
        domain = refresh_paths(conn, domain)
        root = inactive_xml(domain)
    # QEMU in the session runs as this person: a passed through USB device
    # they may not open stops the start with a word that says nothing.
    # Say which one and why first. One that is not plugged in is optional.
    if is_session(conn):
        hostdevs = mx.get_usb(root)["hostdevs"]
        if hostdevs:
            denied = host.usb_access(hostdevs)["denied"]
            if denied:
                raise ValueError(host.usb_denied_text(denied))
    flags = libvirt.VIR_DOMAIN_START_PAUSED if paused else 0
    if mx.mark_get(root, "reset-nvram") == "yes":
        reset_nvram(conn, domain, root)
    domain.createWithFlags(flags)
    return domain


def started_text(domain, saved=False):
    """"NAME started", and which passed through USB devices it started
    without because they are not plugged in."""
    text = f"{domain.name()} " + ("restored" if saved else "started")
    try:
        hostdevs = mx.get_usb(inactive_xml(domain))["hostdevs"]
    except libvirt.libvirtError:
        return text
    missing = host.usb_access(hostdevs, access=lambda *_: True)["missing"] if hostdevs else []
    if missing:
        text += (". Not plugged in, so not passed to it: USB device " + ", ".join(missing) +
                 ". Plug it in and restart the machine, or send it from the screen window.")
    return text


def reset_nvram(conn, domain, root=None):
    root = root if root is not None else inactive_xml(domain)
    template = mx.mark_get(root, "nvram-template")
    nvram = root.find("os/nvram")
    if template and nvram is not None and nvram.text and nvram.get("format") == "qcow2":
        host.make_nvram(template, nvram.text)
    mx.mark(root, reset_nvram=None)
    return define(conn, root)


def apply_firmware(root, firmware, running):
    """Settings window: write firmware FIRMWARE into ROOT. Returns True if
    the UEFI variables must be made again."""
    proc = mx.get_processor(root)
    loader = firmware_for(proc["arch"], proc["machine"], firmware)
    nvram = None
    if loader:
        old = root.find("os/nvram")
        nvram = old.text if old is not None and old.text and old.get("format") == "qcow2" else \
            nvram_path(root.findtext("uuid"))
    changed = mx.set_firmware(root, firmware, loader, nvram)
    if loader and (changed or not os.path.exists(nvram)):
        if running:
            mx.mark(root, reset_nvram="yes")
        else:
            host.make_nvram(loader["vars"], nvram)
    return changed


# Powering --------------------------------------------------------------

def send_keys(domain, names):
    codes = [KEYS[name] for name in names]
    domain.sendKey(libvirt.VIR_KEYCODE_SET_LINUX, 100, codes, len(codes), 0)


# Deleting, cloning, renaming ------------------------------------------

def files_of(root):
    files = mx.disk_paths(root)
    nvram = root.find("os/nvram")
    if nvram is not None and nvram.text:
        files.append(nvram.text)
    return files


def used_elsewhere(conn, domain, path):
    for other in conn.listAllDomains():
        if other.UUIDString() == domain.UUIDString():
            continue
        try:
            if path in [d["path"] for d in mx.list_disks(inactive_xml(other))]:
                return True
        except libvirt.libvirtError:
            continue
    return False


def vmctl_refusal(domain, what):
    """A plain refusal for things vmctl must do itself, or None."""
    if kind_of(domain) != "vmctl":
        return None
    name = domain.name()
    commands = {"delete": f"sudo vmctl delete {name}", "rename": "vmctl, which knows the machine by its name",
                "clone": "vmctl", "export": f"vmctl (its disks are in {VMCTL_STORE}, readable only by root)"}
    return (f"vmctl manages {name}, so {what} it with {commands.get(what, 'vmctl')}. "
            "Sona Virtual Machines can start it, show it and change its other settings.")


def delete_machine(conn, domain, delete_disks):
    """Returns the files that were kept because another machine uses them."""
    refusal = vmctl_refusal(domain, "delete")
    if refusal:
        raise ValueError(refusal)
    if domain.isActive():
        raise ValueError("Shut the machine down or force it off before deleting it.")
    root = inactive_xml(domain)
    files = files_of(root)
    disks = set(mx.disk_paths(root))
    setup = mx.mark_get(root, "setup-disc")
    if setup and not any(setup in [d["path"] for d in mx.list_disks(inactive_xml(other), "cdrom")]
                         for other in conn.listAllDomains() if other.UUIDString() != domain.UUIDString()):
        files.append(setup)
    kept = [path for path in files if path in disks and used_elsewhere(conn, domain, path)]
    flags = (libvirt.VIR_DOMAIN_UNDEFINE_MANAGED_SAVE | libvirt.VIR_DOMAIN_UNDEFINE_SNAPSHOTS_METADATA |
             libvirt.VIR_DOMAIN_UNDEFINE_NVRAM | libvirt.VIR_DOMAIN_UNDEFINE_CHECKPOINTS_METADATA |
             libvirt.VIR_DOMAIN_UNDEFINE_TPM)
    domain.undefineFlags(flags)
    for path in files:
        if path in kept:
            continue
        if path in disks and not delete_disks:
            continue
        Path(path).unlink(missing_ok=True)
    return kept


def plan_clone(conn, domain, name):
    refusal = vmctl_refusal(domain, "clone")
    if refusal:
        raise ValueError(refusal)
    if domain.isActive():
        raise ValueError("Shut the machine down before cloning it.")
    name = mx.valid_name(name)
    if name_taken(conn, name):
        raise ValueError(f"There is already a machine named {name}.")
    root = inactive_xml(domain)
    identifier = str(uuidlib.uuid4())
    copies = []
    for index, path in enumerate(mx.disk_paths(root)):
        copies.append((path, str(host.disks_dir() / f"{identifier}-{index}.qcow2"), "qcow2"))
    nvram = root.find("os/nvram")
    nvram_copy = nvram_format = None
    if nvram is not None and nvram.text and os.path.exists(nvram.text):
        nvram_format = "qcow2" if nvram.get("format") == "qcow2" else "raw"
        nvram_copy = nvram_path(identifier) if nvram_format == "qcow2" else \
            str(host.disks_dir() / f"{identifier}_VARS.fd")
        copies.append((nvram.text, nvram_copy, nvram_format))
    return {"root": root, "name": name, "uuid": identifier, "copies": copies, "nvram": nvram_copy,
            "nvram_format": nvram_format}


def copy_files(copies, progress, cancelled):
    """Copy every (source, target) disk with qemu-img into qcow2. The
    copy has no backing file and no snapshots."""
    sizes = []
    for source, _, _ in copies:
        try:
            sizes.append(max(1, os.path.getsize(source)))
        except OSError:
            sizes.append(1)
    total = sum(sizes) or 1
    done = 0
    for (source, target, fmt), size in zip(copies, sizes):
        def part(fraction, base=done, size=size):
            progress((base + fraction * size) / total)
        host.convert_image(source, target, fmt, progress=part, cancelled=cancelled)
        if cancelled():
            raise InterruptedError("Stopped.")
        done += size
    progress(1.0)


def finish_clone(conn, plan):
    disk_map = {source: target for source, target, _ in plan["copies"] if target != plan["nvram"]}
    new = mx.clone_xml(plan["root"], plan["name"], disk_map, plan["nvram"])
    new.find("uuid").text = plan["uuid"]
    if plan["nvram"]:
        new.find("os/nvram").set("format", plan["nvram_format"])
    for disk in new.findall("devices/disk"):
        source = disk.find("source")
        if source is not None and source.get("file") in disk_map.values():
            disk.find("driver").set("type", "qcow2")
    try:
        return define(conn, new)
    except Exception:
        remove_copies(plan)
        raise


def remove_copies(plan):
    for _, target, _ in plan["copies"]:
        Path(target).unlink(missing_ok=True)


def rename(domain, name):
    refusal = vmctl_refusal(domain, "rename")
    if refusal:
        raise ValueError(refusal)
    if domain.isActive():
        raise ValueError("Shut the machine down before renaming it.")
    domain.rename(mx.valid_name(name), 0)


# Snapshots -------------------------------------------------------------

def snapshots(domain):
    result = []
    for snap in domain.listAllSnapshots(0):
        info = mx.parse_snapshot(snap.getXMLDesc(0))
        info["current"] = bool(snap.isCurrent(0))
        result.append(info)
    # Oldest first. Two snapshots taken in the same second are put in the
    # order of their family: a parent before its children.
    result.sort(key=lambda item: item["created"])
    ordered, placed = [], set()
    while result:
        for item in result:
            if not item["parent"] or item["parent"] in placed or \
                    item["parent"] not in {other["name"] for other in result}:
                ordered.append(item)
                placed.add(item["name"])
                result.remove(item)
                break
    return ordered


def take_snapshot(domain, name, description=""):
    root = inactive_xml(domain)
    raw = [d["target"] for d in mx.list_disks(root) if d["format"] != "qcow2" and not d["readonly"]]
    if raw:
        raise ValueError("Snapshots need QCOW2 disks. These disks are in another format: "
                         + ", ".join(raw) + ". Convert them with Export disk first.")
    nvram = root.find("os/nvram")
    if domain.isActive() and nvram is not None and nvram.get("format") != "qcow2" and root.find("os/loader") is not None:
        raise ValueError("This UEFI machine was made by another program and keeps its UEFI variables in a "
                         "raw file. Take snapshots while it is powered off.")
    return domain.snapshotCreateXML(mx.snapshot_xml(name, description), 0)


def snapshot_name(text):
    return mx.snapshot_name(text)


def revert_snapshot(domain, name):
    domain.revertToSnapshot(domain.snapshotLookupByName(name, 0), 0)


def delete_snapshot(domain, name):
    domain.snapshotLookupByName(name, 0).delete(0)


# Discs -----------------------------------------------------------------

def insert_disc(conn, domain, path, root=None):
    """Put the disc PATH into a CD or DVD drive: the one that holds it
    already, else an empty one, else a new drive. While the machine
    runs this happens at once too; a new drive is then a USB drive,
    because SATA and IDE drives cannot be added to a running machine.
    With ROOT (the settings window's copy) the saved settings are left
    to the caller; without it they are saved here. Returns the drive."""
    own = root is None
    root = inactive_xml(domain) if own else root
    if domain.isActive():
        live = live_xml(domain)
        target = mx.drive_for(live, path)
        if target:
            node = mx.set_media(live, target, path)
            domain.updateDeviceFlags(mx.device_xml(node), libvirt.VIR_DOMAIN_AFFECT_LIVE)
        else:
            target = mx.add_disk(live, path, "raw", "usb", device="cdrom")
            domain.attachDeviceFlags(mx.device_xml(mx.find_disk(live, target)), libvirt.VIR_DOMAIN_AFFECT_LIVE)
        # The saved settings get the same drive, so it is there next time.
        if target in [d["target"] for d in mx.list_disks(root, "cdrom")]:
            mx.set_media(root, target, path)
        else:
            node = mx.copy(mx.find_disk(live, target))
            mx.drop(node, "address")
            mx.drop(node, "alias")
            mx.devices(root).append(node)
            mx.ensure_controllers(root)
    else:
        target = mx.drive_for(root, path)
        if target is None:
            target = mx.add_disk(root, path, "raw", mx.cdrom_bus(root), device="cdrom")
        else:
            mx.set_media(root, target, path)
    if own:
        define(conn, root)
    return target


# Information -----------------------------------------------------------

def size_text(count):
    count = float(count)
    for unit in ("bytes", "KiB", "MiB", "GiB", "TiB"):
        if count < 1024 or unit == "TiB":
            return f"{count:.0f} {unit}" if unit == "bytes" else f"{count:.1f} {unit}"
        count /= 1024
    return str(count)


def information(conn, domain):
    """Plain lines about a machine, for the Machine information window."""
    root = inactive_xml(domain)
    proc = mx.get_processor(root)
    mem = mx.get_memory(root)
    lines = [f"Name: {domain.name()}", f"State: {state(domain)}"]
    general = mx.get_general(root)
    if general["description"]:
        lines.append(f"Description: {general['description']}")
    lines.append(f"System type: {mx.label(mx.OS_TYPES, general['os'])}")
    lines.append(f"Architecture: {proc['arch']}, machine type {proc['machine']}, "
                 + ("KVM acceleration" if proc["virt_type"] == "kvm" else "emulated without KVM"))
    lines.append(f"Processors: {proc['vcpus']}")
    lines.append(f"Memory: {mem['memory']} MiB")
    lines.append(f"Firmware: {mx.label(mx.FIRMWARES, mx.get_firmware(root)['firmware'])}")
    try:
        lines.append("Starts automatically: " + ("yes" if domain.autostart() else "no"))
    except libvirt.libvirtError:
        pass
    active = domain.isActive()
    if active:
        info = domain.info()
        lines.append(f"Processor time used: {info[4] / 1e9:.1f} seconds")
        try:
            stats = domain.memoryStats()
            if "rss" in stats:
                lines.append(f"Memory used on this computer: {size_text(stats['rss'] * 1024)}")
            if "available" in stats and "unused" in stats:
                used = stats["available"] - stats["unused"]
                lines.append(f"Memory used inside the guest: {size_text(used * 1024)} of "
                             f"{size_text(stats['available'] * 1024)}")
        except libvirt.libvirtError:
            pass
    for disk in mx.list_disks(root):
        text = f"Disk {disk['target']}: {disk['path'] or 'no file'}, {disk['format']}, {disk['bus']}"
        try:
            capacity, allocation, physical = domain.blockInfo(disk["target"])
            text += f", size {size_text(capacity)}, using {size_text(physical)} on this computer"
        except libvirt.libvirtError:
            if disk["path"] and os.path.exists(disk["path"]):
                text += f", using {size_text(os.path.getsize(disk['path']))} on this computer"
        lines.append(text)
    for cd in mx.list_disks(root, "cdrom"):
        lines.append(f"CD or DVD drive {cd['target']}: {cd['path'] or 'empty'}")
    for index, iface in enumerate(mx.list_interfaces(root)):
        text = f"Network adapter {index + 1}: {mx.label(mx.NET_TYPES, iface['type'])}, {iface['model']}"
        if iface["mac"]:
            text += f", MAC {iface['mac']}"
        lines.append(text)
    if active:
        lines += guest_lines(domain)
    snaps = snapshots(domain) if domain.hasCurrentSnapshot(0) or domain.snapshotNum(0) else []
    lines.append(f"Snapshots: {len(snaps)}")
    return lines


def guest_lines(domain):
    lines = []
    try:
        addresses = domain.interfaceAddresses(libvirt.VIR_DOMAIN_INTERFACE_ADDRESSES_SRC_AGENT, 0)
    except libvirt.libvirtError:
        return ["Guest agent: not answering. Install qemu-guest-agent in the guest to see its address."]
    for name, data in sorted(addresses.items()):
        if name == "lo":
            continue
        for addr in data.get("addrs") or []:
            kind = "IPv4" if addr["type"] == libvirt.VIR_IP_ADDR_TYPE_IPV4 else "IPv6"
            lines.append(f"Guest address on {name}: {addr['addr']} ({kind})")
    try:
        info = domain.guestInfo(libvirt.VIR_DOMAIN_GUEST_INFO_OS | libvirt.VIR_DOMAIN_GUEST_INFO_HOSTNAME, 0)
        if info.get("os.pretty-name"):
            lines.append(f"Guest system: {info['os.pretty-name']}")
        if info.get("hostname"):
            lines.append(f"Guest host name: {info['hostname']}")
    except (libvirt.libvirtError, AttributeError):
        pass
    return lines


# Importing -------------------------------------------------------------

def import_plan(path, scratch=None):
    """What an import needs. PATH is a .vmx, an .ova or a disk image.
    Returns a dict for the new machine dialog plus "convert":
    [(source, target, in_format)] for the disks."""
    path = Path(path)
    lower = path.name.lower()
    identifier = str(uuidlib.uuid4())
    if lower.endswith(".vmx"):
        info = host.vmx_machine(host.parse_vmx(path.read_text(errors="replace")), path.parent)
        if not info["disks"]:
            raise ValueError("The VMware machine has no disks that could be found.")
    elif lower.endswith(".ova"):
        folder = Path(scratch or host.disks_dir()) / f"{identifier}-ova"
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        info = host.open_ova(path, folder)
        info.update(os="other", isos=[], tpm=False, sound="ich9", network=True, net_model=None)
        info["unpacked"] = str(folder)
    else:
        info = {"name": path.stem, "memory": 2048, "vcpus": 2, "firmware": "bios", "os": "other",
                "disks": [(str(path), None)], "isos": [], "tpm": False, "sound": "ich9",
                "network": True, "net_model": None}
    convert = []
    for index, (disk, bus) in enumerate(info["disks"]):
        details = host.image_info(disk)
        fmt = details.get("format", "raw")
        target = str(host.disks_dir() / f"{identifier}-{index}.qcow2")
        convert.append({"source": disk, "format": fmt, "target": target, "bus": bus,
                        "size": details.get("virtual-size", 0)})
    info["convert"] = convert
    info["uuid"] = identifier
    return info


def run_import_copies(plan, copy_in_place, progress, cancelled):
    """Convert every disk of PLAN to qcow2 in Sona's disk folder, unless
    COPY_IN_PLACE says to use QCOW2 and raw files where they are."""
    work = [item for item in plan["convert"]
            if not (copy_in_place and item["format"] in host.NATIVE_FORMATS)]
    total = sum(max(1, item["size"]) for item in work) or 1
    done = 0
    for item in work:
        def part(fraction, base=done, size=max(1, item["size"])):
            progress((base + fraction * size) / total)
        host.convert_image(item["source"], item["target"], "qcow2", item["format"], part, cancelled)
        if cancelled():
            raise InterruptedError("Stopped.")
        done += max(1, item["size"])
    progress(1.0)


def import_disks(plan, copy_in_place):
    disks = []
    for item in plan["convert"]:
        if copy_in_place and item["format"] in host.NATIVE_FORMATS:
            disks.append((item["source"], item["format"], item["bus"]))
        else:
            disks.append((item["target"], "qcow2", item["bus"]))
    return disks


def cleanup_import(plan, keep_disks=False):
    if not keep_disks:
        for item in plan.get("convert", []):
            Path(item["target"]).unlink(missing_ok=True)
    folder = plan.get("unpacked")
    if folder and os.path.isdir(folder):
        for entry in Path(folder).iterdir():
            entry.unlink()
        Path(folder).rmdir()


def export_disk(source, target, fmt, progress, cancelled):
    host.convert_image(source, target, fmt, progress=progress, cancelled=cancelled)
    if cancelled():
        Path(target).unlink(missing_ok=True)
        raise InterruptedError("Stopped.")


def wait_for(predicate, seconds=10.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(0.1)
    return predicate()
