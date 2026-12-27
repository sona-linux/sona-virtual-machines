"""The settings window: a list of categories on the left, a page on the
right. Every page reads the machine's XML when it is shown and writes it
back when another page is chosen or Save is pressed."""
import os
import uuid as uuidlib
from pathlib import Path

import libvirt
from gi.repository import Gdk, Gtk

from . import host, machines, winshares
from . import machinexml as mx
from .ui import (Form, button, choose_file, combo, confirm, error, heading, list_view, message, name,
                 nocase, note, plain, run_job, select_index, selected_index, set_combo, spin, ask, announce)

ISO_PATTERNS = [("Disc images", [nocase("*.iso"), nocase("*.img")])]
DISK_PATTERNS = [("Disk images", [nocase(p) for p in ("*.qcow2", "*.img", "*.raw", "*.vmdk", "*.vdi",
                                                       "*.vhdx", "*.vhd")])]


class Page:
    title = ""

    def __init__(self, win):
        self.win = win
        self.box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.box.set_border_width(12)
        self.box.add(heading(self.title))
        self.build()

    @property
    def root(self):
        return self.win.root

    def build(self):
        pass

    def load(self):
        pass

    def store(self):
        pass

    def blocked(self, what):
        """Machines in the system libvirt: their QEMU cannot read files in a
        home folder, and vmctl keeps their disks and shares itself."""
        try:
            self.win.refuse(what)
        except ValueError as exc:
            message(self.win, str(exc))
            return True
        return False

    def add(self, widget, expand=False):
        self.box.pack_start(widget, expand, expand, 0)
        return widget

    def buttons(self, *items):
        row = Gtk.Box(spacing=6)
        for item in items:
            row.add(item)
        self.add(row)
        return row


# General ---------------------------------------------------------------

class GeneralPage(Page):
    title = "General"

    def build(self):
        form = self.add(Form())
        self.name = form.add("_Name", Gtk.Entry(activates_default=True))
        self.description = Gtk.TextView(wrap_mode=Gtk.WrapMode.WORD, accepts_tab=False)
        scroll = Gtk.ScrolledWindow(min_content_height=80)
        scroll.set_shadow_type(Gtk.ShadowType.IN)
        scroll.add(self.description)
        label = Gtk.Label.new_with_mnemonic("_Description")
        label.set_xalign(0)
        label.set_mnemonic_widget(self.description)
        name(self.description, "Description")
        form.attach(label, 0, form.rows, 1, 1)
        form.attach(scroll, 1, form.rows, 2, 1)
        form.rows += 1
        self.os = form.add("_System type", combo(mx.OS_TYPES))
        self.autostart = form.check("Start _automatically when the virtual machine service starts")
        self.add(note("The service starts when you log in and open Sona Virtual Machines, "
                      "or when another program connects to it."))
        self.ident = self.add(note("", focusable=True))
        if self.win.running:
            self.name.set_editable(False)
            self.add(note("Shut the machine down to rename it.", focusable=True))

    def load(self):
        values = mx.get_general(self.root)
        self.name.set_text(self.win.new_name)
        self.description.get_buffer().set_text(values["description"])
        set_combo(self.os, values["os"])
        self.autostart.set_active(self.win.autostart)
        text = f"Identifier: {values['uuid']}"
        self.ident.set_text(text)
        self.ident.get_accessible().set_name(text)

    def store(self):
        new = mx.valid_name(self.name.get_text())
        if new != self.win.domain.name():
            self.win.refuse("name")
        if new != self.win.domain.name() and self.win.running:
            raise ValueError("Shut the machine down to rename it.")
        self.win.new_name = new
        buf = self.description.get_buffer()
        mx.set_general(self.root, {"description": buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False),
                                   "os": self.os.get_active_id()})
        self.win.autostart = self.autostart.get_active()


# Processor -------------------------------------------------------------

class ProcessorPage(Page):
    title = "Processor"

    def build(self):
        form = self.add(Form())
        self.arch = form.add("_Architecture", Gtk.ComboBoxText())
        self.machine = form.add("_Machine type", Gtk.ComboBoxText())
        self.accel = form.add("Acce_leration", Gtk.ComboBoxText())
        self.vcpus = form.add("_Processors", spin(1, 512, 1))
        self.topology = form.check("Set sockets, cores and _threads myself")
        self.sockets = form.add("_Sockets", spin(1, 64, 1))
        self.cores = form.add("_Cores per socket", spin(1, 256, 1))
        self.threads = form.add("T_hreads per core", spin(1, 8, 1))
        self.model = form.add("Processor m_odel", Gtk.ComboBoxText())
        self.add(note(f"This computer has {os.cpu_count()} processors. KVM runs machines of this "
                      f"computer's own type at full speed; other types are emulated, which is much slower."))
        self.topology.connect("toggled", lambda *_: self.sync_topology())
        self.vcpus.connect("value-changed", lambda *_: self.sync_topology())
        self.arch.connect("changed", lambda *_: self.fill_for_arch())
        self.loading = False

    def sync_topology(self):
        on = self.topology.get_active()
        for item in (self.sockets, self.cores, self.threads):
            item.set_sensitive(on)
        if not on:
            self.sockets.set_value(1)
            self.cores.set_value(self.vcpus.get_value_as_int())
            self.threads.set_value(1)

    def fill_for_arch(self, machine=None, model=None):
        arch = self.arch.get_active_id()
        if not arch:
            return
        self.machine.remove_all()
        names = host.machines_from_capabilities(self.win.capabilities(), arch) or host.MACHINES.get(arch, ["virt"])
        for item in names:
            self.machine.append(item, host.MACHINE_LABELS.get(item, item))
        set_combo(self.machine, machine or names[0])
        current = self.accel.get_active_id()
        self.accel.remove_all()
        if host.kvm_possible(arch):
            self.accel.append("kvm", "KVM, full speed")
        self.accel.append("qemu", "Emulated without KVM, slow")
        if not self.accel.set_active_id(current or "kvm"):
            self.accel.set_active(0)
        self.model.remove_all()
        for key, text in mx.CPU_MODES:
            if key == "host-passthrough" and not host.kvm_possible(arch):
                continue
            self.model.append(key, text)
        try:
            for item in sorted(self.win.conn.getCPUModelNames(arch, 0)):
                self.model.append("custom:" + item, item)
        except libvirt.libvirtError:
            pass
        if not (model and self.model.set_active_id(model)):
            self.model.set_active(0)

    def load(self):
        values = mx.get_processor(self.root)
        self.arch.remove_all()
        arches = dict(host.available_arches())
        arches.setdefault(values["arch"], values["arch"])
        for key, text in host.ARCHES:
            if key in arches:
                self.arch.append(key, text)
        self.arch.set_active_id(values["arch"])
        model = "custom:" + values["cpu_model"] if values["cpu_mode"] == "custom" else values["cpu_mode"]
        self.fill_for_arch(values["machine"], model)
        set_combo(self.accel, values["virt_type"], values["virt_type"])
        self.vcpus.set_value(values["vcpus"])
        self.topology.set_active(values["topology"])
        self.sockets.set_value(values["sockets"])
        self.cores.set_value(values["cores"])
        self.threads.set_value(values["threads"])
        self.sync_topology()

    def store(self):
        arch = self.arch.get_active_id()
        machine = self.machine.get_active_id()
        old = mx.get_processor(self.root)
        if (arch, machine) != (old["arch"], old["machine"]):
            self.win.refuse("architecture and machine type")
            emulator = host.find_emulator(arch)
            if not emulator:
                raise ValueError(f"QEMU for {arch} is not installed.")
            if mx.set_platform(self.root, arch, machine, emulator):
                self.win.platform_changed = True
        model = self.model.get_active_id() or "default"
        mode, _, named = model.partition(":")
        mx.set_processor(self.root, {"vcpus": self.vcpus.get_value_as_int(), "topology": self.topology.get_active(),
                                     "sockets": self.sockets.get_value_as_int(),
                                     "cores": self.cores.get_value_as_int(),
                                     "threads": self.threads.get_value_as_int(),
                                     "cpu_mode": mode, "cpu_model": named,
                                     "virt_type": self.accel.get_active_id()})


