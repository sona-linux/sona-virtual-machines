"""The main window: the machine list with its menus, the guest screen
(SPICE or VNC) and the text console (the guest's serial console)."""
import os
import signal
import socket
import sys
import traceback

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, Gio, GLib, GObject, Gtk  # noqa: E402

import libvirt  # noqa: E402

from . import VERSION, dialogs, firstsetup, machines, usbpopup, winshares  # noqa: E402
from . import machinexml as mx  # noqa: E402
from .settings import SettingsWindow  # noqa: E402
from .ui import APP, announce, confirm, error, message, name, notify  # noqa: E402

try:
    gi.require_version("SpiceClientGLib", "2.0")
    gi.require_version("SpiceClientGtk", "3.0")
    from gi.repository import SpiceClientGLib as Spice, SpiceClientGtk  # noqa: E402
except (ValueError, ImportError):
    Spice = SpiceClientGtk = None
try:
    gi.require_version("GtkVnc", "2.0")
    from gi.repository import GtkVnc  # noqa: E402
except (ValueError, ImportError):
    GtkVnc = None
try:
    gi.require_version("Vte", "2.91")
    from gi.repository import Vte  # noqa: E402
except (ValueError, ImportError):
    Vte = None

CTRL = Gdk.ModifierType.CONTROL_MASK
SHIFT = Gdk.ModifierType.SHIFT_MASK
ALT = Gdk.ModifierType.MOD1_MASK
ACTIVE = ("Running", "Paused", "Shutting down", "Suspended")
STARTABLE = ("Powered off", "Saved", "Crashed")


def alt_opens_menus(win, not_now):
    """Alt pressed and let go, with no other key in between, opens the menu
    bar of win at its first menu, as F10 does and as on Windows. Alt with a
    letter, Alt+Tab, and Alt as part of a screen reader's own command do not.
    not_now() says when Alt belongs to something else.
    (F10 stays. The same few lines are in Sona's other programs.)"""
    alone = [False]
    others = (Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.SHIFT_MASK
              | Gdk.ModifierType.MOD1_MASK | Gdk.ModifierType.SUPER_MASK
              | Gdk.ModifierType.MOD4_MASK)

    def f10(time):
        ev = Gdk.Event.new(Gdk.EventType.KEY_PRESS)
        ev.key.window = win.get_window()
        ev.key.keyval = Gdk.KEY_F10
        ev.key.send_event = True
        ev.key.time = time
        ev.set_device(Gdk.Display.get_default().get_default_seat().get_keyboard())
        win.emit("key-press-event", ev)

    def see(_win, event):
        # "event" comes before the window's own key handlers, so a key that
        # one of them uses up is seen here too.
        kind = event.type
        if kind == Gdk.EventType.KEY_PRESS:
            alone[0] = (event.key.keyval in (Gdk.KEY_Alt_L, Gdk.KEY_Alt_R)
                        and not event.key.state & others)
        elif kind == Gdk.EventType.KEY_RELEASE:
            opens = alone[0] and event.key.keyval in (Gdk.KEY_Alt_L, Gdk.KEY_Alt_R)
            alone[0] = False
            if opens and not not_now():
                f10(event.key.time)
                return True
        elif kind in (Gdk.EventType.FOCUS_CHANGE, Gdk.EventType.GRAB_BROKEN):
            alone[0] = False
        return False
    win.connect("event", see)


