"""Dialogs of the main window: new machine and import, snapshots,
machine information, clone, export, delete."""
import os
import time
from pathlib import Path

import libvirt
from gi.repository import Gtk

from . import host, machines
from . import machinexml as mx
from .ui import (Form, announce, ask, ask_text, button, choose_file, combo, confirm, error, list_view, message,
                 nocase, note, run_job, select_index, selected_index, set_combo, spin)

ISO_PATTERNS = [("Disc images", [nocase("*.iso"), nocase("*.img")])]
IMPORT_PATTERNS = [("Machines and disk images", [nocase(p) for p in (
    "*.vmx", "*.ova", "*.qcow2", "*.img", "*.raw", "*.vmdk", "*.vdi", "*.vhdx", "*.vhd")])]
MINT_ISO = Path.home() / "Downloads/linuxmint-27-mate-64bit-beta.iso"


class NewMachineDialog(Gtk.Dialog):
    """New machine from an installer disc, or (PLAN given) an imported
    VMware machine, OVA or disk image."""

    def __init__(self, parent, conn, plan=None):
        importing = plan is not None
        super().__init__(title="Import a machine" if importing else "New virtual machine",
                         transient_for=parent, modal=True)
        self.conn = conn
        self.plan = plan
        self.add_buttons("Cancel", Gtk.ResponseType.CANCEL, "_Import" if importing else "C_reate",
                         Gtk.ResponseType.OK)
        self.set_default_response(Gtk.ResponseType.OK)
        form = Form()
        form.set_border_width(12)
        self.get_content_area().add(form)
        self.name = form.add("_Name", Gtk.Entry(activates_default=True))
        self.os = form.add("_System type", combo(mx.OS_TYPES, "linux"))
        self.iso = Gtk.Entry(activates_default=True)
        self.iso.set_width_chars(34)
        if importing:
            disks = ", ".join(Path(item["source"]).name + f" ({item['format']})" for item in plan["convert"])
            form.add_wide(note(f"Disks: {disks}. They are copied into QCOW2 files in Sona's folder; "
                               "the originals are not changed.", focusable=True))
            self.in_place = None
            if any(item["format"] in host.NATIVE_FORMATS for item in plan["convert"]) and \
                    not plan.get("unpacked"):
                self.in_place = form.check("Use QCOW2 and raw disks _where they are, without a copy")
            form.add("Installer _disc (optional)", self.iso, button("_Browse", self.browse))
        else:
            self.in_place = None
            form.add("Installer _disc", self.iso, button("_Browse", self.browse))
        self.arch = form.add("_Architecture", Gtk.ComboBoxText())
        for key, text in host.available_arches() or [("x86_64", host.ARCHES[0][1])]:
            self.arch.append(key, text)
        self.arch.set_active_id(host.host_arch()) or self.arch.set_active(0)
        self.firmware = form.add("_Firmware", combo(mx.FIRMWARES))
        self.tpm = form.check("_TPM 2.0, emulated (Windows 11 needs it)")
        self.drivers = form.check("Add the Windows dri_vers disc (virtio-win, downloaded once, about 700 MB)")
        self.drivers_note = form.add_wide(note(
            "The drivers disc goes into a second CD drive. After Windows is installed, run "
            "virtio-win-guest-tools.exe from it to install every driver and the guest agent at once. "
            "Help, Guest tools says how."))
        self.memory = form.add("_Memory in MiB", spin(256, 1048576, 256, 4096))
        self.vcpus = form.add("_Processors", spin(1, 512, 1, 2))
        self.size = None
        self.unattended = None
        if not importing:
            self.size = form.add("Disk si_ze in GiB", spin(1, 65536, 5, 40))
            self.build_unattended(form)
        self.windows = None
        self.os.connect("changed", lambda *_: self.os_changed())
        if importing:
            self.name.set_text(plan["name"])
            set_combo(self.os, plan["os"])
            set_combo(self.firmware, plan["firmware"])
            self.tpm.set_active(plan.get("tpm", False))
            self.memory.set_value(plan["memory"])
            self.vcpus.set_value(plan["vcpus"])
            if plan.get("isos"):
                self.iso.set_text(plan["isos"][0])
        elif MINT_ISO.is_file():
            self.iso.set_text(str(MINT_ISO))
        self.created = None
        self.show_all()
        self.os_changed()
        self.name.grab_focus()

    def build_unattended(self, form):
        from . import unattend
        self.unattended = form.check("Install Windows by _itself, with NVDA talking at the first sign-in")
        self.win_user = form.add("Windows _user name", Gtk.Entry(activates_default=True))
        self.win_user.set_text(os.environ.get("USER", "") if not unattend.USER_BAD.search(
            os.environ.get("USER", "")) else "")
        self.win_password = form.add("Pass_word, may be empty", Gtk.Entry(activates_default=True, visibility=False))
        self.show_password = form.check("S_how the password")
        self.show_password.connect("toggled", lambda b: self.win_password.set_visibility(b.get_active()))
        self.win_edition = form.add("Windows _edition", combo(unattend.EDITIONS))
        self.win_language = form.add("Windows _language, must be on the Windows disc",
                                     Gtk.Entry(text=unattend.host_language(), activates_default=True))
        zone = unattend.windows_timezone(unattend.host_timezone())
        self.unattended_note = form.add_wide(note(
            "Windows then installs without anyone at the screen: about 20 to 40 minutes, with a few "
            "restarts, and nothing talks until it is done. It uses the drivers disc, a local account with this "
            f"name and password, this computer's time zone ({zone}) and the language above. At the first "
            "sign-in NVDA is downloaded, installed and started, which needs the internet. If nothing talks "
            "after an hour, open the screen and press Control+Windows+Enter for Narrator. The text console, "
            "Control+T, shows the last steps.", focusable=True))
        self.unattended_widgets = [self.unattended, self.win_user, self.win_password, self.show_password,
                                   self.win_edition, self.win_language, self.unattended_note]
        for widget in self.unattended_widgets:
            label = form.get_child_at(0, form.child_get_property(widget, "top-attach"))
            if label is not None and label is not widget:
                self.unattended_widgets.append(label)
        self.unattended.connect("toggled", lambda *_: self.sync_unattended())

    def sync_unattended(self):
        if self.unattended is None:
            return
        windows = (self.os.get_active_id() or "").startswith("windows")
        for widget in self.unattended_widgets:
            widget.set_visible(windows)
        on = windows and self.unattended.get_active()
        for widget in self.unattended_widgets[1:]:
            widget.set_sensitive(on)

    def os_changed(self):
        windows = (self.os.get_active_id() or "").startswith("windows")
        self.drivers.set_visible(windows)
        self.drivers_note.set_visible(windows)
        if windows != self.windows:
            self.drivers.set_active(windows)
            if self.unattended is not None:
                self.unattended.set_active(windows)
            self.windows = windows
        self.sync_unattended()
        if self.os.get_active_id() == "windows11":
            self.firmware.set_active_id("uefi-secure")
            self.tpm.set_active(True)
            if self.memory.get_value() < 4096:
                self.memory.set_value(4096)
            if self.size and self.size.get_value() < 64:
                self.size.set_value(64)

    def browse(self):
        path = choose_file(self, "Choose an installer disc", patterns=ISO_PATTERNS,
                           current=self.iso.get_text() if Path(self.iso.get_text()).is_file() else None,
                           folder=host.downloads_dir())
        if path:
            self.iso.set_text(path)

    def spec(self):
        iso = self.iso.get_text().strip()
        if iso:
            iso = str(Path(iso).expanduser().resolve())
            if not Path(iso).is_file():
                raise ValueError("The installer disc file could not be found.")
        elif self.plan is None:
            raise ValueError("Choose an installer disc file, an ISO.")
        spec = {"name": self.name.get_text(), "os": self.os.get_active_id(), "arch": self.arch.get_active_id(),
                "firmware": self.firmware.get_active_id(), "tpm": self.tpm.get_active(),
                "memory": self.memory.get_value_as_int(), "vcpus": self.vcpus.get_value_as_int(),
                "isos": [iso] if iso else [None]}
        if spec["firmware"] == "uefi-secure" and not mx.arch_is_x86(spec["arch"]):
            raise ValueError("Secure Boot is only for 64-bit PCs here.")
        if self.size:
            spec["size"] = self.size.get_value_as_int()
        if self.plan:
            spec.update(net_model=self.plan.get("net_model"), network=self.plan.get("network", True),
                        sound=self.plan.get("sound"), uuid=self.plan["uuid"])
        if self.unattended is not None and self.unattended.get_visible() and self.unattended.get_active():
            from . import unattend
            if not iso:
                raise ValueError("Installing Windows by itself needs the Windows installer disc.")
            spec["unattend"] = {"user": unattend.valid_user(self.win_user.get_text()),
                                "password": self.win_password.get_text(),
                                "edition": self.win_edition.get_active_id(),
                                "language": unattend.valid_language(self.win_language.get_text())}
        return spec

    def run_dialog(self):
        while self.run() == Gtk.ResponseType.OK:
            try:
                spec = self.spec()
                mx.valid_name(spec["name"])
                if machines.name_taken(self.conn, spec["name"].strip()):
                    raise ValueError(f"There is already a machine named {spec['name'].strip()}.")
                if self.drivers.get_visible() and self.drivers.get_active():
                    disc = get_drivers_disc(self)
                    if not disc:
                        continue
                    spec["isos"] = [iso for iso in spec["isos"] if iso] + [disc]
                if self.plan:
                    in_place = bool(self.in_place and self.in_place.get_active())
                    _, exc = run_job(self, "Importing disks", "Copying the disks into QCOW2 files.",
                                     lambda progress, cancelled: machines.run_import_copies(
                                         self.plan, in_place, progress, cancelled))
                    if exc:
                        machines.cleanup_import(self.plan)
                        if not isinstance(exc, InterruptedError):
                            raise exc
                        continue
                    spec["disks"] = machines.import_disks(self.plan, in_place)
                    spec["made"] = [item["target"] for item in self.plan["convert"]
                                    if not (in_place and item["format"] in host.NATIVE_FORMATS)]
                    try:
                        self.created = machines.create_machine(self.conn, spec)
                    finally:
                        machines.cleanup_import(self.plan, keep_disks=self.created is not None)
                else:
                    self.created = machines.create_machine(self.conn, spec)
                break
            except (OSError, ValueError, libvirt.libvirtError) as exc:
                error(self, exc)
        self.destroy()
        return self.created