# Memory ----------------------------------------------------------------

def host_memory_mib():
    try:
        with open("/proc/meminfo") as handle:
            for line in handle:
                if line.startswith("MemTotal:"):
                    return int(line.split()[1]) // 1024
    except OSError:
        pass
    return 65536


class MemoryPage(Page):
    title = "Memory"

    def build(self):
        total = host_memory_mib()
        form = self.add(Form())
        self.memory = form.add("_Memory in MiB", spin(16, max(total, 1024) * 2, 256))
        self.balloon = form.check("Memory _balloon: the guest can give memory back")
        self.current = form.add("Memory at _start in MiB", spin(16, max(total, 1024) * 2, 256))
        self.shared = form.check("Shared memory (needed for _virtiofs shared folders)")
        self.huge = form.check("_Huge pages (only if huge pages are set up on this computer)")
        self.add(note(f"This computer has {total} MiB of memory. 1024 MiB is 1 GiB."))
        self.balloon.connect("toggled", lambda *_: self.current.set_sensitive(self.balloon.get_active()))

    def load(self):
        values = mx.get_memory(self.root)
        self.memory.set_value(values["memory"])
        self.current.set_value(values["current"])
        self.balloon.set_active(values["balloon"])
        self.current.set_sensitive(values["balloon"])
        self.shared.set_active(values["shared"])
        self.huge.set_active(values["hugepages"])

    def store(self):
        if not self.shared.get_active() and any(f["driver"] == "virtiofs" for f in mx.list_filesystems(self.root)):
            raise ValueError("virtiofs shared folders need shared memory. Remove those folders first, "
                             "or keep shared memory on.")
        mx.set_memory(self.root, {"memory": self.memory.get_value_as_int(), "current": self.current.get_value_as_int(),
                                  "balloon": self.balloon.get_active(), "shared": self.shared.get_active(),
                                  "hugepages": self.huge.get_active()})


# Firmware and boot -----------------------------------------------------

class FirmwarePage(Page):
    title = "Firmware and boot"

    def build(self):
        form = self.add(Form())
        self.firmware = form.add("_Firmware", combo(mx.FIRMWARES))
        self.tpm = form.check("_TPM 2.0, emulated (Windows 11 needs it)")
        self.menu = form.check("Show the boot _menu at start")
        self.add(note("Boot order. Devices with a check are tried from the top."))
        self.store_, self.tree, scroll = list_view("Boot order", ["Device"], toggle="Boot")
        self.add(scroll, True)
        self.enabled = Gtk.CheckButton.new_with_mnemonic("_Boot from this device")
        self.add(self.enabled)
        self.buttons(button("Move _up", lambda: self.move(-1)), button("Move do_wn", lambda: self.move(1)))
        self.add(note("Changing the firmware makes fresh UEFI variables: boot entries a system made in the "
                      "old ones are gone. Most systems still start from the disk."))
        self.tree.get_selection().connect("changed", lambda *_: self.sync_check())
        self.enabled.connect("toggled", lambda *_: self.toggle())
        self.syncing = False

    def forget_usb(self):
        from . import usbpopup
        usbpopup.forget(self.win.domain.UUIDString())
        announce(self.win, "Forgotten. Every USB device will be asked about again.")

    def sync_check(self):
        index = selected_index(self.tree)
        self.syncing = True
        self.enabled.set_sensitive(index is not None)
        if index is not None:
            self.enabled.set_active(self.store_[index][0])
        self.syncing = False

    def toggle(self):
        index = selected_index(self.tree)
        if self.syncing or index is None:
            return
        self.store_[index][0] = self.enabled.get_active()

    def move(self, step):
        index = selected_index(self.tree)
        if index is None:
            return
        other = index + step
        if not 0 <= other < len(self.store_):
            announce(self.box, "Already at the " + ("top" if step < 0 else "bottom"))
            return
        a = self.store_.get_iter(Gtk.TreePath.new_from_indices([index]))
        b = self.store_.get_iter(Gtk.TreePath.new_from_indices([other]))
        self.store_.swap(a, b)
        select_index(self.tree, other)
        announce(self.box, f"{self.store_[other][1]}, position {other + 1}")

    def load(self):
        values = mx.get_firmware(self.root)
        set_combo(self.firmware, self.win.firmware or values["firmware"])
        self.tpm.set_active(values["tpm"])
        self.menu.set_active(values["boot_menu"])
        self.store_.clear()
        for item in mx.get_boot_order(self.root):
            self.store_.append([item["enabled"], item["label"], item["key"]])
        select_index(self.tree, 0)
        self.sync_check()

    def store(self):
        choice = self.firmware.get_active_id()
        proc = mx.get_processor(self.root)
        if choice == "uefi-secure" and not (mx.arch_is_x86(proc["arch"]) and "q35" in proc["machine"]):
            raise ValueError("Secure Boot needs a 64-bit PC with the Q35 machine type.")
        if choice == "bios" and machines.needs_uefi(proc["arch"]):
            raise ValueError(f"{proc['arch']} machines need UEFI.")
        if choice != self.win.start_firmware:
            self.win.refuse("firmware")
        self.win.firmware = choice
        mx.set_tpm(self.root, self.tpm.get_active())
        mx.set_boot_menu(self.root, self.menu.get_active())
        mx.set_boot_order(self.root, [(row[2], row[0]) for row in self.store_])


# Disks -----------------------------------------------------------------

