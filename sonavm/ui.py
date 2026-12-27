"""Small GTK helpers so every control gets a label and a name the screen
reader can say, every error is a plain dialog, and long jobs do not
freeze the window."""
import threading

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import Gio, GLib, GObject, Gtk  # noqa: E402

APP = "Sona Virtual Machines"


def plain(text):
    return text.replace("_", "")


def announce(widget, text):
    """Ask the screen reader to say TEXT (an ATK announcement)."""
    toplevel = widget.get_toplevel() if widget else None
    obj = (toplevel or widget).get_accessible() if (toplevel or widget) else None
    if obj is not None and GObject.signal_lookup("announcement", obj.__gtype__):
        obj.emit("announcement", text)


def notify(summary, body=""):
    """A desktop notification (org.freedesktop.Notifications). On Sona the
    screen reader, Linda, speaks it as "Sona Virtual Machines: summary.
    body" whatever window is in front, and it stays in the Notifications
    list; elsewhere the desktop shows it. Returns False when no
    notification service took it, so the caller can announce instead."""
    try:
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        hints = {"desktop-entry": GLib.Variant("s", "sona-virtual-machines"),
                 "urgency": GLib.Variant("y", 1)}
        bus.call_sync("org.freedesktop.Notifications", "/org/freedesktop/Notifications",
                      "org.freedesktop.Notifications", "Notify",
                      GLib.Variant("(susssasa{sv}i)", (APP, 0, "computer", summary, body, [], hints, -1)),
                      GLib.VariantType("(u)"), Gio.DBusCallFlags.NONE, 3000, None)
        return True
    except GLib.Error:
        return False


def name(widget, text):
    widget.get_accessible().set_name(plain(text))
    return widget


def button(text, action, tooltip=None):
    item = Gtk.Button.new_with_mnemonic(text)
    item.connect("clicked", lambda *_: action())
    if tooltip:
        item.set_tooltip_text(tooltip)
        item.get_accessible().set_description(tooltip)
    return item


def note(text, focusable=False):
    """A wrapped label. FOCUSABLE notes can be reached with Tab, so a
    screen reader user hears warnings without searching for them."""
    item = Gtk.Label(label=text, xalign=0)
    item.set_line_wrap(True)
    item.set_max_width_chars(70)
    if focusable:
        item.set_selectable(True)
        item.set_can_focus(True)
        item.get_accessible().set_name(text)
    return item


def heading(text):
    item = Gtk.Label(xalign=0)
    item.set_markup(f"<b>{GLib.markup_escape_text(text)}</b>")
    return item


def combo(choices, active=None):
    """A combo box of (key, text). get_active_id() gives the key."""
    item = Gtk.ComboBoxText()
    for key, text in choices:
        item.append(key, text)
    if active is not None and not item.set_active_id(active):
        item.append(active, active)
        item.set_active_id(active)
    elif active is None and choices:
        item.set_active(0)
    return item


def set_combo(item, key, text=None):
    if not item.set_active_id(key):
        item.append(key, text or key)
        item.set_active_id(key)


def spin(low, high, step, value=None):
    item = Gtk.SpinButton.new_with_range(low, high, step)
    item.set_numeric(True)
    if value is not None:
        item.set_value(value)
    return item