def import_machine(parent, conn):
    path = choose_file(parent, "Choose a VMware machine, an OVA file or a disk image", patterns=IMPORT_PATTERNS,
                       folder=Path.home())
    if not path:
        return None
    try:
        if path.lower().endswith(".ova"):
            result, exc = run_job(parent, "Unpacking", "Unpacking the OVA file.",
                                  lambda progress, cancelled: machines.import_plan(path))
            if exc:
                raise exc
            plan = result
        else:
            plan = machines.import_plan(path)
    except (OSError, ValueError, KeyError) as exc:
        error(parent, exc)
        return None
    return NewMachineDialog(parent, conn, plan).run_dialog()


# Snapshots -------------------------------------------------------------

class SnapshotsDialog(Gtk.Dialog):
    def __init__(self, parent, domain):
        super().__init__(title=f"{domain.name()} snapshots", transient_for=parent, modal=True)
        self.domain = domain
        self.set_default_size(720, 420)
        self.add_button("_Close", Gtk.ResponseType.CLOSE)
        box = self.get_content_area()
        box.set_spacing(8)
        box.set_border_width(12)
        self.rows, self.tree, scroll = list_view("Snapshots", ["Name", "Taken", "State", "Description"])
        box.pack_start(scroll, True, True, 0)
        row = Gtk.Box(spacing=6)
        for item in (button("_Take snapshot", self.take), button("_Revert to snapshot", self.revert),
                     button("_Delete snapshot", self.delete)):
            row.add(item)
        box.add(row)
        box.add(note("A snapshot keeps the disks, and the memory too while the machine runs. Reverting "
                     "throws away everything done since that snapshot. Names may have letters, digits, "
                     "dots and dashes; spaces become dashes."))
        self.load()
        self.show_all()
        self.tree.grab_focus()

    def load(self, select=None):
        self.rows.clear()
        for snap in machines.snapshots(self.domain):
            taken = time.strftime("%Y-%m-%d %H:%M", time.localtime(snap["created"])) if snap["created"] else ""
            state = mx.SNAPSHOT_STATES.get(snap["state"], snap["state"])
            label = snap["name"] + (" (current)" if snap["current"] else "")
            self.rows.append([label, taken, state, snap["description"], snap["name"]])
        index = next((i for i, row in enumerate(self.rows) if row[-1] == select), len(self.rows) - 1)
        select_index(self.tree, index)

    def chosen(self):
        index = selected_index(self.tree)
        return self.rows[index][-1] if index is not None else None

    def take(self):
        dialog = Gtk.Dialog(title="Take snapshot", transient_for=self, modal=True)
        dialog.add_buttons("_Cancel", Gtk.ResponseType.CANCEL, "_Take", Gtk.ResponseType.OK)
        dialog.set_default_response(Gtk.ResponseType.OK)
        form = Form()
        form.set_border_width(12)
        title = form.add("_Name", Gtk.Entry(activates_default=True, text=time.strftime("Snapshot-%Y-%m-%d-%H.%M")))
        text = form.add("_Description", Gtk.Entry(activates_default=True))
        dialog.get_content_area().add(form)
        dialog.show_all()
        while dialog.run() == Gtk.ResponseType.OK:
            try:
                snap = machines.take_snapshot(self.domain, title.get_text(), text.get_text().strip())
                self.load(snap.getName())
                announce(self, f"Snapshot {snap.getName()} taken")
                break
            except (ValueError, libvirt.libvirtError) as exc:
                error(dialog, exc)
        dialog.destroy()

    def revert(self):
        snap = self.chosen()
        if snap and confirm(self, f"Revert to {snap}?", "_Revert", "Everything done since then is lost."):
            try:
                machines.revert_snapshot(self.domain, snap)
                self.load(snap)
                announce(self, f"Reverted to {snap}")
            except libvirt.libvirtError as exc:
                error(self, exc)

    def delete(self):
        snap = self.chosen()
        if snap and confirm(self, f"Delete snapshot {snap}?", "_Delete", "The machine itself is not changed."):
            try:
                machines.delete_snapshot(self.domain, snap)
                self.load()
                announce(self, "Snapshot deleted")
            except libvirt.libvirtError as exc:
                error(self, exc)