class DisksPage(Page):
    title = "Disks"
    device = "disk"

    def build(self):
        self.rows, self.tree, scroll = list_view("Disks", ["Device", "Bus", "Format", "File"])
        self.add(scroll, True)
        self.buttons(button("_Add new disk", self.add_new), button("Add _existing disk", self.add_existing),
                     button("_Remove disk", self.remove), button("_Grow disk", self.grow))
        form = self.add(Form())
        self.bus = form.add("B_us", combo(mx.DISK_BUSES))
        self.cache = form.add("_Cache", combo(mx.CACHE_MODES))
        self.discard = form.add("_Discard", combo(mx.DISCARD_MODES))
        self.readonly = form.check("Read _only")
        self.add(note("A new disk is made at once. Grow happens at once too, also when the machine is "
                      "running. Other changes apply at the next start after a full shut down. "
                      "Disks take only the space the machine has written, and grow as it writes more. "
                      "With Discard set to Give freed space back, the space of files deleted inside "
                      "the machine goes back to this computer too."))
        self.tree.get_selection().connect("changed", lambda *_: self.show_details())
        for item in (self.bus, self.cache, self.discard):
            item.connect("changed", lambda *_: self.change())
        self.readonly.connect("toggled", lambda *_: self.change())
        self.syncing = False

    def entries(self):
        return mx.list_disks(self.root, self.device)

    def target(self):
        index = selected_index(self.tree)
        return self.rows[index][-1] if index is not None else None

    def load(self, select=None):
        self.syncing = True
        self.rows.clear()
        for disk in self.entries():
            self.rows.append([disk["target"], disk["bus"], disk["format"], disk["path"] or "empty", disk["target"]])
        self.syncing = False
        index = next((i for i, row in enumerate(self.rows) if row[-1] == select), 0)
        select_index(self.tree, index)
        self.show_details()

    def show_details(self):
        if self.syncing:
            return
        target = self.target()
        disk = next((d for d in self.entries() if d["target"] == target), None)
        self.syncing = True
        for item in (self.bus, self.cache, self.discard, self.readonly):
            item.set_sensitive(disk is not None)
        if disk:
            set_combo(self.bus, disk["bus"])
            set_combo(self.cache, disk["cache"])
            set_combo(self.discard, disk["discard"])
            self.readonly.set_active(disk["readonly"])
        self.syncing = False

    def change(self):
        target = self.target()
        if self.syncing or not target:
            return
        new = mx.update_disk(self.root, target, {"bus": self.bus.get_active_id(), "cache": self.cache.get_active_id(),
                                                 "discard": self.discard.get_active_id(),
                                                 "readonly": self.readonly.get_active()})
        self.load(new)

    def default_bus(self):
        disks = mx.list_disks(self.root)
        return disks[0]["bus"] if disks else "virtio"

    def add_new(self):
        if self.blocked("disks"):
            return
        dialog = Gtk.Dialog(title="Add new disk", transient_for=self.win, modal=True)
        dialog.add_buttons("_Cancel", Gtk.ResponseType.CANCEL, "_Add", Gtk.ResponseType.OK)
        dialog.set_default_response(Gtk.ResponseType.OK)
        form = Form()
        form.set_border_width(12)
        size = form.add("_Size in GiB", spin(1, 65536, 1, 20))
        size.set_activates_default(True)
        fmt = form.add("_Format", combo(mx.DISK_FORMATS))
        bus = form.add("_Bus", combo(mx.DISK_BUSES, self.default_bus()))
        dialog.get_content_area().add(form)
        dialog.show_all()
        try:
            while dialog.run() == Gtk.ResponseType.OK:
                path = host.disks_dir() / f"{uuidlib.uuid4()}.{fmt.get_active_id()}"
                try:
                    host.create_image(path, fmt.get_active_id(), size.get_value_as_int())
                except Exception as exc:
                    error(dialog, exc)
                    continue
                self.win.created.append(str(path))
                target = mx.add_disk(self.root, str(path), fmt.get_active_id(), bus.get_active_id())
                self.load(target)
                announce(self.box, f"Disk {target} added")
                break
        finally:
            dialog.destroy()

    def add_existing(self):
        if self.blocked("disks"):
            return
        path = choose_file(self.win, "Choose a disk image", patterns=DISK_PATTERNS, folder=host.downloads_dir())
        if not path:
            return
        try:
            fmt = host.image_info(path).get("format", "raw")
        except Exception as exc:
            error(self.win, exc)
            return
        if fmt not in host.NATIVE_FORMATS:
            response = ask(self.win, f"This disk is in the {fmt} format.",
                           [("_Cancel", 0), ("_Use it as it is", 1), ("Make a QCOW2 _copy", 2)], 2,
                           "A QCOW2 copy is faster and can have snapshots. The original file is not changed.")
            if response == 2:
                target = host.disks_dir() / f"{uuidlib.uuid4()}.qcow2"
                _, exc = run_job(self.win, "Copying disk", f"Making a QCOW2 copy of {Path(path).name}.",
                                 lambda progress, cancelled: host.convert_image(path, target, "qcow2", fmt,
                                                                                progress, cancelled))
                if exc or not target.exists():
                    Path(target).unlink(missing_ok=True)
                    if exc:
                        error(self.win, exc)
                    return
                self.win.created.append(str(target))
                path, fmt = str(target), "qcow2"
            elif response != 1:
                return
        target = mx.add_disk(self.root, path, fmt, self.default_bus())
        self.load(target)
        announce(self.box, f"Disk {target} added")

    def remove(self):
        if self.blocked("disks"):
            return
        target = self.target()
        if not target:
            return
        disk = next(d for d in self.entries() if d["target"] == target)
        response = ask(self.win, f"Remove disk {target} from this machine?",
                       [("_Cancel", 0), ("Remove, _keep the file", 1), ("Remove and _delete the file", 2)], 1,
                       disk["path"])
        if response not in (1, 2):
            return
        index = selected_index(self.tree)
        path = mx.remove_disk(self.root, target)
        if response == 2 and path:
            self.win.delete_on_save.append(path)
        self.load()
        select_index(self.tree, index)
        announce(self.box, f"Disk {target} removed")

    def grow(self):
        target = self.target()
        disk = next((d for d in self.entries() if d["target"] == target), None)
        if not disk or not disk["path"]:
            return
        try:
            current = host.image_info(disk["path"]).get("virtual-size", 0) // 2 ** 30
        except Exception as exc:
            error(self.win, exc)
            return
        dialog = Gtk.Dialog(title="Grow disk", transient_for=self.win, modal=True)
        dialog.add_buttons("_Cancel", Gtk.ResponseType.CANCEL, "_Grow now", Gtk.ResponseType.OK)
        dialog.set_default_response(Gtk.ResponseType.OK)
        form = Form()
        form.set_border_width(12)
        form.add_wide(note(f"Disk {target} is {current} GiB. A disk can only grow. Afterwards make the "
                           "partition in the guest bigger too."))
        size = form.add("New _size in GiB", spin(current + 1, 65536, 1, current + 10))
        size.set_activates_default(True)
        dialog.get_content_area().add(form)
        dialog.show_all()
        response = dialog.run()
        gib = size.get_value_as_int()
        dialog.destroy()
        if response != Gtk.ResponseType.OK:
            return
        try:
            if self.win.domain.isActive():
                self.win.domain.blockResize(target, gib * 2 ** 30, libvirt.VIR_DOMAIN_BLOCK_RESIZE_BYTES)
            else:
                host.resize_image(disk["path"], gib, disk["format"])
            announce(self.box, f"Disk {target} is now {gib} GiB")
        except Exception as exc:
            error(self.win, exc)

    def store(self):
        pass


