"""When a USB device is plugged in while a machine's screen is open, ask
whether it goes to that machine or stays on this computer, as VMware
does. The answer can be remembered for that kind of device and that
machine, in ~/.config/sona-virtual-machines/usb-choices.json."""
import json
import os
from pathlib import Path

CONNECT, KEEP = "connect", "keep"


def choices_file():
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return Path(base) / "sona-virtual-machines" / "usb-choices.json"


def load_choices(path=None):
    path = path or choices_file()
    try:
        with open(path) as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_choices(data, path=None):
    path = path or choices_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w") as handle:
        json.dump(data, handle, indent=2, sort_keys=True)
    os.replace(tmp, path)


def remembered(machine, device_id, path=None):
    """CONNECT, KEEP, or None when the person is to be asked."""
    answer = load_choices(path).get(machine, {}).get(device_id)
    return answer if answer in (CONNECT, KEEP) else None


def remember(machine, device_id, answer, path=None):
    data = load_choices(path)
    data.setdefault(machine, {})[device_id] = answer
    save_choices(data, path)


def forget(machine=None, path=None):
    """Forget the answers for one machine, or for all."""
    data = load_choices(path)
    if machine is None:
        data = {}
    else:
        data.pop(machine, None)
    save_choices(data, path)


def describe(device):
    """(readable name, "vvvv:pppp") of a SPICE USB device."""
    try:
        text = device.get_description("%s|%s|%04x|%04x")
        maker, product, vendor, product_id = (text.split("|") + ["", "", "", ""])[:4]
    except Exception:
        return "A USB device", ""
    label = " ".join(part for part in (maker.strip(), product.strip()) if part) or "A USB device"
    return label, f"{vendor}:{product_id}"


def to_connect(machine, devices, connected=None, path=None):
    """The devices plugged in now that the person chose to always send to
    MACHINE and that are not connected yet: [(device, readable name)].
    When the screen opens, these are connected without asking."""
    result = []
    for device in devices:
        label, ident = describe(device)
        if not ident or remembered(machine, ident, path) != CONNECT:
            continue
        if connected is not None and connected(device):
            continue
        result.append((device, label))
    return result


def ask(parent, device_name, machine_name):
    """The question, in a small window a screen reader reads at once.
    Returns (CONNECT or KEEP, remember)."""
    from gi.repository import Gtk

    from .ui import name
    dialog = Gtk.Dialog(title="USB device plugged in", transient_for=parent, modal=True)
    dialog.add_button("_Keep on this computer", Gtk.ResponseType.CANCEL)
    dialog.add_button(f"_Connect to {machine_name}", Gtk.ResponseType.OK)
    dialog.set_default_response(Gtk.ResponseType.OK)
    area = dialog.get_content_area()
    area.set_spacing(8)
    area.set_border_width(12)
    text = Gtk.Label(label=f"{device_name} was plugged in. Connect it to {machine_name}, or keep it on "
                           "this computer?", xalign=0, wrap=True, max_width_chars=60)
    text.set_can_focus(False)
    area.add(text)
    keep = Gtk.CheckButton.new_with_mnemonic("_Remember this for this device and this machine")
    area.add(keep)
    name(dialog, "USB device plugged in")
    dialog.get_accessible().set_description(text.get_text())
    dialog.show_all()
    dialog.get_widget_for_response(Gtk.ResponseType.OK).grab_focus()
    response = dialog.run()
    remember_it = keep.get_active()
    dialog.destroy()
    return (CONNECT if response == Gtk.ResponseType.OK else KEEP), remember_it


PERMISSION_HELP = ("This computer does not let programs hand USB devices to a machine yet. On NixOS, "
                   "virtualisation.spiceUSBRedirection.enable = true; in the system settings allows it.")

CHANNEL_HELP = ("Each machine can take a few devices from the screen window at once. If it has fewer "
                "than four, shut it down and start it again: then it gets four.")


def help_for(message):
    """A sentence to add to an error from connecting a USB device."""
    text = (message or "").lower()
    if "channel" in text:
        return CHANNEL_HELP
    if any(word in text for word in ("permission", "access", "denied", "acl")):
        return PERMISSION_HELP
    return ""