def take_snapshot(parent, domain):
    name = ask_text(parent, "Take snapshot", "Snapshot _name", time.strftime("Snapshot-%Y-%m-%d-%H.%M"), "_Take")
    if name:
        try:
            snap = machines.take_snapshot(domain, name)
            announce(parent, f"Snapshot {snap.getName()} taken")
        except (ValueError, libvirt.libvirtError) as exc:
            error(parent, exc)


# Information -----------------------------------------------------------

class InfoDialog(Gtk.Dialog):
    def __init__(self, parent, conn, domain):
        super().__init__(title=f"{domain.name()} information", transient_for=parent, modal=True)
        self.conn = conn
        self.domain = domain
        self.set_default_size(640, 460)
        self.add_button("_Refresh", 1)
        self.add_button("_Close", Gtk.ResponseType.CLOSE)
        self.set_default_response(Gtk.ResponseType.CLOSE)
        self.view = Gtk.TextView(editable=False, cursor_visible=True, wrap_mode=Gtk.WrapMode.WORD)
        self.view.get_accessible().set_name("Machine information")
        scroll = Gtk.ScrolledWindow()
        scroll.add(self.view)
        self.get_content_area().pack_start(scroll, True, True, 0)
        self.fill()
        self.show_all()
        self.view.grab_focus()

    def fill(self):
        try:
            text = "\n".join(machines.information(self.conn, self.domain))
        except libvirt.libvirtError as exc:
            text = str(exc)
        buf = self.view.get_buffer()
        buf.set_text(text)
        buf.place_cursor(buf.get_start_iter())

    def run_dialog(self):
        while self.run() == 1:
            self.fill()
            announce(self, "Refreshed")
        self.destroy()