class CdromPage(DisksPage):
    title = "CD and DVD drives"
    device = "cdrom"

    def build(self):
        self.rows, self.tree, scroll = list_view("CD and DVD drives", ["Drive", "Bus", "Disc"])
        self.add(scroll, True)
        self.buttons(button("_Choose disc file", self.choose), button("_Eject", lambda: self.media(None)),
                     button("_Add drive", self.add_drive), button("_Remove drive", self.remove_drive))
        self.buttons(button("Insert _Windows drivers disc", self.drivers_disc))
        form = self.add(Form())
        self.bus = form.add("B_us", combo(mx.CDROM_BUSES))
        self.add(note("While the machine runs, Choose disc file and Eject change the disc at once. "
                      "Adding or removing a drive applies at the next start."))
        self.tree.get_selection().connect("changed", lambda *_: self.show_details())
        self.bus.connect("changed", lambda *_: self.change())
        self.syncing = False

    def load(self, select=None):
        self.syncing = True
        self.rows.clear()
        for disk in self.entries():
            self.rows.append([disk["target"], disk["bus"], disk["path"] or "empty", disk["target"]])
        self.syncing = False
        index = next((i for i, row in enumerate(self.rows) if row[-1] == select), 0)
        select_index(self.tree, index)
        self.show_details()

    def show_details(self):
        if self.syncing:
            return
        target = self.target()
        disk = next((d for d in self.entries() if d["target"] == target), None)
        self.syncing = True
        self.bus.set_sensitive(disk is not None)
        if disk:
            set_combo(self.bus, disk["bus"])
        self.syncing = False

    def change(self):
        target = self.target()
        if self.syncing or not target:
            return
        self.load(mx.update_disk(self.root, target, {"bus": self.bus.get_active_id()}))

    def choose(self):
        target = self.target()
        if not target:
            return
        path = choose_file(self.win, "Choose a disc file", patterns=ISO_PATTERNS, folder=host.downloads_dir())
        if path:
            self.media(path)

    def media(self, path):
        target = self.target()
        if not target:
            return
        if path and self.win.system:
            from . import dialogs
            path = dialogs.disc_for(self.win, self.win.conn, path)
            if not path:
                return
        mx.set_media(self.root, target, path)
        if self.win.domain.isActive():
            try:
                live = machines.live_xml(self.win.domain)
                node = mx.set_media(live, target, path)
                self.win.domain.updateDeviceFlags(mx.device_xml(node), libvirt.VIR_DOMAIN_AFFECT_LIVE)
            except (libvirt.libvirtError, KeyError) as exc:
                error(self.win, exc)
        self.load(target)
        announce(self.box, f"{Path(path).name} in drive {target}" if path else f"Drive {target} ejected")

    def drivers_disc(self):
        from . import dialogs
        target = dialogs.insert_drivers_disc(self.win, self.win.conn, self.win.domain, root=self.root)
        if target:
            self.load(target)

    def add_drive(self):
        target = mx.add_disk(self.root, None, "raw", mx.cdrom_bus(self.root), device="cdrom")
        self.load(target)
        announce(self.box, f"Drive {target} added")

    def remove_drive(self):
        target = self.target()
        if target and confirm(self.win, f"Remove drive {target}?", "_Remove"):
            mx.remove_disk(self.root, target)
            self.load()
            announce(self.box, f"Drive {target} removed")


# Network ---------------------------------------------------------------

