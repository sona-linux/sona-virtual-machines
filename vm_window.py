#!/usr/bin/env python3
import os
import subprocess
import sys
import uuid
from pathlib import Path
from xml.etree import ElementTree as ET

import gi
import libvirt

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("SpiceClientGLib", "2.0")
gi.require_version("SpiceClientGtk", "3.0")
from gi.repository import Gdk, Gio, GLib, GObject, Gtk, SpiceClientGLib as Spice, SpiceClientGtk

APP = "Sona Virtual Machines"
URI = "qemu:///session"
MARKER = "{urn:sona:virtual-machines}machine"
QEMU = "@qemu@"
QEMU_IMG = "@qemu-img@"
MINT = "Linux Mint 27 MATE Beta"
MINT_ISO = Path.home() / "Downloads/linuxmint-27-mate-64bit-beta.iso"
STATES = {libvirt.VIR_DOMAIN_RUNNING: "Running", libvirt.VIR_DOMAIN_SHUTOFF: "Powered off",
          libvirt.VIR_DOMAIN_PAUSED: "Paused", libvirt.VIR_DOMAIN_SHUTDOWN: "Shutting down",
          libvirt.VIR_DOMAIN_CRASHED: "Crashed", libvirt.VIR_DOMAIN_PMSUSPENDED: "Suspended"}


def create_vm(conn, name, iso, ram, cores, size):
    name = name.strip()
    if not name or "/" in name or any(ord(char) < 32 for char in name):
        raise ValueError("Enter a machine name without slashes or control characters.")
    if not iso or not Path(iso).is_file():
        raise ValueError("Choose an installer ISO file.")
    identifier = str(uuid.uuid4())
    root = Path(GLib.get_user_data_dir()) / "sona-virtual-machines" / "disks"
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    disk = root / (identifier + ".qcow2")
    xml = ET.fromstring("""
    <domain><name/><uuid/><metadata/><memory unit="MiB"/><vcpu/>
      <os><type arch="x86_64" machine="q35">hvm</type><boot dev="hd"/><boot dev="cdrom"/></os>
      <features><acpi/><apic/></features><clock offset="utc"/>
      <devices><emulator/>
        <disk type="file" device="disk"><driver name="qemu" type="qcow2"/><source/><target dev="vda" bus="virtio"/></disk>
        <disk type="file" device="cdrom"><driver name="qemu" type="raw"/><source/><target dev="sda" bus="sata"/><readonly/></disk>
        <interface type="user"><model type="virtio"/></interface><input type="tablet" bus="usb"/>
        <graphics type="spice"><listen type="socket"/></graphics><video><model type="virtio"/></video>
        <sound model="ich9"><codec type="output"/><audio id="1"/></sound><audio id="1" type="spice"/>
      </devices>
    </domain>""")
    xml.set("type", "kvm" if os.access("/dev/kvm", os.R_OK | os.W_OK) else "qemu")
    if xml.get("type") == "kvm":
        ET.SubElement(xml, "cpu", mode="host-passthrough")
    xml.find("name").text = name
    xml.find("uuid").text = identifier
    ET.SubElement(xml.find("metadata"), MARKER)
    xml.find("memory").text = str(ram)
    xml.find("vcpu").text = str(cores)
    xml.find("devices/emulator").text = QEMU
    xml.find("devices/disk[@device='disk']/source").set("file", str(disk))
    xml.find("devices/disk[@device='cdrom']/source").set("file", str(Path(iso).resolve()))
    try:
        subprocess.run([QEMU_IMG, "create", "-q", "-f", "qcow2", str(disk), f"{size}G"],
                       check=True, capture_output=True, text=True)
        return conn.defineXML(ET.tostring(xml, encoding="unicode"))
    except Exception:
        disk.unlink(missing_ok=True)
        raise


def inactive_xml(domain):
    return ET.fromstring(domain.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE))


def button(label, action):
    item = Gtk.Button.new_with_mnemonic(label)
    item.connect("clicked", lambda _: action())
    return item