# Clone, export, delete -------------------------------------------------

def refuse_vmctl(parent, domain, what):
    refusal = machines.vmctl_refusal(domain, what)
    if refusal:
        message(parent, refusal)
        return True
    return False


def clone(parent, conn, domain):
    if refuse_vmctl(parent, domain, "clone"):
        return None
    name = ask_text(parent, "Clone machine", "Name of the _copy", f"{domain.name()} copy", "_Clone")
    if not name:
        return None
    try:
        plan = machines.plan_clone(conn, domain, name)
    except (ValueError, libvirt.libvirtError) as exc:
        error(parent, exc)
        return None
    _, exc = run_job(parent, "Cloning", f"Copying the disks of {domain.name()}.",
                     lambda progress, cancelled: machines.copy_files(plan["copies"], progress, cancelled))
    if exc:
        machines.remove_copies(plan)
        if not isinstance(exc, InterruptedError):
            error(parent, exc)
        return None
    try:
        return machines.finish_clone(conn, plan)
    except libvirt.libvirtError as exc:
        error(parent, exc)
        return None


def export_disk(parent, domain):
    if refuse_vmctl(parent, domain, "export"):
        return
    root = machines.inactive_xml(domain)
    disks = [d for d in mx.list_disks(root) if d["path"]]
    if not disks:
        message(parent, "This machine has no disk files.")
        return
    if domain.isActive():
        message(parent, "Shut the machine down first, so the copy is complete.")
        return
    dialog = Gtk.Dialog(title="Export disk", transient_for=parent, modal=True)
    dialog.add_buttons("_Cancel", Gtk.ResponseType.CANCEL, "_Choose where", Gtk.ResponseType.OK)
    dialog.set_default_response(Gtk.ResponseType.OK)
    form = Form()
    form.set_border_width(12)
    which = form.add("_Disk", combo([(d["path"], f"{d['target']}, {Path(d['path']).name}") for d in disks]))
    fmt = form.add("_Format", combo(host.IMAGE_FORMATS))
    form.add_wide(note("VMDK opens in VMware, VDI in VirtualBox, VHDX in Hyper-V. The machine's own disk "
                       "is not changed."))
    dialog.get_content_area().add(form)
    dialog.show_all()
    response = dialog.run()
    source, out = which.get_active_id(), fmt.get_active_id()
    dialog.destroy()
    if response != Gtk.ResponseType.OK:
        return
    ext = {"vpc": "vhd"}.get(out, out)
    target = choose_file(parent, "Export disk as", Gtk.FileChooserAction.SAVE, folder=Path.home(),
                         filename=f"{domain.name()}.{ext}")
    if not target:
        return
    _, exc = run_job(parent, "Exporting disk", f"Writing {Path(target).name}.",
                     lambda progress, cancelled: machines.export_disk(source, target, out, progress, cancelled))
    if exc and not isinstance(exc, InterruptedError):
        error(parent, exc)
    elif not exc:
        announce(parent, "Disk exported")
        message(parent, f"The disk was written to {target}.")