class NetworkPage(Page):
    title = "Network"

    def build(self):
        self.rows, self.tree, scroll = list_view("Network adapters", ["Adapter", "Type", "Model", "MAC address"])
        self.add(scroll, True)
        self.buttons(button("_Add adapter", self.add_adapter), button("_Remove adapter", self.remove_adapter))
        form = self.add(Form())
        self.kind = form.add("_Type", combo(mx.NET_TYPES))
        self.source = form.add("Network or _bridge name", Gtk.Entry())
        self.model = form.add("_Model", combo(mx.NET_MODELS))
        self.mac = form.add("MAC a_ddress, empty for automatic", Gtk.Entry())
        self.link = form.check("Cable _connected")
        self.forwards, self.ftree, fscroll = list_view("Port forwarding", ["Protocol", "Port on this computer",
                                                                           "Port in the guest"])
        self.add(note("Port forwarding, with User networking with passt only: a port on this computer that "
                      "leads to a port in the guest, for example 2222 to 22 for SSH."))
        self.add(fscroll)
        self.buttons(button("Add _port forward", self.add_forward), button("Remove port _forward", self.remove_forward))
        self.add(note("A bridge needs qemu-bridge-helper set up by the system. Libvirt virtual networks "
                      "need the system libvirt service; most people want User networking."))
        self.current = None
        self.syncing = False
        self.tree.get_selection().connect("changed", lambda *_: self.selection_changed())
        for item in (self.kind, self.model):
            item.connect("changed", lambda *_: self.commit(quiet=True))
        self.link.connect("toggled", lambda *_: self.commit(quiet=True))
        for item in (self.source, self.mac):
            item.connect("focus-out-event", lambda *_: self.commit(quiet=True) and False)
            item.connect("activate", lambda *_: self.commit(quiet=True))

    def details(self):
        return {"type": self.kind.get_active_id(), "source": self.source.get_text().strip(),
                "model": self.model.get_active_id(), "mac": self.mac.get_text().strip(),
                "link": self.link.get_active(),
                "forwards": [(row[0], int(row[1]), int(row[2])) for row in self.forwards]}

    def commit(self, quiet=False):
        if self.syncing or self.current is None:
            return False
        try:
            mx.update_interface(self.root, self.current, self.details())
        except ValueError:
            if not quiet:
                raise
            return False
        self.refresh_rows()
        self.sync_sensitive()
        return False

    def refresh_rows(self):
        for index, iface in enumerate(mx.list_interfaces(self.root)):
            if index < len(self.rows):
                self.rows[index][1] = plain(mx.label(mx.NET_TYPES, iface["type"]))
                self.rows[index][2] = iface["model"]
                self.rows[index][3] = iface["mac"] or "automatic"

    def sync_sensitive(self):
        kind = self.kind.get_active_id()
        self.source.set_sensitive(kind in ("network", "bridge"))
        self.ftree.set_sensitive(kind == "passt")

    def selection_changed(self):
        if self.syncing:
            return
        if self.current is not None:
            try:
                mx.update_interface(self.root, self.current, self.details())
            except (ValueError, IndexError):
                pass
        self.current = selected_index(self.tree)
        self.show_details()

    def show_details(self):
        ifaces = mx.list_interfaces(self.root)
        iface = ifaces[self.current] if self.current is not None and self.current < len(ifaces) else None
        self.syncing = True
        for item in (self.kind, self.source, self.model, self.mac, self.link):
            item.set_sensitive(iface is not None)
        self.forwards.clear()
        if iface:
            set_combo(self.kind, iface["type"])
            self.source.set_text(iface["source"])
            set_combo(self.model, iface["model"])
            self.mac.set_text(iface["mac"])
            self.link.set_active(iface["link"])
            for proto, hostport, guest in iface["forwards"]:
                self.forwards.append([proto, str(hostport), str(guest), ""])
            self.sync_sensitive()
        self.syncing = False

    def load(self, select=0):
        self.syncing = True
        self.rows.clear()
        for index, iface in enumerate(mx.list_interfaces(self.root)):
            self.rows.append([f"Adapter {index + 1}", plain(mx.label(mx.NET_TYPES, iface["type"])),
                              iface["model"], iface["mac"] or "automatic", str(index)])
        self.current = None
        self.syncing = False
        select_index(self.tree, select)
        self.current = selected_index(self.tree)
        self.show_details()

    def store(self):
        self.commit()

    def add_adapter(self):
        self.commit(quiet=True)
        index = mx.add_interface(self.root, {"type": "user", "model": "virtio"})
        self.load(index)
        announce(self.box, f"Adapter {index + 1} added")

    def remove_adapter(self):
        if self.current is None:
            return
        if confirm(self.win, f"Remove network adapter {self.current + 1}?", "_Remove"):
            mx.remove_interface(self.root, self.current)
            self.load(max(0, self.current - 1))
            announce(self.box, "Adapter removed")

    def add_forward(self):
        if self.current is None:
            return
        if self.kind.get_active_id() != "passt":
            message(self.win, "Port forwarding needs the type User networking with passt. Choose that type first.")
            return
        dialog = Gtk.Dialog(title="Add port forward", transient_for=self.win, modal=True)
        dialog.add_buttons("_Cancel", Gtk.ResponseType.CANCEL, "_Add", Gtk.ResponseType.OK)
        dialog.set_default_response(Gtk.ResponseType.OK)
        form = Form()
        form.set_border_width(12)
        proto = form.add("_Protocol", combo([("tcp", "TCP"), ("udp", "UDP")]))
        hostport = form.add("Port on _this computer", spin(1, 65535, 1, 2222))
        guest = form.add("Port in the _guest", spin(1, 65535, 1, 22))
        for item in (hostport, guest):
            item.set_activates_default(True)
        dialog.get_content_area().add(form)
        dialog.show_all()
        if dialog.run() == Gtk.ResponseType.OK:
            if hostport.get_value_as_int() < 1024:
                message(dialog, "Ports below 1024 on this computer need system rights. Choose 1024 or higher.")
            else:
                self.forwards.append([proto.get_active_id(), str(hostport.get_value_as_int()),
                                      str(guest.get_value_as_int()), ""])
                self.commit(quiet=True)
                announce(self.box, "Port forward added")
        dialog.destroy()

    def remove_forward(self):
        index = selected_index(self.ftree)
        if index is None:
            return
        del self.forwards[index]
        self.commit(quiet=True)
        announce(self.box, "Port forward removed")


# Display ---------------------------------------------------------------

class DisplayPage(Page):
    title = "Display"

    def build(self):
        form = self.add(Form())
        self.graphics = form.add("_Screen", combo(mx.GRAPHICS))
        self.video = form.add("_Video card", combo(mx.VIDEO_MODELS))
        self.accel = form.check("_3D acceleration (VirtIO video and SPICE only, needs a graphics card)")
        self.clipboard = form.check("Share the _clipboard (SPICE only)")
        self.resize = form.check("_Resize the guest screen to fit the window")
        self.add(note("Clipboard sharing and screen resizing need the guest tools. In a Linux guest install "
                      "spice-vdagent (most desktop installers already have it). In Windows install the "
                      "virtio-win guest tools from the virtio-win disc. Without SPICE there is no sound."))

    def load(self):
        values = mx.get_display(self.root)
        set_combo(self.graphics, values["graphics"])
        set_combo(self.video, values["video"])
        self.accel.set_active(values["accel3d"])
        self.clipboard.set_active(values["clipboard"])
        self.resize.set_active(mx.mark_get(self.root, "resize-guest", "yes") == "yes")

    def store(self):
        mx.set_display(self.root, {"graphics": self.graphics.get_active_id(), "video": self.video.get_active_id(),
                                   "accel3d": self.accel.get_active(), "clipboard": self.clipboard.get_active()})
        mx.mark(self.root, resize_guest="yes" if self.resize.get_active() else "no")


# Sound -----------------------------------------------------------------

class SoundPage(Page):
    title = "Sound"

    def build(self):
        form = self.add(Form())
        self.model = form.add("Sound _card", combo(mx.SOUND_MODELS))
        self.output = form.add("Where the sound _plays", Gtk.ComboBoxText())
        self.mic = form.check("_Microphone: the guest can record from this computer (Intel HD Audio only)")
        self.add(note("Straight to this computer's sound has the least delay, for a screen reader and audio "
                      "games in the guest, and is heard also while the screen is closed. Through the screen "
                      "window, the sound is heard only while the guest screen is open. Intel HD Audio works "
                      "with almost every system."))
        self.model.connect("changed", lambda *_: self.mic.set_sensitive(self.model.get_active_id() in mx.HDA_MODELS))

    def load(self):
        values = mx.get_sound(self.root)
        arch = mx.get_processor(self.root)["arch"]
        self.local = machines.local_audio(arch)
        backend = values["backend"] or (self.local[0] if self.local else "pipewire")
        name_ = "PipeWire" if backend == "pipewire" else "PulseAudio"
        text = f"Straight to this computer's sound ({name_}), lowest delay"
        if not self.local and values["output"] != "local":
            text += ", no sound server found now"
        self.output.remove_all()
        self.output.append("local", text)
        self.output.append("spice", mx.label(mx.SOUND_OUTPUTS, "spice"))
        self.output.set_active_id(values["output"])
        self.loaded = values
        set_combo(self.model, values["model"])
        self.mic.set_active(values["microphone"])
        self.mic.set_sensitive(values["model"] in mx.HDA_MODELS)

    def store(self):
        values = {"model": self.model.get_active_id(), "microphone": self.mic.get_active()}
        output = self.output.get_active_id()
        # A machine keeps where its sound goes unless that was changed here.
        if output != self.loaded["output"]:
            if output == "local" and self.win.system:
                raise ValueError("A machine in the system libvirt runs as another user, so its sound cannot go "
                                 "straight to your own sound. Keep it through the screen window.")
            backend, runtime = self.local or ("pipewire", None)
            values.update(output=output, backend=backend,
                          runtime_dir=runtime or os.environ.get("XDG_RUNTIME_DIR"))
        mx.set_sound(self.root, values)