def error(parent, message):
    dialog = Gtk.MessageDialog(transient_for=parent, modal=True, message_type=Gtk.MessageType.ERROR,
                               buttons=Gtk.ButtonsType.CLOSE, text=str(message))
    dialog.run()
    dialog.destroy()


class Window(Gtk.ApplicationWindow):
    def __init__(self, app, conn):
        super().__init__(application=app, title=APP)
        self.conn = conn
        self.session = self.display = self.audio = None
        self.set_default_size(800, 560)
        self.stack = Gtk.Stack()
        self.add(self.stack)
        self.library = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10, margin=12)
        self.stack.add_named(self.library, "library")
        self.rows = Gtk.ListStore(str, str, str)
        self.tree = Gtk.TreeView(model=self.rows)
        self.tree.get_accessible().set_name("Virtual machines")
        for index, title in enumerate(("Machine", "Status")):
            self.tree.append_column(Gtk.TreeViewColumn(title, Gtk.CellRendererText(), text=index))
        scroll = Gtk.ScrolledWindow()
        scroll.add(self.tree)
        self.library.pack_start(scroll, True, True, 0)
        actions = Gtk.Box(spacing=6)
        self.library.pack_start(actions, False, False, 0)
        self.open_button = button("_Start", self.open_guest)
        self.edit_button = button("S_ettings", lambda: self.form(self.selected()))
        self.stop_button = button("Shut _down", self.shutdown)
        for item in (self.open_button, button("_New", lambda: self.form(None)), self.edit_button, self.stop_button):
            actions.add(item)
        self.tree.get_selection().connect("changed", lambda *_: self.buttons())
        self.tree.connect("row-activated", lambda *_: self.open_guest())
        self.library.add(Gtk.Label(label="Press Enter to open a machine. In the guest, press Shift+F12 to return.", xalign=0))
        self.guest = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.stack.add_named(self.guest, "guest")
        self.guest.pack_start(button("Return to _machines (Shift+F12)", self.leave_guest), False, False, 0)
        self.connect("key-press-event", self.on_key)
        self.connect("destroy", self.on_destroy)
        self.refresh()
        self.tree.grab_focus()
        self.timer = GLib.timeout_add_seconds(2, self.poll)

    def selected(self):
        model, it = self.tree.get_selection().get_selected()
        return self.conn.lookupByUUIDString(model[it][2]) if it is not None else None

    def refresh(self, select=None):
        model, it = self.tree.get_selection().get_selected()
        previous = select or (model[it][2] if it is not None else None)
        entries = []
        for domain in self.conn.listAllDomains():
            if inactive_xml(domain).find("metadata/" + MARKER) is not None:
                entries.append((domain.name(), STATES.get(domain.state()[0], "Busy"), domain.UUIDString()))
        entries.sort(key=lambda row: row[0].casefold())
        if entries != [tuple(row) for row in self.rows]:
            self.rows.clear()
            for entry in entries:
                self.rows.append(entry)
        if entries:
            index = next((i for i, row in enumerate(entries) if row[2] == previous), 0)
            cursor, _ = self.tree.get_cursor()
            path = Gtk.TreePath.new_from_indices([index])
            if cursor is None or cursor.compare(path) != 0:
                self.tree.set_cursor(path)
        self.buttons()

    def poll(self):
        try:
            self.refresh()
        except libvirt.libvirtError as exc:
            error(self, exc)
            return False
        return True

    def buttons(self):
        model, it = self.tree.get_selection().get_selected()
        state = model[it][1] if it is not None else ""
        self.open_button.set_label("_Open guest" if state == "Running" else "_Start")
        self.open_button.set_sensitive(state in ("Running", "Powered off"))
        self.edit_button.set_sensitive(state == "Powered off")
        self.stop_button.set_sensitive(state == "Running")

    def announce(self, text):
        obj = self.get_accessible()
        if GObject.signal_lookup("announcement", obj.__gtype__):
            obj.emit("announcement", text)

    def form(self, domain):
        dialog = Gtk.Dialog(title="Machine settings" if domain else "New virtual machine", transient_for=self, modal=True)
        dialog.add_buttons("Cancel", Gtk.ResponseType.CANCEL, "_Save" if domain else "_Create", Gtk.ResponseType.OK)
        grid = Gtk.Grid(column_spacing=12, row_spacing=8, margin=12)
        dialog.get_content_area().add(grid)
        def field(title, control):
            label = Gtk.Label.new_with_mnemonic(title)
            label.set_xalign(0)
            label.set_mnemonic_widget(control)
            grid.attach_next_to(label, None, Gtk.PositionType.BOTTOM, 1, 1)
            grid.attach_next_to(control, label, Gtk.PositionType.RIGHT, 1, 1)
            return control
        name = field("_Name", Gtk.Entry(activates_default=True))
        iso_path = field("Installer _ISO", Gtk.Entry(activates_default=True))
        iso_path.set_width_chars(34)
        iso_filter = Gtk.FileFilter()
        iso_filter.set_name("ISO images")
        iso_filter.add_pattern("*.[iI][sS][oO]")
        def browse():
            chooser = Gtk.FileChooserDialog(title="Choose an installer ISO", transient_for=dialog,
                                            action=Gtk.FileChooserAction.OPEN)
            chooser.add_buttons("_Cancel", Gtk.ResponseType.CANCEL, "_Open", Gtk.ResponseType.OK)
            chooser.add_filter(iso_filter)
            if iso_path.get_text() and Path(iso_path.get_text()).is_file():
                chooser.set_filename(iso_path.get_text())
            else:
                downloads = GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_DOWNLOAD)
                if downloads and Path(downloads).is_dir():
                    chooser.set_current_folder(downloads)
            if chooser.run() == Gtk.ResponseType.OK:
                iso_path.set_text(chooser.get_filename())
            chooser.destroy()
        grid.attach_next_to(button("_Browse", browse), iso_path, Gtk.PositionType.RIGHT, 1, 1)
        ram = field("_Memory in MiB", Gtk.SpinButton.new_with_range(512, 65536, 256))
        cores = field("CPU _cores", Gtk.SpinButton.new_with_range(1, 64, 1))
        if domain:
            xml = inactive_xml(domain)
            name.set_text(domain.name())
            name.set_editable(False)
            ram.set_value(domain.info()[1] // 1024)
            cores.set_value(int(xml.findtext("vcpu")))
            cd = xml.find("devices/disk[@device='cdrom']")
            src = cd.find("source")
            if src is not None and src.get("file"):
                iso_path.set_text(src.get("file"))
            eject = Gtk.CheckButton.new_with_mnemonic("_Eject installer")
            grid.attach_next_to(eject, None, Gtk.PositionType.BOTTOM, 2, 1)
        else:
            size = field("_Disk size in GiB", Gtk.SpinButton.new_with_range(5, 2048, 5))
            size.set_value(40)
            ram.set_value(4096)
            cores.set_value(2)
        dialog.set_default_response(Gtk.ResponseType.OK)
        dialog.show_all()
        while dialog.run() == Gtk.ResponseType.OK:
            try:
                path_text = iso_path.get_text().strip()
                iso = str(Path(path_text).expanduser().resolve()) if path_text else ""
                if iso and not (domain and eject.get_active()) and not Path(iso).is_file():
                    raise ValueError("The installer ISO could not be found.")
                if domain:
                    if domain.isActive():
                        raise ValueError("Shut down the machine before changing its settings.")
                    for tag in ("memory", "currentMemory"):
                        node = xml.find(tag)
                        if node is not None:
                            node.set("unit", "MiB")
                            node.text = str(ram.get_value_as_int())
                    xml.find("vcpu").text = str(cores.get_value_as_int())
                    old = cd.find("source")
                    if old is not None:
                        cd.remove(old)
                    if not eject.get_active() and iso:
                        ET.SubElement(cd, "source", file=iso)
                    saved = self.conn.defineXML(ET.tostring(xml, encoding="unicode"))
                else:
                    saved = create_vm(self.conn, name.get_text(), iso, ram.get_value_as_int(),
                                      cores.get_value_as_int(), size.get_value_as_int())
                self.refresh(saved.UUIDString())
                break
            except (OSError, ValueError, libvirt.libvirtError, subprocess.CalledProcessError) as exc:
                error(dialog, getattr(exc, "stderr", None) or exc)
        dialog.destroy()
        self.tree.grab_focus()

    def open_guest(self):
        try:
            domain = self.selected()
            if domain is None:
                return
            if not domain.isActive():
                domain.create()
            xml = ET.fromstring(domain.XMLDesc(0))
            sock = xml.find("devices/graphics/listen").get("socket")
            if not sock:
                raise ValueError("The guest display socket is unavailable.")
            session = Spice.Session()
            self.session = session
            session.set_property("unix-path", sock)
            SpiceClientGtk.GtkSession.get(session).set_property("auto-clipboard", False)
            GObject.Object.connect(session, "channel-new", self.new_channel)
            self.stack.set_visible_child_name("guest")
            self.set_title(f"{domain.name()} — {APP}")
            if not session.connect():
                raise ValueError("Could not connect to the guest display.")
        except (libvirt.libvirtError, ValueError, GLib.Error) as exc:
            self.leave_guest()
            error(self, exc)

    def new_channel(self, session, channel):
        if session != self.session:
            return
        if isinstance(channel, Spice.MainChannel):
            GObject.Object.connect(channel, "channel-event", self.channel_event, session)
        elif isinstance(channel, Spice.DisplayChannel) and self.display is None:
            self.display = SpiceClientGtk.Display.new(session, channel.get_property("channel-id"))
            self.display.get_accessible().set_name("Guest screen. Shift+F12 returns to the machine list.")
            self.display.set_property("scaling", True)
            self.guest.pack_end(self.display, True, True, 0)
            self.display.show()
            self.display.grab_focus()
            self.announce("Guest screen. Shift plus F12 returns to virtual machines.")
        elif isinstance(channel, Spice.PlaybackChannel):
            self.audio = Spice.Audio.get(session, None)

    def channel_event(self, channel, event, session):
        if session != self.session or event == Spice.ChannelEvent.OPENED:
            return
        if event == Spice.ChannelEvent.CLOSED or "error" in event.value_nick:
            self.leave_guest()
            if "error" in event.value_nick:
                error(self, f"Guest display disconnected ({event.value_nick}).")

    def on_key(self, _, event):
        if self.session and event.keyval == Gdk.KEY_F12 and event.state & Gdk.ModifierType.SHIFT_MASK:
            self.leave_guest()
            return True
        return False

    def leave_guest(self):
        session, self.session = self.session, None
        self.stack.set_visible_child_name("library")
        self.set_title(APP)
        if self.display:
            self.display.destroy()
            self.display = None
        if session:
            session.disconnect()
        self.audio = None
        self.refresh()
        self.tree.grab_focus()
        self.announce("Virtual machines")

    def shutdown(self):
        try:
            domain = self.selected()
            if domain and domain.isActive():
                domain.shutdown()
                self.announce("Shutdown requested")
        except libvirt.libvirtError as exc:
            error(self, exc)

    def on_destroy(self, *_):
        GLib.source_remove(self.timer)
        session, self.session = self.session, None
        if session:
            session.disconnect()
        self.conn.close()


def main():
    libvirt.registerErrorHandler(lambda *_: None, None)
    if len(sys.argv) == 2 and sys.argv[1] == "--prepare-mint":
        conn = libvirt.open(URI)
        try:
            for domain in conn.listAllDomains():
                if domain.name() == MINT and inactive_xml(domain).find("metadata/" + MARKER) is not None:
                    return 0
            create_vm(conn, MINT, str(MINT_ISO), 4096, 2, 40)
        finally:
            conn.close()
        return 0
    app = Gtk.Application(application_id="org.sona.VirtualMachines", flags=Gio.ApplicationFlags.FLAGS_NONE)
    def activate(app):
        if app.get_active_window():
            app.get_active_window().present()
            return
        try:
            window = Window(app, libvirt.open(URI))
            window.show_all()
            window.tree.grab_focus()
        except (libvirt.libvirtError, OSError) as exc:
            error(None, exc)
    app.connect("activate", activate)
    return app.run(sys.argv)


if __name__ == "__main__":
    sys.exit(main())