def delete(parent, conn, domain):
    if refuse_vmctl(parent, domain, "delete"):
        return False
    if domain.isActive():
        message(parent, "Shut the machine down or force it off before deleting it.")
        return False
    response = ask(parent, f"Delete the machine {domain.name()}?",
                   [("_Cancel", 0), ("Delete, _keep the disk files", 1), ("Delete with the _disk files", 2)], 0,
                   "Its settings, snapshots and saved state are deleted. Deleting the disk files deletes "
                   "everything in the machine.")
    if response not in (1, 2):
        return False
    try:
        kept = machines.delete_machine(conn, domain, response == 2)
    except (ValueError, libvirt.libvirtError, OSError) as exc:
        error(parent, exc)
        return False
    if kept:
        message(parent, "These disk files were kept, because another machine uses them: " + ", ".join(kept))
    return True


def rename(parent, domain):
    if refuse_vmctl(parent, domain, "rename"):
        return False
    name = ask_text(parent, "Rename machine", "New _name", domain.name(), "_Rename")
    if name and name != domain.name():
        try:
            machines.rename(domain, name)
            return True
        except (ValueError, libvirt.libvirtError) as exc:
            error(parent, exc)
    return False


SHORTCUTS = """Alt, pressed and let go by itself, or F10: the menus. Alt+F, M, P and H open File, Machine, Snapshots and Help. In a guest's screen or text console Alt goes to the guest.

Keys in the machine list:
Enter: start the machine, or open its screen.
Control+N: new machine. Control+Shift+N: import a machine.
Control+R: start. Control+O: open the screen. Control+T: text console.
Control+P: pause. Control+Shift+P: resume.
Control+Shift+D: shut down. Control+Shift+R: reboot. Control+Shift+F: force off.
Control+Shift+S: save and stop.
Alt+Enter: settings. Control+I: machine information.
Control+Shift+T: take a snapshot. Control+Shift+H: snapshots.
F2: rename. Delete: delete. Control+Q: quit. F1: this list.

On the guest screen:
Control+Alt+G: capture the keyboard and mouse. Every key then goes to the
guest, also Alt+Tab, the Windows key and screen reader keys, so a screen
reader inside the guest gets them.
Control and Alt pressed together, alone: release the keyboard and mouse.
Shift+F12: back to the machine list; the keyboard is free again.
Shift+F11: full screen on or off.
Every other key goes to the guest.

In the text console:
Shift+F12: back to the machine list. Control+] also closes the console."""