# USB -------------------------------------------------------------------

class UsbPage(Page):
    title = "USB"

    def build(self):
        form = self.add(Form())
        self.controller = form.add("USB _controller", combo(mx.USB_CONTROLLERS))
        self.redirect = form.check("Allow sending USB devices to the guest from the screen _window (SPICE)")
        self.rows, self.tree, scroll = list_view("USB devices of this computer", ["Device", "ID"], toggle="Passed")
        self.add(note("Pass USB devices of this computer to the guest whenever it runs:"))
        self.add(scroll, True)
        self.enabled = Gtk.CheckButton.new_with_mnemonic("_Pass this device to the guest")
        self.add(self.enabled)
        self.add(note("A passed through device that is not plugged in is left out: the machine starts "
                      "without it and says so. Passing a device through needs write access to it "
                      "(/dev/bus/usb); without it the machine is not started, and the message says which "
                      "device and the udev rule that allows it."))
        self.add(note("A USB device plugged in while this machine's screen is open is offered to it in a "
                      "small window. A device you chose to always connect is also connected when the screen "
                      "opens, if it is plugged in already. Up to four devices can be sent from the screen at "
                      "once. Answers you chose to remember can be forgotten here."))
        self.buttons(button("_Forget remembered answers for plugged in devices", self.forget_usb))
        self.tree.get_selection().connect("changed", lambda *_: self.sync_check())
        self.enabled.connect("toggled", lambda *_: self.toggle())
        self.syncing = False

    def forget_usb(self):
        from . import usbpopup
        usbpopup.forget(self.win.domain.UUIDString())
        announce(self.win, "Forgotten. Every USB device will be asked about again.")

    def sync_check(self):
        index = selected_index(self.tree)
        self.syncing = True
        self.enabled.set_sensitive(index is not None)
        if index is not None:
            self.enabled.set_active(self.rows[index][0])
        self.syncing = False

    def toggle(self):
        index = selected_index(self.tree)
        if not self.syncing and index is not None:
            self.rows[index][0] = self.enabled.get_active()

    def load(self):
        values = mx.get_usb(self.root)
        set_combo(self.controller, values["controller"])
        self.redirect.set_active(values["redirect"])
        chosen = {(v.replace("0x", ""), p.replace("0x", "")) for v, p in values["hostdevs"]}
        self.rows.clear()
        seen = set()
        for dev in host.usb_devices():
            key = (dev["vendor"], dev["product"])
            if key in seen:
                continue
            seen.add(key)
            self.rows.append([key in chosen, dev["name"], f"{key[0]}:{key[1]}", f"{key[0]}:{key[1]}"])
        for key in chosen - seen:
            self.rows.append([True, "Not plugged in now", f"{key[0]}:{key[1]}", f"{key[0]}:{key[1]}"])
        select_index(self.tree, 0)
        self.sync_check()

    def store(self):
        hostdevs = [tuple(row[3].split(":")) for row in self.rows if row[0]]
        mx.set_usb(self.root, {"controller": self.controller.get_active_id(), "redirect": self.redirect.get_active(),
                               "hostdevs": hostdevs})


# Shared folders --------------------------------------------------------

class SharesPage(Page):
    title = "Shared folders"

    def build(self):
        self.rows, self.tree, scroll = list_view("Shared folders", ["Folder", "Share name", "Type", "Read only"])
        self.add(scroll, True)
        self.buttons(button("_Add shared folder", self.add_share), button("_Remove shared folder", self.remove))
        self.add(note("In a Linux guest: sudo mount -t virtiofs NAME /mnt, or for 9p: "
                      "sudo mount -t 9p -o trans=virtio NAME /mnt. In Windows choose virtiofs: once the "
                      "machine runs and its guest agent answers, Windows downloads and installs WinFsp, and "
                      "the virtio-win guest tools if they are missing, by itself, starts the VirtIO-FS service, and each folder "
                      "becomes a drive, from Z: down. You hear when it is ready.",
                      focusable=True))

    def load(self, select=0):
        self.rows.clear()
        for fs in mx.list_filesystems(self.root):
            self.rows.append([fs["source"], fs["target"], fs["driver"], "yes" if fs["readonly"] else "no", ""])
        select_index(self.tree, select)

    def add_share(self):
        if self.blocked("shared folders"):
            return
        dialog = Gtk.Dialog(title="Add shared folder", transient_for=self.win, modal=True)
        dialog.add_buttons("_Cancel", Gtk.ResponseType.CANCEL, "_Add", Gtk.ResponseType.OK)
        dialog.set_default_response(Gtk.ResponseType.OK)
        form = Form()
        form.set_border_width(12)
        folder = Gtk.Entry(activates_default=True, text=str(Path.home() / "Public"))

        def browse():
            path = choose_file(dialog, "Choose a folder to share", Gtk.FileChooserAction.SELECT_FOLDER,
                               folder=Path.home())
            if path:
                folder.set_text(path)
                if not share.get_text():
                    share.set_text(mx.re.sub(r"[^A-Za-z0-9_.-]", "", Path(path).name)[:36] or "share")
        form.add("_Folder", folder, button("_Browse", browse))
        share = form.add("_Share name", Gtk.Entry(activates_default=True, text="share"))
        driver = form.add("_Type", combo(mx.FS_DRIVERS))
        readonly = form.check("Read _only: the guest cannot change files")
        dialog.get_content_area().add(form)
        dialog.show_all()
        while dialog.run() == Gtk.ResponseType.OK:
            try:
                path = Path(folder.get_text().strip()).expanduser()
                if not path.is_dir():
                    raise ValueError("Choose a folder that exists.")
                binary = host.find_virtiofsd() if driver.get_active_id() == "virtiofs" else None
                if driver.get_active_id() == "virtiofs" and not binary:
                    raise ValueError("virtiofsd is not installed. Choose 9p, or install virtiofsd.")
                shared = mx.add_filesystem(self.root, str(path.resolve()), share.get_text().strip(),
                                           driver.get_active_id(), readonly.get_active(), binary)
                self.load(len(self.rows))
                if shared:
                    message(dialog, "Shared memory was turned on in Memory, because virtiofs needs it.")
                announce(self.box, "Shared folder added")
                break
            except ValueError as exc:
                error(dialog, exc)
        dialog.destroy()

    def remove(self):
        if self.blocked("shared folders"):
            return
        index = selected_index(self.tree)
        if index is not None and confirm(self.win, f"Stop sharing {self.rows[index][0]}?", "_Remove",
                                         "The folder itself is not changed."):
            mx.remove_filesystem(self.root, index)
            self.load(max(0, index - 1))
            announce(self.box, "Shared folder removed")