class Form(Gtk.Grid):
    """Label and control rows. Each label has a mnemonic bound to its
    control, and the control gets the label as its accessible name."""

    def __init__(self):
        super().__init__(column_spacing=12, row_spacing=8)
        self.rows = 0

    def attach(self, child, left, top, width, height):
        super().attach(child, left, top, width, height)
        self._in_reading_order()

    def _in_reading_order(self):
        """A GtkGrid keeps its children newest first, and the screen reader
        gets them in that order. So Linda found every label after its
        field, not before it, took the labels for the window's own text and
        read them all, from the last field up, when a window opened. The
        children are put back top to bottom, left to right: GtkGrid puts
        each one it is given first, so they are given last one first."""
        children = self.get_children()

        def place(widget):
            return tuple(self.child_get_property(widget, key)
                         for key in ("top-attach", "left-attach", "width", "height"))
        wanted = sorted(children, key=place)
        if children == wanted:
            return
        top = self.get_toplevel()
        focus = top.get_focus() if isinstance(top, Gtk.Window) else None
        placed = [(widget, place(widget)) for widget in wanted]
        for widget in children:
            Gtk.Container.remove(self, widget)
        for widget, (row, column, width, height) in reversed(placed):
            Gtk.Grid.attach(self, widget, column, row, width, height)
        if focus is not None and focus in children:
            focus.grab_focus()

    def add(self, text, control, extra=None):
        label = Gtk.Label.new_with_mnemonic(text)
        label.set_xalign(0)
        label.set_mnemonic_widget(control)
        name(control, text)
        self.attach(label, 0, self.rows, 1, 1)
        control.set_hexpand(True)
        self.attach(control, 1, self.rows, 1 if extra else 2, 1)
        if extra:
            self.attach(extra, 2, self.rows, 1, 1)
        self.rows += 1
        return control

    def add_wide(self, widget):
        self.attach(widget, 0, self.rows, 3, 1)
        self.rows += 1
        return widget

    def check(self, text, active=False):
        item = Gtk.CheckButton.new_with_mnemonic(text)
        item.set_active(active)
        return self.add_wide(item)


def list_view(title, columns, types=None, toggle=None):
    """A Gtk.TreeView in a scrolled window. COLUMNS are titles of text
    columns; TOGGLE (title) adds a check column first, model column 0.
    The rows have no letter keys of their own, so the screen reader's
    search by first letter keeps working."""
    types = types or ([bool] if toggle else []) + [str] * len(columns) + [str]
    store = Gtk.ListStore(*types)
    tree = Gtk.TreeView(model=store)
    tree.set_headers_visible(True)
    name(tree, title)
    offset = 0
    if toggle:
        renderer = Gtk.CellRendererToggle()
        tree.append_column(Gtk.TreeViewColumn(toggle, renderer, active=0))
        offset = 1
    for index, text in enumerate(columns):
        renderer = Gtk.CellRendererText()
        column = Gtk.TreeViewColumn(text, renderer, text=index + offset)
        column.set_resizable(True)
        tree.append_column(column)
    scroll = Gtk.ScrolledWindow()
    scroll.set_shadow_type(Gtk.ShadowType.IN)
    scroll.set_min_content_height(140)
    scroll.add(tree)
    return store, tree, scroll


def selected_index(tree):
    model, it = tree.get_selection().get_selected()
    return model.get_path(it).get_indices()[0] if it is not None else None


def select_index(tree, index):
    model = tree.get_model()
    if index is None or not len(model):
        return
    index = max(0, min(index, len(model) - 1))
    path = Gtk.TreePath.new_from_indices([index])
    tree.set_cursor(path)


def message(parent, text, kind=Gtk.MessageType.INFO, secondary=None):
    dialog = Gtk.MessageDialog(transient_for=parent, modal=True, message_type=kind,
                               buttons=Gtk.ButtonsType.CLOSE, text=str(text))
    if secondary:
        dialog.format_secondary_text(secondary)
    dialog.set_title(APP)
    dialog.run()
    dialog.destroy()


def error(parent, exc):
    text = getattr(exc, "stderr", None) or exc
    text = str(text).strip()
    for prefix in ("internal error: ", "operation failed: "):
        if text.startswith(prefix):
            text = text[len(prefix):]
    message(parent, text or "Something went wrong.", Gtk.MessageType.ERROR)


def ask(parent, question, buttons, default=None, secondary=None):
    """BUTTONS: [(text, response)]. Returns the response."""
    dialog = Gtk.MessageDialog(transient_for=parent, modal=True, message_type=Gtk.MessageType.QUESTION,
                               text=question)
    dialog.set_title(APP)
    if secondary:
        dialog.format_secondary_text(secondary)
    for text, response in buttons:
        dialog.add_button(text, response)
    if default is not None:
        dialog.set_default_response(default)
    response = dialog.run()
    dialog.destroy()
    return response


def confirm(parent, question, yes, secondary=None):
    return ask(parent, question, [("_Cancel", Gtk.ResponseType.CANCEL), (yes, Gtk.ResponseType.OK)],
               Gtk.ResponseType.OK, secondary) == Gtk.ResponseType.OK