def shortcuts(parent):
    dialog = Gtk.Dialog(title="Keyboard shortcuts", transient_for=parent, modal=True)
    dialog.add_button("_Close", Gtk.ResponseType.CLOSE)
    dialog.set_default_size(560, 480)
    view = Gtk.TextView(editable=False, cursor_visible=True, wrap_mode=Gtk.WrapMode.WORD)
    view.get_buffer().set_text(SHORTCUTS)
    view.get_accessible().set_name("Keyboard shortcuts")
    scroll = Gtk.ScrolledWindow()
    scroll.add(view)
    dialog.get_content_area().pack_start(scroll, True, True, 0)
    dialog.show_all()
    view.grab_focus()
    dialog.run()
    dialog.destroy()


DRIVERS_HOW = """To install every Windows driver and the guest agent at once, in Windows:
1. Press Windows+R. The Run box opens.
2. Type the drive letter of the drivers disc, a colon, a backslash and virtio-win-guest-tools.exe, for example E:\\virtio-win-guest-tools.exe, and press Enter. The drivers disc is usually the letter after the installer disc: D or E. If the letter is wrong, Windows says it cannot find the file; try the next letter. Or press Windows+E, choose This PC, and open the drive called virtio-win.
3. Windows asks whether the program may make changes. Press Alt+Y for Yes.
4. In the installer, tick "I agree to the license terms and conditions" with Space, then press Enter on Install. It takes a minute or two.
5. Press Enter on Close, and restart Windows.
Afterwards the network, disks, clipboard sharing, screen resizing and Machine information all work at their best."""


def get_drivers_disc(parent):
    """The Windows drivers disc, downloaded once with its progress said.
    Returns its path, or None if it could not be had."""
    have = host.drivers_disc()
    if have:
        return have
    target = host.virtio_win_path()
    url = host.virtio_win_url()
    _, exc = run_job(parent, "Downloading the Windows drivers disc",
                     "Downloading the Windows drivers disc (virtio-win, about 700 MB) from fedorapeople.org. "
                     "This happens once; afterwards every Windows machine uses the same disc. If it stops, "
                     "the next try goes on where it stopped.",
                     lambda progress, cancelled: host.download(url, target, progress, cancelled,
                                                               check=host.is_virtio_win))
    if exc:
        if not isinstance(exc, InterruptedError):
            error(parent, f"The Windows drivers disc could not be downloaded: {exc}")
        else:
            message(parent, str(exc))
        return None
    announce(parent, "The Windows drivers disc is downloaded.")
    return host.drivers_disc()