# Other devices ---------------------------------------------------------

class OtherPage(Page):
    title = "Other devices"

    def build(self):
        form = self.add(Form())
        self.serial = form.check("_Serial console (for the text console)")
        self.agent = form.check("QEMU _guest agent channel (address and clean shut down)")
        self.spice = form.check("SPICE _agent channel (clipboard and screen size)")
        self.rng = form.check("_Random number generator")
        self.tablet = form.check("_Tablet, so the mouse follows the pointer")
        self.keyboard = form.check("USB _keyboard")
        self.watchdog = form.add("_Watchdog", combo(mx.WATCHDOG_MODELS))
        self.action = form.add("Watchdog a_ction", combo(mx.WATCHDOG_ACTIONS))
        self.add(heading("PCI passthrough"))
        self.add(note("Warning: passing a PCI device (a graphics card, a network card) through takes it away "
                      "from this computer while the machine runs. It needs IOMMU turned on in the firmware "
                      "and the kernel, the device bound to vfio-pci, and usually system rights. "
                      "Choose only if you know what this means." +
                      ("" if host.iommu_enabled() else " IOMMU is not on on this computer now."),
                      focusable=True))
        self.rows, self.tree, scroll = list_view("PCI devices of this computer", ["Device", "Address", "IOMMU group"],
                                                 toggle="Passed")
        self.add(scroll, True)
        self.enabled = Gtk.CheckButton.new_with_mnemonic("_Pass this PCI device to the guest")
        self.add(self.enabled)
        self.tree.get_selection().connect("changed", lambda *_: self.sync_check())
        self.enabled.connect("toggled", lambda *_: self.toggle())
        self.syncing = False

    sync_check = UsbPage.sync_check
    toggle = UsbPage.toggle

    def load(self):
        values = mx.get_other(self.root)
        self.serial.set_active(values["serial"])
        self.agent.set_active(values["guest_agent"])
        self.spice.set_active(values["spice_agent"])
        self.rng.set_active(values["rng"])
        self.tablet.set_active(values["tablet"])
        self.keyboard.set_active(values["keyboard"])
        set_combo(self.watchdog, values["watchdog"])
        set_combo(self.action, values["watchdog_action"])
        chosen = set(mx.list_pci_hostdevs(self.root))
        self.rows.clear()
        for dev in host.pci_devices():
            self.rows.append([dev["address"] in chosen, dev["name"], dev["address"], dev["group"] or "none",
                              dev["address"]])
            chosen.discard(dev["address"])
        for address in sorted(chosen):
            self.rows.append([True, "Not found on this computer", address, "", address])
        select_index(self.tree, 0)
        self.sync_check()

    def store(self):
        mx.set_other(self.root, {"serial": self.serial.get_active(), "guest_agent": self.agent.get_active(),
                                 "spice_agent": self.spice.get_active(), "rng": self.rng.get_active(),
                                 "tablet": self.tablet.get_active(), "keyboard": self.keyboard.get_active(),
                                 "watchdog": self.watchdog.get_active_id(),
                                 "watchdog_action": self.action.get_active_id()})
        new = [row[4] for row in self.rows if row[0]]
        if new and new != mx.list_pci_hostdevs(self.root):
            if not confirm(self.win, "Pass the chosen PCI devices to the guest?", "_Pass them",
                           "This computer loses them while the machine runs."):
                raise ValueError("PCI passthrough not changed.")
        mx.set_pci_hostdevs(self.root, new)


PAGES = [GeneralPage, ProcessorPage, MemoryPage, FirmwarePage, DisksPage, CdromPage, NetworkPage,
         DisplayPage, SoundPage, UsbPage, SharesPage, OtherPage]