def ask_text(parent, title, label, initial="", ok="_OK"):
    dialog = Gtk.Dialog(title=title, transient_for=parent, modal=True)
    dialog.add_buttons("_Cancel", Gtk.ResponseType.CANCEL, ok, Gtk.ResponseType.OK)
    dialog.set_default_response(Gtk.ResponseType.OK)
    form = Form()
    form.set_border_width(12)
    entry = form.add(label, Gtk.Entry(text=initial, activates_default=True))
    dialog.get_content_area().add(form)
    dialog.show_all()
    entry.grab_focus()
    response = dialog.run()
    text = entry.get_text().strip()
    dialog.destroy()
    return text if response == Gtk.ResponseType.OK and text else None


def choose_file(parent, title, action=Gtk.FileChooserAction.OPEN, patterns=None, current=None,
                folder=None, filename=None):
    chooser = Gtk.FileChooserDialog(title=title, transient_for=parent, action=action)
    ok = "_Save" if action == Gtk.FileChooserAction.SAVE else (
        "_Choose" if action == Gtk.FileChooserAction.SELECT_FOLDER else "_Open")
    chooser.add_buttons("_Cancel", Gtk.ResponseType.CANCEL, ok, Gtk.ResponseType.OK)
    chooser.set_default_response(Gtk.ResponseType.OK)
    chooser.set_do_overwrite_confirmation(True)
    for title_, globs in patterns or []:
        flt = Gtk.FileFilter()
        flt.set_name(title_)
        for glob in globs:
            flt.add_pattern(glob)
        chooser.add_filter(flt)
    if patterns:
        everything = Gtk.FileFilter()
        everything.set_name("All files")
        everything.add_pattern("*")
        chooser.add_filter(everything)
    if current:
        chooser.set_filename(current)
    elif folder:
        chooser.set_current_folder(str(folder))
    if filename and action == Gtk.FileChooserAction.SAVE:
        chooser.set_current_name(filename)
    result = chooser.get_filename() if chooser.run() == Gtk.ResponseType.OK else None
    chooser.destroy()
    return result


def nocase(pattern):
    return "".join(f"[{c.lower()}{c.upper()}]" if c.isalpha() else c for c in pattern)


class Job(Gtk.Dialog):
    """Run WORK(progress, cancelled) in a thread with a progress bar.
    progress(fraction) may be called from the thread. Returns
    (result, exception)."""

    def __init__(self, parent, title, text):
        super().__init__(title=title, transient_for=parent, modal=True)
        self.set_deletable(False)
        self.cancel_requested = False
        self.add_button("_Cancel", Gtk.ResponseType.CANCEL)
        box = self.get_content_area()
        box.set_spacing(8)
        box.set_border_width(12)
        box.add(note(text))
        self.bar = Gtk.ProgressBar(show_text=True)
        name(self.bar, title)
        box.add(self.bar)
        self.last_spoken = -1
        self.connect("response", self.on_response)

    def on_response(self, _, response):
        if response == Gtk.ResponseType.CANCEL:
            self.cancel_requested = True
            self.bar.set_text("Stopping")

    def set_fraction(self, fraction):
        if fraction is None:
            self.bar.pulse()
            return False
        self.bar.set_fraction(min(1.0, fraction))
        percent = int(fraction * 100)
        self.bar.set_text(f"{percent} percent")
        if percent // 25 != self.last_spoken and percent < 100:
            self.last_spoken = percent // 25
            if percent:
                announce(self, f"{percent} percent")
        return False

    def run_work(self, work):
        outcome = {}
        loop = GLib.MainLoop()

        def progress(fraction):
            GLib.idle_add(self.set_fraction, fraction)

        def thread():
            try:
                outcome["result"] = work(progress, lambda: self.cancel_requested)
            except Exception as exc:  # shown to the person as a plain error
                outcome["error"] = exc
            GLib.idle_add(loop.quit)

        self.show_all()
        pulse = GLib.timeout_add(500, lambda: (self.bar.pulse() if self.bar.get_fraction() == 0 else None) or True)
        threading.Thread(target=thread, daemon=True).start()
        loop.run()
        GLib.source_remove(pulse)
        self.destroy()
        return outcome.get("result"), outcome.get("error")


def run_job(parent, title, text, work):
    return Job(parent, title, text).run_work(work)