def disc_for(parent, conn, path):
    """A disc file the machine's QEMU can read. For the system libvirt
    (vmctl) it is copied through libvirt into a storage pool first."""
    if machines.is_session(conn):
        return path
    result, exc = run_job(parent, "Copying the disc for the system libvirt",
                          f"Copying {Path(path).name} where the system libvirt's QEMU can read it. This happens "
                          "once for each disc.",
                          lambda progress, cancelled: machines.system_disc(conn, path, progress, cancelled))
    if exc:
        if not isinstance(exc, InterruptedError):
            error(parent, f"The disc could not be copied for the system libvirt: {exc}")
        return None
    return result


def insert_drivers_disc(parent, conn, domain, root=None):
    """Download if needed, put the drivers disc into a drive, and say how
    to install the drivers. ROOT: the settings window's copy."""
    disc = get_drivers_disc(parent)
    if not disc:
        return None
    disc = disc_for(parent, conn, disc)
    if not disc:
        return None
    try:
        target = machines.insert_disc(conn, domain, disc, root)
    except (libvirt.libvirtError, ValueError, KeyError) as exc:
        error(parent, exc)
        return None
    announce(parent, f"Windows drivers disc in drive {target}")
    message(parent, f"The Windows drivers disc is in drive {target}.", secondary=DRIVERS_HOW)
    return target


GUEST_TOOLS = """Guest tools make the machine work like VMware Tools: a shared clipboard, the screen size following the window, a clean shut down and the guest's address in Machine information.

Linux guest: install spice-vdagent and qemu-guest-agent. On Debian, Ubuntu and Mint: sudo apt install spice-vdagent qemu-guest-agent. On Fedora: sudo dnf install spice-vdagent qemu-guest-agent. On Arch: sudo pacman -S spice-vdagent qemu-guest-agent. Then restart the guest.

Windows guest: the Windows drivers disc (virtio-win, from the Fedora project) has every driver Windows needs in a virtual machine, the QEMU guest agent and the SPICE agent, like VMware Tools. New Windows machines get it in a second CD drive. For other machines choose Machine, Insert Windows drivers disc (it is downloaded once, about 700 MB, and works while the machine runs). Shared folders (virtiofs) are set up by themselves: once the machine runs and its guest agent answers, Windows downloads and installs WinFsp, and the guest tools if the VirtIO-FS service is missing, checks that WinFsp is signed, and starts the shared folders as drives, from Z: down. You hear when they are ready. At every start of Windows they come back by themselves. If a folder was added while the machine ran, shut it down and start it again. Machine, Set up shared folders in Windows does it again; what happened is in C:\\ProgramData\\Sona\\shared-folders.log in Windows.

DRIVERS_HOW_HERE

Windows by itself: when you make a new Windows machine, "Install Windows by itself, with NVDA talking at the first sign-in" is on. Windows then installs with nobody at the screen, using the drivers disc, in about 20 to 40 minutes. At the first sign-in it installs the drivers and the guest agent, then downloads NVDA, installs it and starts it. When that is done, the Windows installer disc, the drivers disc and the setup disc are ejected, and the setup disc, which holds the Windows password, is deleted. A notification says which discs were ejected; on Sona, Linda speaks it, also while you are in the machine's screen (Sona Virtual Machines must be open for that; otherwise it happens the next time it is open while the machine runs). If nothing talks after an hour, open the screen and press Control+Windows+Enter for Narrator. The Text console shows the last steps.

Text console: in a Linux guest the serial console is ttyS0. Many systems start a login on it by themselves; otherwise run sudo systemctl enable --now serial-getty@ttyS0.service in the guest."""


GUEST_TOOLS = GUEST_TOOLS.replace("DRIVERS_HOW_HERE", DRIVERS_HOW)


def guest_tools(parent):
    dialog = Gtk.Dialog(title="Guest tools", transient_for=parent, modal=True)
    dialog.add_button("_Close", Gtk.ResponseType.CLOSE)
    dialog.set_default_size(600, 440)
    view = Gtk.TextView(editable=False, cursor_visible=True, wrap_mode=Gtk.WrapMode.WORD)
    view.get_buffer().set_text(GUEST_TOOLS)
    view.get_accessible().set_name("Guest tools")
    scroll = Gtk.ScrolledWindow()
    scroll.add(view)
    dialog.get_content_area().pack_start(scroll, True, True, 0)
    dialog.show_all()
    view.grab_focus()
    dialog.run()
    dialog.destroy()