class SettingsWindow(Gtk.Dialog):
    def __init__(self, parent, conn, domain):
        super().__init__(title=f"{domain.name()} settings", transient_for=parent, modal=True)
        self.conn = conn
        self.domain = domain
        self.running = domain.isActive()
        # "session": this person's own; "vmctl" or "system": in the system
        # libvirt, whose QEMU cannot read a home folder.
        self.kind = machines.kind_of(domain)
        self.system = self.kind != "session"
        self.root = machines.inactive_xml(domain)
        mx.normalize_boot(self.root)
        self.before = mx.copy(self.root)
        self.new_name = domain.name()
        try:
            self.autostart = bool(domain.autostart())
        except libvirt.libvirtError:
            self.autostart = False
        self.start_firmware = mx.get_firmware(self.root)["firmware"]
        self.firmware = None
        self.platform_changed = False
        self.created = []
        self.delete_on_save = []
        self._caps = None
        self.saved = None
        self.set_default_size(920, 640)
        # No letter keys on these two: the pages need every letter.
        # Escape cancels, Control+S saves.
        self.add_buttons("Cancel", Gtk.ResponseType.CANCEL, "Save (Control+S)", Gtk.ResponseType.OK)
        self.set_default_response(Gtk.ResponseType.OK)
        keys = Gtk.AccelGroup()
        keys.connect(Gdk.KEY_s, Gdk.ModifierType.CONTROL_MASK, 0,
                     lambda *_: self.response(Gtk.ResponseType.OK) or True)
        self.add_accel_group(keys)
        area = self.get_content_area()
        self.running_note = None
        texts = []
        if self.kind == "vmctl":
            texts.append("vmctl manages this machine. Its name, firmware, architecture, disks and shared folders "
                         "are changed with vmctl; here you can change the rest.")
        elif self.system:
            texts.append("This machine is in the system libvirt. Its name, firmware, architecture, disks and "
                         "shared folders are not changed here.")
        if self.running:
            texts.append("The machine is running. Changes you save take effect after it is shut down and started "
                         "again. CD and DVD discs and growing a disk work at once.")
        if texts:
            self.running_note = note(" ".join(texts), focusable=True)
            area.add(self.running_note)
        paned = Gtk.Paned()
        area.pack_start(paned, True, True, 0)
        self.categories = Gtk.ListBox()
        self.categories.set_selection_mode(Gtk.SelectionMode.BROWSE)
        name(self.categories, "Settings categories")
        side = Gtk.ScrolledWindow()
        side.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        side.set_size_request(200, -1)
        side.add(self.categories)
        paned.pack1(side, False, False)
        self.stack = Gtk.Stack()
        paned.pack2(self.stack, True, False)
        self.pages = []
        for cls in PAGES:
            page = cls(self)
            self.pages.append(page)
            scroll = Gtk.ScrolledWindow()
            scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
            scroll.add(page.box)
            self.stack.add_named(scroll, cls.__name__)
            row = Gtk.ListBoxRow()
            row.add(Gtk.Label(label=page.title, xalign=0, margin=6))
            self.categories.add(row)
        self.current = None
        self.categories.connect("row-selected", self.on_row)
        # Tab goes round in a fixed circle, as in Sona Manager: the
        # categories, the chosen category's page, then Cancel and Save, and
        # back to the categories. Control+Page Down and Control+Page Up go
        # to the next and the previous category.
        self.connect("key-press-event", self.on_key)
        self.show_all()
        self.categories.select_row(self.categories.get_row_at_index(0))
        self.categories.get_row_at_index(0).grab_focus()

    def page_box(self):
        return self.pages[self.current].box if self.current is not None else None

    def inside(self, widget, container):
        while widget is not None:
            if widget is container:
                return True
            widget = widget.get_parent()
        return False

    def focus_categories(self):
        row = self.categories.get_selected_row() or self.categories.get_row_at_index(0)
        if row is not None:
            row.grab_focus()

    def focus_page(self, back=False):
        box = self.page_box()
        direction = Gtk.DirectionType.TAB_BACKWARD if back else Gtk.DirectionType.TAB_FORWARD
        return box is not None and box.child_focus(direction)

    def focus_buttons(self, back=False):
        buttons = [b for b in self.get_action_area().get_children() if b.get_visible() and b.get_sensitive()]
        if not buttons:
            return False
        (buttons[-1] if back else buttons[0]).grab_focus()
        return True

    def step_category(self, step):
        count = len(self.pages)
        index = ((self.current or 0) + step) % count
        row = self.categories.get_row_at_index(index)
        self.categories.select_row(row)
        if self.current == index:
            row.grab_focus()

    def on_key(self, _, event):
        key = Gdk.keyval_name(event.keyval)
        control = bool(event.state & Gdk.ModifierType.CONTROL_MASK)
        alt = bool(event.state & Gdk.ModifierType.MOD1_MASK)
        if control and not alt and key in ("Page_Down", "Page_Up", "KP_Page_Down", "KP_Page_Up", "Next", "Prior"):
            self.step_category(1 if key in ("Page_Down", "KP_Page_Down", "Next") else -1)
            return True
        if key not in ("Tab", "ISO_Left_Tab", "KP_Tab") or control or alt:
            return False
        back = key == "ISO_Left_Tab" or bool(event.state & Gdk.ModifierType.SHIFT_MASK)
        focus = self.get_focus()
        box = self.page_box()
        # The circle: [note], categories, page, buttons.
        if self.running_note is not None and focus is self.running_note:
            if back:
                return self.focus_buttons(back=True)
            self.focus_categories()
            return True
        if self.inside(focus, self.categories):
            if back:
                if self.running_note is not None:
                    self.running_note.grab_focus()
                    return True
                return self.focus_buttons(back=True)
            return self.focus_page() or self.focus_buttons()
        if box is not None and self.inside(focus, box):
            direction = Gtk.DirectionType.TAB_BACKWARD if back else Gtk.DirectionType.TAB_FORWARD
            if box.child_focus(direction):
                return True
            if back:
                self.focus_categories()
                return True
            return self.focus_buttons()
        if self.inside(focus, self.get_action_area()):
            buttons = [b for b in self.get_action_area().get_children() if b.get_visible() and b.get_sensitive()]
            here = buttons.index(focus) if focus in buttons else 0
            if back and here == 0:
                if not self.focus_page(back=True):
                    self.focus_categories()
                return True
            if not back and here == len(buttons) - 1:
                if self.running_note is not None:
                    self.running_note.grab_focus()
                else:
                    self.focus_categories()
                return True
            buttons[here + (-1 if back else 1)].grab_focus()
            return True
        # Anywhere else (should not happen): back to the categories.
        self.focus_categories()
        return True

    def capabilities(self):
        if self._caps is None:
            try:
                self._caps = self.conn.getCapabilities()
            except libvirt.libvirtError:
                self._caps = ""
        return self._caps

    def on_row(self, _, row):
        if row is None:
            return
        index = row.get_index()
        if self.current is not None and index != self.current:
            try:
                self.pages[self.current].store()
            except ValueError as exc:
                error(self, exc)
                back = self.categories.get_row_at_index(self.current)
                self.categories.select_row(back)
                back.grab_focus()
                return
        self.current = index
        page = self.pages[index]
        page.load()
        self.stack.set_visible_child_name(type(page).__name__)

    def refuse(self, what):
        """For machines in the system libvirt: a plain error, else None."""
        if not self.system:
            return
        who = "vmctl" if self.kind == "vmctl" else "the system libvirt's own tools"
        raise ValueError(f"The {what} of {self.domain.name()} is changed with {who}, not here.")

    def save(self):
        self.pages[self.current].store()
        new_name = self.new_name
        if new_name != self.domain.name() and self.running:
            raise ValueError("Shut the machine down to rename it.")
        if new_name != self.domain.name() and machines.name_taken(self.conn, new_name):
            raise ValueError(f"There is already a machine named {new_name}.")
        choice = self.firmware or self.start_firmware
        if choice != self.start_firmware or self.platform_changed:
            machines.apply_firmware(self.root, choice, self.running)
        if self.kind == "session" and winshares.needs_setup(self.before, self.root):
            # Windows downloads and starts what the folders need by itself,
            # once the machine runs and its guest agent answers (app.py).
            winshares.set_pending(self.root)
        domain = machines.define(self.conn, self.root)
        if new_name != domain.name():
            machines.rename(domain, new_name)
            domain = self.conn.lookupByUUIDString(self.root.findtext("uuid"))
        if bool(domain.autostart()) != self.autostart:
            domain.setAutostart(int(self.autostart))
        if self.delete_on_save and self.running:
            message(self, "The removed disk files were kept, because the machine still uses them until it "
                          "shuts down: " + ", ".join(self.delete_on_save))
        else:
            for path in self.delete_on_save:
                if not machines.used_elsewhere(self.conn, domain, path):
                    Path(path).unlink(missing_ok=True)
        self.created = []
        self.saved = domain
        return domain

    def run_settings(self):
        while True:
            response = self.run()
            if response != Gtk.ResponseType.OK:
                for path in self.created:
                    Path(path).unlink(missing_ok=True)
                break
            try:
                self.save()
                if self.running:
                    message(self, "Saved. The changes take effect after the machine is shut down and started again.")
                break
            except (ValueError, OSError, libvirt.libvirtError) as exc:
                error(self, exc)
        self.destroy()
        return self.saved