class Window(Gtk.ApplicationWindow):
    def __init__(self, app, conn):
        super().__init__(application=app, title=APP)
        self.conn = conn
        # The system libvirt (vmctl's machines), opened in the background.
        self.system = None
        self.system_reason = None
        self.session = self.display = self.audio = self.vnc = None
        self.terminal = self.console_pid = None
        self.fullscreen_on = False
        self.captured = False
        # True from Control+Alt+G or a click into the guest screen until the
        # capture ends: the only times the keyboard may be captured.
        self.capture_asked = False
        self.usb_manager = None
        self.usb_quiet_until = 0
        self.guest_domain = None
        self.set_default_size(860, 580)
        self.accel = Gtk.AccelGroup()
        self.add_accel_group(self.accel)
        self.stack = Gtk.Stack()
        self.add(self.stack)
        self.items = {}

        self.library = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.stack.add_named(self.library, "library")
        self.library.pack_start(self.build_menus(), False, False, 0)
        inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        inner.set_border_width(12)
        self.library.pack_start(inner, True, True, 0)
        # Shown name, status, UUID, and which libvirt: session or system.
        self.rows = Gtk.ListStore(str, str, str, str)
        self.tree = Gtk.TreeView(model=self.rows)
        name(self.tree, "Virtual machines")
        for index, title in enumerate(("Machine", "Status")):
            self.tree.append_column(Gtk.TreeViewColumn(title, Gtk.CellRendererText(), text=index))
        scroll = Gtk.ScrolledWindow()
        scroll.add(self.tree)
        inner.pack_start(scroll, True, True, 0)
        actions = Gtk.Box(spacing=6)
        inner.pack_start(actions, False, False, 0)
        self.open_button = self.button("_Start", self.open_guest)
        self.console_button = self.button("Text _console", self.open_console)
        self.stop_button = self.button("Shut _down", self.shutdown)
        self.edit_button = self.button("S_ettings", self.settings)
        for item in (self.open_button, self.console_button, self.stop_button, self.edit_button,
                     self.button("_New", self.new_machine)):
            actions.add(item)
        self.tree.get_selection().connect("changed", lambda *_: self.update_sensitivity())
        self.tree.connect("row-activated", lambda *_: self.open_guest())
        self.system_status = Gtk.Label(xalign=0, wrap=True, selectable=True, no_show_all=True)
        inner.add(self.system_status)
        inner.add(Gtk.Label(label="Press Enter to start a machine or open its screen. On the guest screen, "
                                  "Control+Alt+G captures the keyboard and mouse, Control and Alt together "
                                  "release them, and Shift+F12 returns here. F1 lists the keys.",
                            xalign=0, wrap=True))

        self.guest = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.stack.add_named(self.guest, "guest")
        self.guest_bar = Gtk.Box(spacing=6)
        # No mnemonics here: Alt with a letter belongs to the guest.
        self.guest_bar.add(self.plain_button("Capture keyboard and mouse (Control+Alt+G)", self.capture))
        self.guest_bar.add(self.plain_button("Return to machines (Shift+F12)", self.leave_guest))
        self.guest_bar.add(self.plain_button("Full screen (Shift+F11)", self.toggle_fullscreen))
        keys = Gtk.MenuButton(label="Send key")
        keys.set_popup(self.send_key_menu())
        self.guest_bar.add(keys)
        self.usb_button = self.plain_button("USB devices", self.usb_devices)
        self.guest_bar.add(self.usb_button)
        self.guest.pack_start(self.guest_bar, False, False, 0)

        self.console = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.stack.add_named(self.console, "console")
        self.console.pack_start(self.plain_button("Return to machines (Shift+F12)", self.leave_console),
                                False, False, 0)

        self.connect("key-press-event", self.on_key)
        self.connect("destroy", self.on_destroy)
        self.refresh()
        self.tree.grab_focus()
        self.timer = GLib.timeout_add_seconds(2, self.poll)
        # Through the guest agents, every few seconds: shared folders in
        # Windows set up by themselves (winshares), and the discs of a
        # finished Windows by itself ejected (firstsetup).
        self.shares = winshares.Watcher()
        self.setups = firstsetup.Watcher()
        self.shares_busy = False
        self.shares_timer = GLib.timeout_add_seconds(5, self.check_shares)

    # Building ----------------------------------------------------------

    def button(self, label, action):
        item = Gtk.Button.new_with_mnemonic(label)
        item.connect("clicked", lambda *_: action())
        return item

    def plain_button(self, label, action):
        item = Gtk.Button(label=label)
        item.connect("clicked", lambda *_: action())
        return item

    def menu_item(self, menu, label, action, key=None, mods=0, item_id=None):
        item = Gtk.MenuItem.new_with_mnemonic(label)
        item.connect("activate", lambda *_: action())
        if key:
            item.add_accelerator("activate", self.accel, key, mods, Gtk.AccelFlags.VISIBLE)
        menu.append(item)
        if item_id:
            self.items[item_id] = item
        return item

    def build_menus(self):
        bar = Gtk.MenuBar()
        alt_opens_menus(self, self.guest_has_keys)
        name(bar, "Menu bar")

        def top(label):
            item = Gtk.MenuItem.new_with_mnemonic(label)
            menu = Gtk.Menu()
            menu.set_accel_group(self.accel)
            item.set_submenu(menu)
            bar.append(item)
            return menu

        sep = Gtk.SeparatorMenuItem
        file_menu = top("_File")
        self.menu_item(file_menu, "_New machine", self.new_machine, Gdk.KEY_n, CTRL)
        self.menu_item(file_menu, "_Import a machine or disk", self.import_machine, Gdk.KEY_N, CTRL | SHIFT)
        file_menu.append(sep())
        self.menu_item(file_menu, "_Quit", self.close, Gdk.KEY_q, CTRL)

        m = top("_Machine")
        self.menu_item(m, "_Start", self.start, Gdk.KEY_r, CTRL, "start")
        self.menu_item(m, "_Open screen", self.open_guest, Gdk.KEY_o, CTRL, "screen")
        self.menu_item(m, "_Text console", self.open_console, Gdk.KEY_t, CTRL, "console")
        m.append(sep())
        self.menu_item(m, "_Pause", lambda: self.power("pause"), Gdk.KEY_p, CTRL, "pause")
        self.menu_item(m, "Res_ume", lambda: self.power("resume"), Gdk.KEY_P, CTRL | SHIFT, "resume")
        self.menu_item(m, "Shut _down", self.shutdown, Gdk.KEY_D, CTRL | SHIFT, "shutdown")
        self.menu_item(m, "Re_boot", lambda: self.power("reboot"), Gdk.KEY_R, CTRL | SHIFT, "reboot")
        self.menu_item(m, "R_eset", lambda: self.power("reset"), None, 0, "reset")
        self.menu_item(m, "_Force off", lambda: self.power("destroy"), Gdk.KEY_F, CTRL | SHIFT, "destroy")
        self.menu_item(m, "Save _and stop", lambda: self.power("save"), Gdk.KEY_S, CTRL | SHIFT, "save")
        self.menu_item(m, "Discard sa_ved state", lambda: self.power("discard"), None, 0, "discard")
        keys = Gtk.MenuItem.new_with_mnemonic("Send _key")
        keys.set_submenu(self.send_key_menu())
        m.append(keys)
        self.items["keys"] = keys
        m.append(sep())
        self.menu_item(m, "Settin_gs", self.settings, Gdk.KEY_Return, ALT, "settings")
        self.menu_item(m, "_Machine information", self.information, Gdk.KEY_i, CTRL, "info")
        m.append(sep())
        self.menu_item(m, "_Clone", self.clone, None, 0, "clone")
        self.menu_item(m, "_Rename", self.rename, Gdk.KEY_F2, 0, "rename")
        self.menu_item(m, "E_xport disk", self.export, None, 0, "export")
        self.menu_item(m, "_Insert Windows drivers disc", self.drivers_disc, None, 0, "drivers")
        self.menu_item(m, "Set up s_hared folders in Windows", self.setup_shares, None, 0, "shares")
        auto = Gtk.CheckMenuItem.new_with_mnemonic("Start automatically _when the service starts")
        self.autostart_handler = auto.connect("toggled", lambda *_: self.toggle_autostart())
        m.append(auto)
        self.items["autostart"] = auto
        m.append(sep())
        self.menu_item(m, "De_lete", self.delete, Gdk.KEY_Delete, 0, "delete")

        s = top("Sna_pshots")
        self.menu_item(s, "_Take snapshot", self.take_snapshot, Gdk.KEY_T, CTRL | SHIFT, "snap")
        self.menu_item(s, "_Snapshots", self.snapshots, Gdk.KEY_H, CTRL | SHIFT, "snaps")

        h = top("_Help")
        self.menu_item(h, "_Keyboard shortcuts", lambda: dialogs.shortcuts(self), Gdk.KEY_F1, 0)
        self.menu_item(h, "_Guest tools", lambda: dialogs.guest_tools(self))
        self.menu_item(h, "_About", self.about)
        return bar

    def send_key_menu(self):
        menu = Gtk.Menu()
        for label, keys in machines.SEND_KEYS:
            item = Gtk.MenuItem(label=label)
            item.connect("activate", lambda _, keys=keys, label=label: self.send_keys(keys, label))
            menu.append(item)
        menu.show_all()
        return menu

    # The list ----------------------------------------------------------

    def selected(self):
        model, it = self.tree.get_selection().get_selected()
        if it is None:
            return None
        conn = self.system if model[it][3] == "system" else self.conn
        if conn is None:
            return None
        try:
            return conn.lookupByUUIDString(model[it][2])
        except libvirt.libvirtError:
            return None

    def open_system(self):
        """Open the system libvirt in the background, so the window never
        waits for it (polkit may be asking for a password)."""
        import threading

        def work():
            conn, reason = machines.open_system()
            GLib.idle_add(self.system_opened, conn, reason)
        threading.Thread(target=work, daemon=True).start()

    def system_opened(self, conn, reason):
        self.system, self.system_reason = conn, reason
        if conn is None and machines.system_absent():
            # No system libvirt and no vmctl here: nothing to say about them.
            self.show_system_status(None)
        elif conn is None:
            self.show_system_status(f"vmctl's machines can't be shown: {reason}")
        else:
            self.show_system_status(None)
        self.refresh()
        return False

    def show_system_status(self, text):
        if text:
            self.system_status.set_text(text)
            self.system_status.get_accessible().set_name(text)
            self.system_status.set_can_focus(True)
            self.system_status.show()
        else:
            self.system_status.hide()

    def selected_state(self):
        model, it = self.tree.get_selection().get_selected()
        return model[it][1] if it is not None else ""

    def refresh(self, select=None):
        model, it = self.tree.get_selection().get_selected()
        previous = select or (model[it][2] if it is not None else None)
        entries = []
        for domain in machines.managed(self.conn):
            try:
                entries.append((domain.name(), machines.state(domain), domain.UUIDString(), "session"))
            except libvirt.libvirtError:
                continue
        if self.system is not None:
            try:
                for domain, kind in machines.system_machines(self.system):
                    label = f"{domain.name()} ({'vmctl' if kind == 'vmctl' else 'system'})"
                    entries.append((label, machines.state(domain), domain.UUIDString(), "system"))
            except libvirt.libvirtError as exc:
                # The system service went away: say so once, keep the rest.
                try:
                    self.system.close()
                except libvirt.libvirtError:
                    pass
                self.system = None
                self.show_system_status("vmctl's machines can't be shown: " + machines.system_reason(str(exc)))
        entries.sort(key=lambda row: row[0].casefold())
        if entries != [tuple(row) for row in self.rows]:
            if [row[2:] for row in entries] == [tuple(row)[2:] for row in self.rows]:
                for row, entry in zip(self.rows, entries):
                    if tuple(row) != entry:
                        row[0], row[1] = entry[0], entry[1]
            else:
                self.rows.clear()
                for entry in entries:
                    self.rows.append(entry)
        if entries:
            index = next((i for i, row in enumerate(entries) if row[2] == previous), 0)
            cursor, _ = self.tree.get_cursor()
            path = Gtk.TreePath.new_from_indices([index])
            if cursor is None or cursor.compare(path) != 0:
                self.tree.set_cursor(path)
        self.update_sensitivity()

    def poll(self):
        if self.stack.get_visible_child_name() != "library":
            return True
        try:
            self.refresh()
        except libvirt.libvirtError as exc:
            error(self, exc)
            return False
        return True

    def update_sensitivity(self):
        state = self.selected_state()
        have = bool(state)
        self.open_button.set_label("_Open screen" if state in ACTIVE else "_Start")
        self.open_button.set_sensitive(have)
        self.console_button.set_sensitive(have)
        self.stop_button.set_sensitive(state == "Running")
        self.edit_button.set_sensitive(have)
        rules = {"start": state in STARTABLE, "screen": have, "console": have,
                 "pause": state == "Running", "resume": state in ("Paused", "Suspended"),
                 "shutdown": state == "Running", "reboot": state == "Running",
                 "reset": state in ("Running", "Paused"), "destroy": state in ACTIVE,
                 "save": state in ("Running", "Paused"), "discard": state == "Saved",
                 "keys": state == "Running", "settings": have, "info": have, "drivers": have, "shares": have,
                 "clone": state in ("Powered off", "Crashed"), "rename": state in ("Powered off", "Saved", "Crashed"),
                 "export": state in ("Powered off", "Saved", "Crashed"), "autostart": have,
                 "delete": state in ("Powered off", "Saved", "Crashed"), "snap": have, "snaps": have}
        for key, on in rules.items():
            if key in self.items:
                self.items[key].set_sensitive(on)
        domain = self.selected() if have else None
        auto = self.items["autostart"]
        auto.handler_block(self.autostart_handler)
        try:
            auto.set_active(bool(domain and domain.autostart()))
        except libvirt.libvirtError:
            auto.set_active(False)
        auto.handler_unblock(self.autostart_handler)

    # Actions -------------------------------------------------------------

    def act(self, what, func, *args):
        """Run FUNC on the selected machine and turn errors into dialogs."""
        domain = self.selected()
        if domain is None:
            return None
        try:
            return func(domain, *args)
        except (libvirt.libvirtError, ValueError, OSError) as exc:
            error(self, exc)
        finally:
            self.refresh()
        return None

    def start(self):
        def go(domain):
            if domain.isActive():
                return
            saved = domain.hasManagedSaveImage(0)
            machines.start(domain.connect(), domain)
            announce(self, machines.started_text(domain, saved))
        self.act("start", go)

    def power(self, what):
        def go(domain):
            label = domain.name()
            if what == "pause":
                domain.suspend()
                announce(self, f"{label} paused")
            elif what == "resume":
                if domain.state()[0] == libvirt.VIR_DOMAIN_PMSUSPENDED:
                    domain.pMWakeup(0)
                else:
                    domain.resume()
                announce(self, f"{label} resumed")
            elif what == "reboot":
                domain.reboot(0)
                announce(self, f"Reboot of {label} requested")
            elif what == "reset":
                if confirm(self, f"Reset {label}?", "_Reset", "Like pressing the reset button: unsaved work "
                                                              "in the machine is lost."):
                    domain.reset(0)
                    announce(self, f"{label} reset")
            elif what == "destroy":
                if confirm(self, f"Force {label} off?", "_Force off", "Like pulling the plug: unsaved work in "
                                                                      "the machine is lost."):
                    domain.destroy()
                    announce(self, f"{label} forced off")
            elif what == "save":
                announce(self, f"Saving {label}")
                domain.managedSave(0)
                announce(self, f"{label} saved and stopped. Start restores it.")
            elif what == "discard":
                if confirm(self, f"Discard the saved state of {label}?", "_Discard",
                           "The next start is a fresh boot. Unsaved work in the saved machine is lost."):
                    domain.managedSaveRemove(0)
                    announce(self, "Saved state discarded")
        self.act(what, go)

    def shutdown(self):
        def go(domain):
            if domain.isActive():
                domain.shutdown()
                announce(self, f"Shut down of {domain.name()} requested")
        self.act("shutdown", go)

    def send_keys(self, keys, label):
        def go(domain):
            machines.send_keys(domain, keys)
            announce(self, f"Sent {label}")
        self.act("keys", go)

    def settings(self):
        domain = self.selected()
        if domain is None:
            return
        saved = SettingsWindow(self, domain.connect(), domain).run_settings()
        self.refresh(saved.UUIDString() if saved else None)
        self.tree.grab_focus()

    def information(self):
        domain = self.selected()
        if domain:
            dialogs.InfoDialog(self, domain.connect(), domain).run_dialog()

    def new_machine(self):
        created = dialogs.NewMachineDialog(self, self.conn).run_dialog()
        self.after_create(created)

    def import_machine(self):
        self.after_create(dialogs.import_machine(self, self.conn))

    def after_create(self, created):
        if created:
            self.refresh(created.UUIDString())
            if mx.mark_get(machines.inactive_xml(created), "unattended") == "pending":
                self.start_unattended(created)
            else:
                announce(self, f"{created.name()} created. Press Enter to start it.")
        self.tree.grab_focus()

    def start_unattended(self, domain):
        """Windows by itself: start the machine, and press Enter for the
        disc's "Press any key to boot from CD or DVD" for 25 seconds."""
        try:
            domain = machines.start(self.conn, domain)
            root = machines.inactive_xml(domain)
            mx.mark(root, unattended="started")
            machines.define(self.conn, root)
        except (libvirt.libvirtError, ValueError, OSError) as exc:
            error(self, exc)
            return
        self.boot_presses = 25

        def press():
            self.boot_presses -= 1
            try:
                still = machines.press_boot_key(domain)
            except libvirt.libvirtError:
                still = False
            return still and self.boot_presses > 0
        GLib.timeout_add_seconds(1, press)
        self.refresh(domain.UUIDString())
        announce(self, f"{domain.name()} is installing Windows by itself. This takes about 20 to 40 minutes. "
                       "NVDA starts talking at the first sign-in; then the setup discs are ejected.")

    def clone(self):
        domain = self.selected()
        if domain:
            copy = dialogs.clone(self, domain.connect(), domain)
            if copy:
                self.refresh(copy.UUIDString())
                announce(self, f"{copy.name()} cloned")

    def rename(self):
        domain = self.selected()
        if domain and dialogs.rename(self, domain):
            self.refresh(domain.UUIDString())
            announce(self, f"Renamed to {domain.name()}")

    def drivers_disc(self):
        domain = self.selected()
        if domain:
            dialogs.insert_drivers_disc(self, domain.connect(), domain)
            self.refresh(domain.UUIDString())
            self.tree.grab_focus()

    def setup_shares(self):
        """Machine, Set up shared folders in Windows: run the setup in
        Windows again (winshares), at once if the machine runs."""
        domain = self.selected()
        if domain is None:
            return
        if machines.kind_of(domain) != "session":
            message(self, "vmctl sets up the shared folders of its own machines: sudo vmctl share setup NAME.")
            return
        try:
            root = machines.inactive_xml(domain)
            if not winshares.is_windows(root):
                message(self, f"{domain.name()} is not a Windows machine. Its system type is in Settings, General.")
                return
            winshares.set_pending(root)
            machines.define(domain.connect(), root)
        except (libvirt.libvirtError, ValueError) as exc:
            error(self, exc)
            return
        self.shares.forget(domain.UUIDString())
        count = len(winshares.tags(root))
        what = "taken away" if not count else "set up"
        if domain.isActive():
            announce(self, f"The shared folders of {domain.name()} are {what} in Windows as soon as its guest "
                           "agent answers.")
        else:
            announce(self, f"The shared folders of {domain.name()} are {what} in Windows when it runs.")
        self.check_shares()

    def check_shares(self):
        """Every few seconds: the watchers' work (guest agent calls, which
        may wait) in a thread, their words announced here."""
        if self.shares_busy:
            return True
        self.shares_busy = True
        import threading

        def work():
            try:
                domains = [d for d in machines.managed(self.conn) if d.isActive()]
                setups = self.setups.step(domains)
                events = self.shares.step(domains)
            except libvirt.libvirtError:
                setups, events = [], []
            except Exception:  # noqa: BLE001
                # Something unexpected from a guest must not end this for
                # good: shares_busy would stay set, and nothing be set up
                # or ejected until the program is started again.
                traceback.print_exc()
                setups, events = [], []
            GLib.idle_add(self.shares_said, events, setups)
        threading.Thread(target=work, daemon=True).start()
        return True

    def shares_said(self, events, setups=()):
        self.shares_busy = False
        if self.shares_timer is None:
            return False
        texts = [text for _state, text in events]
        for _state, summary, body in setups:
            # A finished Windows by itself: a notification, so the person
            # hears which discs were ejected also while they are in the
            # machine's screen or in another program.
            if not notify(summary, body):
                texts.append(f"{summary}. {body}")
        if texts:
            # One announcement, so the screen reader does not cut one off.
            announce(self, " ".join(texts))
        return False

    def export(self):
        domain = self.selected()
        if domain:
            dialogs.export_disk(self, domain)

    def delete(self):
        domain = self.selected()
        if domain:
            label = domain.name()
            if dialogs.delete(self, domain.connect(), domain):
                announce(self, f"{label} deleted")
            self.refresh()
            self.tree.grab_focus()

    def toggle_autostart(self):
        on = self.items["autostart"].get_active()

        def go(domain):
            domain.setAutostart(int(on))
            announce(self, "Starts automatically" if on else "Does not start automatically")
        self.act("autostart", go)

    def take_snapshot(self):
        domain = self.selected()
        if domain:
            dialogs.take_snapshot(self, domain)

    def snapshots(self):
        domain = self.selected()
        if domain:
            dialog = dialogs.SnapshotsDialog(self, domain)
            dialog.run()
            dialog.destroy()
            self.refresh()

    def about(self):
        dialog = Gtk.AboutDialog(transient_for=self, modal=True, program_name=APP, version=VERSION,
                                 comments="QEMU and KVM virtual machines, by keyboard and screen reader.")
        dialog.run()
        dialog.destroy()

    # The guest screen ----------------------------------------------------

    def show_page(self, page):
        """Only the machine list has keyboard shortcuts. On the guest
        screen and in the console every key belongs to the guest."""
        self.stack.set_visible_child_name(page)
        if page == "library":
            if self.accel not in Gtk.accel_groups_from_object(self):
                self.add_accel_group(self.accel)
        elif self.accel in Gtk.accel_groups_from_object(self):
            self.remove_accel_group(self.accel)

    def open_guest(self):
        domain = self.selected()
        if domain is None:
            return
        try:
            if not domain.isActive():
                saved = domain.hasManagedSaveImage(0)
                domain = machines.start(domain.connect(), domain)
                announce(self, machines.started_text(domain, saved))
            root = machines.live_xml(domain)
            graphics = root.find("devices/graphics")
            if graphics is None:
                self.refresh()
                message(self, "This machine has no screen. Use the text console, Control+T, or choose a screen "
                              "in Settings, Display.")
                return
            if graphics.get("type") == "vnc":
                self.open_vnc(domain, graphics)
            else:
                self.open_spice(domain, root, graphics)
        except (libvirt.libvirtError, ValueError, OSError, GLib.Error) as exc:
            self.leave_guest(quiet=True)
            error(self, exc)

    def open_spice(self, domain, root, graphics):
        if Spice is None:
            raise ValueError("The SPICE viewer is not installed.")
        session = Spice.Session()
        self.session = session
        listen = graphics.find("listen")
        sock = listen.get("socket") if listen is not None else None
        if sock:
            session.set_property("unix-path", sock)
        clipboard = mx.get_display(root)["clipboard"]
        SpiceClientGtk.GtkSession.get(session).set_property("auto-clipboard", clipboard)
        GObject.Object.connect(session, "channel-new", self.new_channel)
        self.resize_guest = mx.mark_get(machines.inactive_xml(domain), "resize-guest", "yes") == "yes"
        redirect = root.find("devices/redirdev[@type='spicevmc']") is not None
        self.usb_button.set_visible(redirect)
        if redirect:
            # A USB device plugged in while the screen is open: ask
            # whether it goes to the machine (usbpopup), as VMware does.
            try:
                self.usb_manager = Spice.UsbDeviceManager.get(session)
                # Only devices plugged in from now on are asked about: the
                # ones already there are reported too while the list is
                # made, in the first moments.
                self.usb_quiet_until = GLib.get_monotonic_time() + 4_000_000
                self.usb_manager.connect("device-added", self.on_usb_added)
            except (GLib.Error, AttributeError, TypeError):
                self.usb_manager = None
        self.enter_guest(domain)
        if sock:
            ok = session.connect()
        else:
            ok = session.open_fd(domain.openGraphicsFD(0, libvirt.VIR_DOMAIN_OPEN_GRAPHICS_SKIPAUTH))
        if not ok:
            raise ValueError("Could not connect to the guest screen.")

    def open_vnc(self, domain, graphics):
        if GtkVnc is None:
            raise ValueError("The VNC viewer is not installed.")
        listen = graphics.find("listen")
        sock_path = listen.get("socket") if listen is not None else None
        vnc = GtkVnc.Display()
        self.vnc = vnc
        if sock_path:
            conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            conn.connect(sock_path)
            fd = conn.detach()  # gtk-vnc owns and closes it
        else:
            fd = domain.openGraphicsFD(0, libvirt.VIR_DOMAIN_OPEN_GRAPHICS_SKIPAUTH)
        resize = mx.mark_get(machines.inactive_xml(domain), "resize-guest", "yes") == "yes"
        vnc.set_scaling(True)
        vnc.set_allow_resize(resize)
        # Not on its own when the pointer comes over the screen: gtk-vnc
        # captures the keyboard with the pointer, which capture() and a click
        # ask for (on_screen_click).
        vnc.set_keyboard_grab(False)
        vnc.set_pointer_grab(True)
        vnc.connect("button-press-event", self.on_screen_click)
        # Control and Alt pressed together, alone, release the capture.
        vnc.set_grab_keys(GtkVnc.GrabSequence.new_from_string("Control_L+Alt_L"))
        vnc.connect("vnc-keyboard-grab", lambda widget: widget is self.vnc and self.on_vnc_grab())
        vnc.connect("vnc-keyboard-ungrab", lambda widget: widget is self.vnc and self.on_grab(False))
        vnc.connect("vnc-pointer-grab", lambda widget: widget is self.vnc and self.on_vnc_grab())
        vnc.connect("vnc-pointer-ungrab", lambda widget: widget is self.vnc and self.on_grab(False))
        vnc.connect("vnc-disconnected", lambda widget: widget is self.vnc and self.leave_guest())
        name(vnc, "Guest screen. Control+Alt+G captures the keyboard and mouse. Shift+F12 returns to the machine list.")
        self.usb_button.set_visible(False)
        self.enter_guest(domain)
        self.guest.pack_end(vnc, True, True, 0)
        vnc.show()
        vnc.open_fd(fd)
        vnc.grab_focus()
        announce(self, "Guest screen. Control Alt G captures the keyboard. Shift plus F12 returns to virtual machines.")

    def enter_guest(self, domain):
        self.guest_domain = domain
        self.capture_asked = False
        self.show_page("guest")
        self.set_title(f"{domain.name()} - {APP}")

    def new_channel(self, session, channel):
        if session != self.session:
            return
        if isinstance(channel, Spice.MainChannel):
            GObject.Object.connect(channel, "channel-event", self.channel_event, session)
        elif isinstance(channel, Spice.DisplayChannel) and self.display is None:
            self.display = SpiceClientGtk.Display.new(session, channel.get_property("channel-id"))
            name(self.display, "Guest screen. Control+Alt+G captures the keyboard and mouse. Shift+F12 returns to the machine list.")
            self.display.set_property("scaling", True)
            self.display.set_property("resize-guest", self.resize_guest)
            # Control and Alt pressed together, alone, release the capture.
            self.display.set_grab_keys(SpiceClientGtk.GrabSequence.new_from_string("Control_L+Alt_L"))
            # spice-gtk captures the keyboard whenever the pointer is over the
            # screen and it has the focus, which a person who does not see the
            # pointer cannot know. Only Control+Alt+G (capture) and a click into
            # the screen (on_screen_click) turn that on, until it is released.
            self.display.set_property("grab-keyboard", False)
            self.display.connect("button-press-event", self.on_screen_click)
            self.display.connect("keyboard-grab", lambda widget, on: widget is self.display
                                 and self.on_grab(bool(on)))
            self.guest.pack_end(self.display, True, True, 0)
            self.display.show()
            self.display.grab_focus()
            announce(self, "Guest screen. Control Alt G captures the keyboard. Shift plus F12 returns to virtual machines.")
        elif isinstance(channel, Spice.PlaybackChannel):
            self.audio = Spice.Audio.get(session, None)

    def channel_event(self, channel, event, session):
        if session != self.session or event == Spice.ChannelEvent.OPENED:
            return
        if event == Spice.ChannelEvent.CLOSED or "error" in event.value_nick:
            self.leave_guest()
            if "error" in event.value_nick:
                error(self, f"Guest screen disconnected ({event.value_nick}).")

    def on_usb_added(self, manager, device):
        if manager is not self.usb_manager or self.session is None or self.guest_domain is None:
            return
        if GLib.get_monotonic_time() < self.usb_quiet_until:
            # The devices plugged in already, reported as the screen opens:
            # nothing is asked, but one the person chose to always send to
            # this machine goes to it now. (Not through get_devices(): the
            # list it gives made GLib free memory twice.)
            GLib.idle_add(self.connect_remembered, manager, device)
            return
        # Asked after the signal is done, not inside it.
        GLib.idle_add(self.ask_usb, manager, device)

    def ask_usb(self, manager, device):
        if manager is not self.usb_manager or self.session is None or self.guest_domain is None:
            return False
        label, ident = usbpopup.describe(device)
        machine_id, machine_name = self.guest_domain.UUIDString(), self.guest_domain.name()
        answer = usbpopup.remembered(machine_id, ident) if ident else None
        if answer is None:
            answer, keep = usbpopup.ask(self, label, machine_name)
            if keep and ident:
                usbpopup.remember(machine_id, ident, answer)
            self.focus_guest()
        if answer != usbpopup.CONNECT:
            announce(self, f"{label} stays on this computer.")
            return False
        try:
            manager.can_redirect_device(device)
        except GLib.Error as exc:
            error(self, f"{label} can't be connected to {machine_name}: {exc.message}")
            return False
        manager.connect_device_async(device, None, self.on_usb_connected, (label, machine_name))
        return False

    def on_usb_connected(self, manager, result, data):
        label, machine_name = data
        try:
            manager.connect_device_finish(result)
            announce(self, f"{label} connected to {machine_name}.")
        except GLib.Error as exc:
            text = f"{label} could not be connected to {machine_name}: {exc.message}"
            extra = usbpopup.help_for(exc.message)
            error(self, f"{text} {extra}" if extra else text)

    def connect_remembered(self, manager, device):
        """A device plugged in already when the screen opened: connected
        if it was remembered as "connect" for this machine."""
        if manager is not self.usb_manager or self.session is None or self.guest_domain is None:
            return False
        machine_id, machine_name = self.guest_domain.UUIDString(), self.guest_domain.name()
        for device, label in usbpopup.to_connect(machine_id, [device], connected=manager.is_device_connected):
            try:
                manager.can_redirect_device(device)
            except GLib.Error as exc:
                error(self, f"{label} can't be connected to {machine_name}: {exc.message}")
                continue
            manager.connect_device_async(device, None, self.on_usb_connected, (label, machine_name))
        return False

    def usb_devices(self):
        if self.session is None or SpiceClientGtk is None:
            return
        dialog = Gtk.Dialog(title="USB devices for the guest", transient_for=self, modal=True)
        dialog.add_button("_Close", Gtk.ResponseType.CLOSE)
        widget = SpiceClientGtk.UsbDeviceWidget.new(self.session, None)
        name(widget, "USB devices. Check a device to send it to the guest.")
        dialog.get_content_area().add(widget)
        dialog.show_all()
        dialog.run()
        dialog.destroy()
        self.focus_guest()

    def capture(self):
        """Control+Alt+G: every key and the mouse go to the guest, also
        Alt+Tab, the Windows key and the screen reader's keys, until
        Control and Alt are pressed together alone (or Shift+F12). The
        guest screen only takes the keyboard while the mouse pointer is
        over it, so the pointer is moved there first."""
        widget = self.display or self.vnc
        if widget is None:
            return
        if self.captured:
            announce(self, "Already captured. Press Control and Alt together to release.")
            return
        self.allow_capture(widget)
        widget.grab_focus()
        top = widget.get_toplevel()
        alloc = widget.get_allocation()
        point = widget.translate_coordinates(top, alloc.width // 2, alloc.height // 2)
        gdk_window = top.get_window()
        if point is None or gdk_window is None:
            return
        origin = gdk_window.get_origin()
        ox, oy = origin[-2], origin[-1]
        pointer = Gdk.Display.get_default().get_default_seat().get_pointer()
        pointer.warp(top.get_screen(), ox + point[0], oy + point[1])
        # A second, small move: spice-gtk takes the keyboard on a movement
        # over the screen, also when the pointer was already in the middle.
        pointer.warp(top.get_screen(), ox + point[0] + 1, oy + point[1])
        if widget is self.vnc:
            # The VNC viewer can be told to capture at once.
            widget.force_grab(True)
        GLib.timeout_add(800, self.check_capture)

    def check_capture(self):
        if not self.captured and (self.display or self.vnc):
            announce(self, "The keyboard could not be captured. Click into the guest screen, or try "
                           "Control+Alt+G again.")
        return False

    def allow_capture(self, widget):
        """The person asked: from now until the capture ends, the guest
        screen may take the keyboard."""
        self.capture_asked = True
        if widget is self.display and widget is not None:
            widget.set_property("grab-keyboard", True)

    def on_screen_click(self, widget, event):
        """A click into the guest screen captures, as in VMware. The click
        itself still goes to the guest."""
        if widget not in (self.display, self.vnc) or self.captured:
            return False
        self.allow_capture(widget)
        if widget is self.vnc:
            widget.force_grab(True)
        return False

    def on_vnc_grab(self):
        """gtk-vnc also captures when Control and Alt are pressed alone
        while nothing is captured. Only an asked capture stays."""
        if not self.capture_asked:
            vnc = self.vnc
            GLib.idle_add(lambda: vnc is self.vnc and vnc.force_grab(False) and False)
            return
        self.on_grab(True)

    def on_grab(self, on):
        if not on:
            # Released: no capture again until the person asks.
            self.capture_asked = False
            if self.display is not None:
                self.display.set_property("grab-keyboard", False)
        if on == self.captured:
            return
        self.captured = on
        if on:
            announce(self, "Keyboard and mouse captured. Press Control and Alt together to release.")
        else:
            announce(self, "Keyboard released.")

    def focus_guest(self):
        widget = self.display or self.vnc
        if widget:
            widget.grab_focus()

    def toggle_fullscreen(self):
        if self.fullscreen_on:
            self.unfullscreen()
            self.guest_bar.show()
        else:
            self.fullscreen()
            self.guest_bar.hide()
        self.fullscreen_on = not self.fullscreen_on
        announce(self, "Full screen" if self.fullscreen_on else "Full screen off")
        self.focus_guest()

    def on_key(self, _, event):
        page = self.stack.get_visible_child_name()
        if (page == "guest" and event.keyval in (Gdk.KEY_g, Gdk.KEY_G) and event.state & CTRL
                and event.state & ALT and not event.state & SHIFT and not self.captured):
            self.capture()
            return True
        if page == "library" or not event.state & SHIFT or event.state & (CTRL | ALT):
            return False
        if event.keyval == Gdk.KEY_F12:
            if page == "guest":
                self.leave_guest()
            else:
                self.leave_console()
            return True
        if event.keyval == Gdk.KEY_F11 and page == "guest":
            self.toggle_fullscreen()
            return True
        return False

    def guest_has_keys(self):
        """Whether what is typed goes to the guest (its screen or its text
        console): then a tap of Alt is for the guest, not for the menus."""
        focus = self.get_focus()
        return self.captured or (focus is not None and focus in (self.display, self.vnc, self.terminal))

    def leave_guest(self, quiet=False):
        self.captured = False
        self.usb_manager = None
        session, self.session = self.session, None
        if self.fullscreen_on:
            self.toggle_fullscreen()
        if self.display:
            # The focus off it first: spice-gtk, destroyed with the focus and
            # no capture, reports the focus going away after its session is
            # gone (GSpice-CRITICAL warnings).
            self.set_focus(None)
            display, self.display = self.display, None
            display.destroy()
        if session:
            session.disconnect()
        if self.vnc:
            vnc, self.vnc = self.vnc, None
            # gtk-vnc crashes if a resize it planned fires after the screen
            # is destroyed (do_desktop_resize on a freed connection): no
            # more resizing, the capture let go, and the closed screen is
            # destroyed a little later, after any planned resize.
            vnc.set_allow_resize(False)
            vnc.force_grab(False)
            vnc.close()
            vnc.hide()
            GLib.timeout_add(3000, lambda: vnc.destroy() and False)
        self.audio = None
        self.back_to_list(quiet)

    def back_to_list(self, quiet=False):
        if self.stack.get_visible_child_name() == "library" and quiet:
            return
        self.show_page("library")
        self.set_title(APP)
        self.refresh()
        self.tree.grab_focus()
        if not quiet:
            announce(self, "Virtual machines")

    # The text console ----------------------------------------------------

    def open_console(self):
        domain = self.selected()
        if domain is None:
            return
        if Vte is None:
            error(self, "The terminal part (VTE) is not installed.")
            return
        try:
            if not mx.get_other(machines.inactive_xml(domain))["serial"]:
                raise ValueError("This machine has no serial console. Turn it on in Settings, Other devices, "
                                 "then shut the machine down and start it again.")
            if not domain.isActive():
                domain = machines.start(domain.connect(), domain)
                announce(self, machines.started_text(domain))
            elif mx.parse(domain.XMLDesc(0)).find("devices/console") is None:
                raise ValueError("The serial console was added after this machine started. Shut it down and "
                                 "start it again.")
        except (libvirt.libvirtError, ValueError, OSError) as exc:
            error(self, exc)
            self.refresh()
            return
        terminal = Vte.Terminal()
        self.terminal = terminal
        name(terminal, f"Text console of {domain.name()}. Shift+F12 returns to the machine list.")
        terminal.set_scrollback_lines(10000)
        self.console_handler = terminal.connect("child-exited", lambda *_: self.console_closed(terminal))
        self.console.pack_start(terminal, True, True, 0)
        terminal.show()
        self.show_page("console")
        self.set_title(f"{domain.name()} text console - {APP}")
        argv = ["virsh", "-c", domain.connect().getURI(), "console", "--force", domain.UUIDString()]
        terminal.spawn_async(Vte.PtyFlags.DEFAULT, None, argv, None, GLib.SpawnFlags.SEARCH_PATH, None, None,
                             -1, None, self.console_spawned, None)
        terminal.grab_focus()
        announce(self, f"Text console of {domain.name()}. Press Enter if nothing is shown. Shift plus F12 returns.")

    def console_spawned(self, terminal, pid, err, *_):
        if err is not None or pid <= 0:
            self.leave_console()
            error(self, getattr(err, "message", None) or "The console could not be opened.")
            return
        self.console_pid = pid

    def console_closed(self, terminal):
        if terminal is self.terminal:
            self.console_pid = None
            self.leave_console()

    def leave_console(self):
        terminal, self.terminal = self.terminal, None
        pid, self.console_pid = self.console_pid, None
        if terminal:
            terminal.disconnect(self.console_handler)
            self.console.remove(terminal)
        if pid:
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
        self.back_to_list()
        if terminal:
            GLib.idle_add(terminal.destroy)

    def on_destroy(self, *_):
        GLib.source_remove(self.timer)
        GLib.source_remove(self.shares_timer)
        self.shares_timer = None
        session, self.session = self.session, None
        if session:
            session.disconnect()
        if self.console_pid:
            try:
                os.kill(self.console_pid, signal.SIGTERM)
            except OSError:
                pass
        self.conn.close()
        if self.system is not None:
            try:
                self.system.close()
            except libvirt.libvirtError:
                pass


HELP = """Usage: sona-virtual-machines [--prepare-mint | --help | --version]

Sona Virtual Machines runs QEMU and KVM machines through libvirt's
session service (qemu:///session), by keyboard and screen reader.

  --prepare-mint   make the Linux Mint 27 MATE machine if it is missing
  --help           show this text
  --version        show the version
"""


def prepare_mint():
    conn = machines.open_connection()
    try:
        machines.keep_paths_alive(conn)
        for domain in machines.managed(conn):
            if domain.name() == "Linux Mint 27 MATE Beta":
                return 0
        machines.create_machine(conn, {"name": "Linux Mint 27 MATE Beta", "iso": str(dialogs.MINT_ISO),
                                       "memory": 4096, "vcpus": 2, "size": 40, "os": "linux"})
    finally:
        conn.close()
    return 0


def main(argv=None):
    argv = list(sys.argv if argv is None else argv)
    if len(argv) == 2 and argv[1] in ("--help", "-h"):
        print(HELP, end="")
        return 0
    if len(argv) == 2 and argv[1] == "--version":
        print(f"{APP} {VERSION}")
        return 0
    if len(argv) == 2 and argv[1] == "--prepare-mint":
        return prepare_mint()
    GLib.set_prgname("sona-virtual-machines")
    GLib.set_application_name(APP)
    app = Gtk.Application(application_id="org.sona.VirtualMachines", flags=Gio.ApplicationFlags.FLAGS_NONE)

    def activate(app):
        if app.get_active_window():
            app.get_active_window().present()
            return
        try:
            conn = machines.open_connection()
            try:
                machines.keep_paths_alive(conn)
            except (libvirt.libvirtError, OSError) as exc:
                print(f"Could not renew QEMU paths: {exc}", file=sys.stderr)
            window = Window(app, conn)
            window.open_system()
            window.show_all()
            window.usb_button.hide()
            window.tree.grab_focus()
        except (libvirt.libvirtError, OSError) as exc:
            error(None, exc)
    app.connect("activate", activate)
    return app.run(argv)
