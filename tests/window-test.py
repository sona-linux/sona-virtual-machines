#!/usr/bin/env python3
"""The window test. Run it only through tests/window-test.sh.

The real window on a hidden display, used by its keys (xdotool), and
read the way a screen reader reads it (the accessibility bus): it makes
a machine in the New machine window, starts it, goes back to the list,
takes a snapshot, forces the machine off, puts the snapshot back, adds a
shared folder in Settings, and starts the machine again. The machine
then boots a very small Linux (tests/guest.nix), which writes into the
shared folder. What the window announces is spoken through spd-say,
which here is a stand-in that only writes it to a log.
"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from xml.etree import ElementTree as ET

import gi

gi.require_version("Atspi", "2.0")
from gi.repository import Atspi  # noqa: E402

import libvirt  # noqa: E402

BASE = Path(os.environ.get("SVM_TEST_DIR", "/nonexistent"))
WORK = BASE / "work"
EVENTS = BASE / "events.jsonl"
FAILED = []
NAME = "Window test"


def check(ok, text):
    print(("PASS " if ok else "FAIL ") + text, flush=True)
    if not ok:
        FAILED.append(text)
    return ok


def stop(text):
    print("STOP " + text, flush=True)
    sys.exit(2)


# The listener: a second process that writes what a screen reader would
# hear (focus and announcements) to EVENTS, one line in one write, and
# speaks the announcements with spd-say (the stand-in).

def listen():
    Atspi.init()
    fd = os.open(EVENTS, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)

    def write(line):
        line["t"] = time.time()
        os.write(fd, (json.dumps(line) + "\n").encode())

    def on_event(event, *_):
        try:
            if event.type.startswith("object:state-changed:focused"):
                if not event.detail1:
                    return
                source = event.source
                name = source.get_name() or ""
                if not name and source.get_child_count():
                    # A list row is read by its label, as a screen reader does.
                    name = source.get_child_at_index(0).get_name() or ""
                write({"kind": "focus", "role": source.get_role_name(), "name": name})
            elif event.type.startswith("object:announcement"):
                data = event.any_data
                text = data if isinstance(data, str) else getattr(data, "get_string", lambda: str(data))()
                write({"kind": "say", "text": text})
                subprocess.run(["spd-say", "--", text], check=False)
            elif event.type.startswith("window:activate"):
                write({"kind": "window", "name": event.source.get_name() or ""})
        except Exception as exc:  # noqa: BLE001  (a window going away while it is read)
            # "appears to be hung": the window was busy for a moment (opening
            # Settings builds every page); a note, not a mistake.
            write({"kind": "slow" if "hung" in str(exc) else "error", "text": repr(exc)})

    listener = Atspi.EventListener.new(on_event)
    for kind in ("object:state-changed:focused", "object:announcement", "window:activate"):
        listener.register(kind)
    write({"kind": "ready"})
    Atspi.event_main()


def events():
    try:
        text = EVENTS.read_text()
    except OSError:
        return []
    lines = text.split("\n")[:-1]  # the last one may still be being written
    return [json.loads(line) for line in lines if line]


def wait(predicate, seconds=20.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(0.2)
    return predicate()


def said(fragment, since):
    return wait(lambda: any(e["kind"] == "say" and fragment in e["text"] and e["t"] >= since for e in events()))


def focused(fragment, since, seconds=10.0):
    return wait(lambda: any(e["kind"] == "focus" and fragment in e["name"] and e["t"] >= since
                            for e in events()), seconds)


def last_focus():
    found = [e for e in events() if e["kind"] == "focus"]
    return f"{found[-1]['role']} {found[-1]['name']!r}" if found else "nothing"


# What a screen reader finds in a window -----------------------------------

FIELDS = ["Name", "System type", "Installer disc", "Architecture", "Firmware", "Memory in MiB",
          "Processors", "Disk size in GiB"]
LABELS = (Atspi.Role.LABEL, Atspi.Role.STATIC)
# Containers a screen reader looks into for a dialog's own text (NVDA's
# getDialogText, which Linda follows).
INSIDE = (Atspi.Role.FILLER, Atspi.Role.PANEL, Atspi.Role.UNKNOWN, Atspi.Role.SECTION,
          Atspi.Role.SCROLL_PANE, Atspi.Role.VIEWPORT, Atspi.Role.GROUPING)


def window_named(title):
    Atspi.init()
    desktop = Atspi.get_desktop(0)
    for a in range(desktop.get_child_count()):
        app = desktop.get_child_at_index(a)
        for w in range(app.get_child_count() if app else 0):
            win = app.get_child_at_index(w)
            if win is not None and win.get_name() == title:
                return win
    return None


def shown(node):
    return node.get_state_set().contains(Atspi.StateType.SHOWING)


def children(node):
    return [c for c in (node.get_child_at_index(i) for i in range(node.get_child_count())) if c is not None]


def labels_in_order(node, found=None):
    found = [] if found is None else found
    for child in children(node):
        if child.get_role() in LABELS and shown(child):
            found.append(child.get_name())
        labels_in_order(child, found)
    return found


def dialog_text(node):
    """The text a screen reader says when the window opens: its labels,
    except a label just before a control of the same name (that is the
    control's own label, said with the control)."""
    said = []
    kids = [c for c in children(node) if shown(c)]
    for index, child in enumerate(kids):
        role = child.get_role()
        if role in INSIDE:
            said += dialog_text(child)
            continue
        if role not in LABELS or not child.get_name():
            continue
        after = kids[index + 1] if index + 1 < len(kids) else None
        if after is not None and after.get_role() not in LABELS + (Atspi.Role.PUSH_BUTTON, Atspi.Role.SEPARATOR) \
                and after.get_name() == child.get_name():
            continue
        said.append(child.get_name())
    return said


def related(node, kind):
    names = []
    for relation in node.get_relation_set():
        if relation.get_relation_type() == kind:
            names += [relation.get_target(i).get_name() for i in range(relation.get_n_targets())]
    return names


def fields_read_right(title):
    """The window's fields: in reading order, each label tied to its own
    field both ways, and no field name said as text of its own."""
    win = window_named(title)
    if win is None:
        return check(False, f"{title}: the window is on the accessibility bus")
    order = [name for name in labels_in_order(win) if name in FIELDS]
    check(order == FIELDS, f"{title}: the field names come top to bottom ({order})")
    loose = [name for name in dialog_text(win) if name in FIELDS]
    check(not loose, f"{title}: no field name is read as the window's text ({loose})")
    wrong = []

    def walk(node):
        for child in children(node):
            name = child.get_name()
            if child.get_role() in LABELS and name in FIELDS and related(child, Atspi.RelationType.LABEL_FOR) != [name]:
                wrong.append(f"label {name} -> {related(child, Atspi.RelationType.LABEL_FOR)}")
            elif child.get_role() not in LABELS and name in FIELDS \
                    and related(child, Atspi.RelationType.LABELLED_BY) != [name]:
                wrong.append(f"field {name} <- {related(child, Atspi.RelationType.LABELLED_BY)}")
            walk(child)
    walk(win)
    check(not wrong, f"{title}: each label is for its own field, and each field is labelled by it ({wrong})")


def key(*names):
    subprocess.run(["xdotool", "key", "--delay", "80", *names], check=True)
    time.sleep(0.5)


def type_text(text):
    subprocess.run(["xdotool", "type", "--delay", "40", text], check=True)
    time.sleep(0.3)


def alert_text():
    """The words of an open message window (an error, a question), as a
    screen reader would read them; "" when there is none."""
    Atspi.init()
    found = []

    def walk(node, depth=0):
        if node is None or depth > 12 or len(found) > 20:
            return
        try:
            role = node.get_role()
            if role in (Atspi.Role.LABEL, Atspi.Role.STATIC) and node.get_name():
                found.append(node.get_name())
            for i in range(node.get_child_count()):
                walk(node.get_child_at_index(i), depth + 1)
        except Exception:  # noqa: BLE001
            return
    desktop = Atspi.get_desktop(0)
    for a in range(desktop.get_child_count()):
        app = desktop.get_child_at_index(a)
        for w in range(app.get_child_count() if app else 0):
            win = app.get_child_at_index(w)
            if win is not None and win.get_role() == Atspi.Role.ALERT:
                walk(win)
    return " ".join(found)


def pointer_over_window(dx=0, dy=0):
    """The mouse pointer over the middle of the window, a little below its
    buttons: over the guest screen when it is open."""
    # The active window: GTK also makes small hidden windows of the same name.
    active = subprocess.run(["xdotool", "getactivewindow"], capture_output=True, text=True,
                            check=True).stdout.strip()
    shell = subprocess.run(["xdotool", "getwindowgeometry", "--shell", active],
                           capture_output=True, text=True, check=True).stdout
    size = dict(line.split("=", 1) for line in shell.split())
    x = int(size["X"]) + int(size["WIDTH"]) // 2 + dx
    y = int(size["Y"]) + int(size["HEIGHT"]) // 2 + 40 + dy
    subprocess.run(["xdotool", "mousemove", str(x), str(y)], check=True)
    time.sleep(0.3)


def captured_since(since):
    return any(e["kind"] == "say" and "captured" in e["text"].lower() and "already" not in e["text"].lower()
               and e["t"] >= since for e in events())


def state(domain):
    code = domain.state()[0]
    return {libvirt.VIR_DOMAIN_RUNNING: "running", libvirt.VIR_DOMAIN_SHUTOFF: "off",
            libvirt.VIR_DOMAIN_PAUSED: "paused"}.get(code, str(code))


def prove_private():
    run = os.environ.get("XDG_RUNTIME_DIR", "")
    if run != str(BASE / "run") or not run.startswith("/tmp/"):
        stop(f"XDG_RUNTIME_DIR is {run!r}, not the private folder")
    if os.environ.get("HOME") != str(BASE / "home"):
        stop("HOME is not private")
    if os.environ.get("DISPLAY") in (None, "", ":0", ":0.0"):
        stop("no private display")
    stand_in = subprocess.run(["sh", "-c", "command -v spd-say"], capture_output=True, text=True).stdout.strip()
    if stand_in != str(BASE / "stand-ins" / "spd-say"):
        stop(f"spd-say is {stand_in!r}, not the stand-in")
    libvirt.registerErrorHandler(lambda *_: None, None)
    conn = libvirt.open("qemu:///session")
    pidfile = Path(run) / "libvirt" / "virtqemud.pid"
    if not pidfile.exists():
        stop("the libvirt session daemon is not in the private folder")
    environ = Path(f"/proc/{pidfile.read_text().strip()}/environ").read_bytes().split(b"\0")
    if f"XDG_RUNTIME_DIR={run}".encode() not in environ:
        stop("the libvirt session daemon is not the private one")
    if conn.listAllDomains():
        stop("the private libvirt session already has machines")
    check(True, "private world: HOME, XDG_RUNTIME_DIR, display, libvirt session, stand-in spd-say")
    return conn


def main():
    conn = prove_private()
    WORK.mkdir(parents=True, exist_ok=True)
    # An installer disc for the New machine window (it only has to be a disc).
    (WORK / "disc").mkdir(exist_ok=True)
    (WORK / "disc" / "readme.txt").write_text("A test disc.\n")
    subprocess.run(["xorriso", "-as", "mkisofs", "-quiet", "-V", "TESTDISC", "-o", str(WORK / "installer.iso"),
                    str(WORK / "disc")], check=True)
    shared = WORK / "shared"
    shared.mkdir(exist_ok=True)
    (shared / "from-host.txt").write_text("hello from the host\n")

    listener = subprocess.Popen([sys.executable, "-I", __file__, "--listen"],
                                stdout=open(BASE / "listener.log", "w"), stderr=subprocess.STDOUT)
    if not wait(lambda: any(e["kind"] == "ready" for e in events()), 20):
        stop("the accessibility listener did not start")
    program = Path(os.environ["SVM_PROGRAM"]) / "bin" / "sona-virtual-machines"
    # The system libvirt of this computer is never asked: turned off.
    env = dict(os.environ, SONA_VM_SYSTEM_URI="none")
    since = time.time()
    window = subprocess.Popen([str(program)], env=env, stdout=open(BASE / "program.log", "w"),
                              stderr=subprocess.STDOUT)
    try:
        run_steps(conn, since, shared)
    finally:
        if window.poll() is None:
            window.terminate()
            try:
                window.wait(15)
            except subprocess.TimeoutExpired:
                window.kill()
        for domain in conn.listAllDomains():
            if domain.isActive():
                domain.destroy()
        conn.close()
        listener.terminate()
        listener.wait(10)
    spoken = (BASE / "stand-ins.log").read_text() if (BASE / "stand-ins.log").exists() else ""
    check("spd-say" in spoken and NAME in spoken,
          f"what the window announced went to the stand-in spd-say ({spoken.count('spd-say')} lines)")
    print(f"{len(FAILED)} failed" if FAILED else "All checks passed.", flush=True)
    return 1 if FAILED else 0


def run_steps(conn, since, shared):
    found = subprocess.run(["xdotool", "search", "--sync", "--name", "^Sona Virtual Machines$"],
                           capture_output=True, text=True, timeout=60).stdout.split()
    if not found:
        stop("the window did not open")
    subprocess.run(["xdotool", "windowactivate", "--sync", found[0]], check=False, timeout=20)
    check(focused("Virtual machines", since, 20), f"the window opens on the machine list ({last_focus()})")

    # 1. A new machine, in the New virtual machine window.
    t = time.time()
    key("ctrl+n")
    check(focused("Name", t), f"Control+N opens New virtual machine, on Name ({last_focus()})")
    fields_read_right("New virtual machine")
    type_text(NAME)
    key("alt+d")
    check(focused("Installer disc", t), f"Alt+D goes to Installer disc ({last_focus()})")
    type_text(str(WORK / "installer.iso"))
    key("alt+m")
    key("ctrl+a")
    type_text("512")
    key("alt+z")
    key("ctrl+a")
    type_text("1")
    key("alt+n")
    key("Return")
    check(wait(lambda: NAME in [d.name() for d in conn.listAllDomains()], 30), "Enter makes the machine")
    check(said(f"{NAME} created", t), "and the window says it was made")
    domain = conn.lookupByName(NAME)
    root = ET.fromstring(domain.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE))
    check(root.findtext("memory") is not None and int(root.findtext("memory")) == 512 * 1024,
          f"with the memory typed in ({root.findtext('memory')} KiB)")
    check(focused("Virtual machines", t), f"back on the machine list ({last_focus()})")

    # 2. Enter starts it and opens its screen; Shift+F12 goes back. The
    # pointer is over the window, as it may well be for a person who does
    # not see it: the keyboard must stay theirs until they ask.
    pointer_over_window()
    t = time.time()
    key("Return")
    check(wait(lambda: state(domain) == "running", 30), "Enter starts the machine")
    check(said(f"{NAME} started", t), "and the window says so")
    check(said("Guest screen", t), "its screen opens")
    pointer_over_window(5, 5)
    time.sleep(3)
    check(not captured_since(t), "with the pointer over the screen, the keyboard is not captured by itself")
    t = time.time()
    key("ctrl+alt+g")
    check(said("Keyboard and mouse captured", t), "Control+Alt+G captures the keyboard and mouse")
    t = time.time()
    key("Control_L+Alt_L")
    check(said("Keyboard released", t), "Control and Alt together, alone, release them")
    t = time.time()
    pointer_over_window(-20, 10)
    pointer_over_window(15, -5)
    time.sleep(3)
    check(not captured_since(t), "moving the pointer over the screen does not capture them again")
    t = time.time()
    subprocess.run(["xdotool", "click", "1"], check=True)
    check(said("Keyboard and mouse captured", t), "a click into the screen captures them")
    t = time.time()
    key("Control_L+Alt_L")
    check(said("Keyboard released", t), "and Control and Alt release them again")
    t = time.time()
    key("shift+F12")
    check(said("Virtual machines", t), "Shift+F12 goes back to the list")
    check(focused("Virtual machines", t), f"with the keyboard on the list ({last_focus()})")

    # 3. A snapshot while it runs.
    t = time.time()
    key("ctrl+shift+t")
    check(focused("Snapshot name", t), f"Control+Shift+T asks for the snapshot's name ({last_focus()})")
    key("ctrl+a")
    type_text("Before-off")
    key("Return")
    check(wait(lambda: "Before-off" in [s.getName() for s in domain.listAllSnapshots(0)], 60),
          "Enter takes the snapshot")
    check(said("Snapshot Before-off taken", t), "and the window says so")

    # 4. Force off, then put the snapshot back.
    t = time.time()
    key("ctrl+shift+f")
    key("alt+f")
    check(wait(lambda: state(domain) == "off", 30), "Control+Shift+F, then Force off, turns it off")
    check(said(f"{NAME} forced off", t), "and the window says so")
    t = time.time()
    key("ctrl+shift+h")
    check(focused("Snapshots", t), f"Control+Shift+H opens the snapshots ({last_focus()})")
    key("alt+r")
    key("alt+r")
    check(wait(lambda: state(domain) == "running", 60), "Revert to snapshot brings the running machine back")
    check(said("Reverted to Before-off", t), "and the window says so")
    key("Escape")
    t = time.time()
    key("ctrl+shift+f")
    key("alt+f")
    check(wait(lambda: state(domain) == "off", 30), "forced off again, for the shared folder")

    # 5. A shared folder, in Settings. The machine is called a Windows
    # machine first, so saving the folder must mark it for the setup in
    # Windows (sonavm/winshares.py); the small Linux in it does not care.
    marker = "metadata/{urn:sona:virtual-machines}machine"
    root = ET.fromstring(domain.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE))
    root.find(marker).set("os", "windows11")
    conn.defineXML(ET.tostring(root, encoding="unicode"))
    t = time.time()
    key("alt+Return")
    check(focused("General", t), f"Alt+Enter opens Settings, on General ({last_focus()})")
    for _ in range(10):
        key("Down")
    check(focused("Shared folders", t), f"Down goes to Shared folders ({last_focus()})")
    key("Tab")
    t = time.time()
    key("alt+a")
    check(focused("Folder", t), f"Alt+A opens Add shared folder ({last_focus()})")
    key("ctrl+a")
    type_text(str(shared))
    key("alt+s")
    key("ctrl+a")
    type_text("hostshare")
    key("Return")
    # virtiofs needs shared memory: the window turns it on and says so.
    time.sleep(1)
    key("Return")
    check(said("Shared folder added", t), "the shared folder is added")
    key("ctrl+s")
    root = None

    def shares():
        nonlocal root
        root = ET.fromstring(domain.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE))
        return [(fs.find("source").get("dir"), fs.find("target").get("dir"))
                for fs in root.findall("devices/filesystem")]
    check(wait(lambda: shares() == [(str(shared), "hostshare")], 20), f"Control+S saves it ({shares()})")
    check(root.find("memoryBacking/access") is not None, "with shared memory for virtiofs")
    check(root.find(marker).get("shares-setup") == "pending",
          "saving a virtiofs folder of a Windows machine marks it for the setup in Windows")
    t = time.time()
    key("alt+m")
    key("h")
    check(said("are set up in Windows when it runs", t),
          "Machine, Set up shared folders in Windows says when it happens")
    root = ET.fromstring(domain.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE))

    # The machine gets a very small Linux (as if one were installed in
    # it): its kernel and initrd, started directly.
    guest = Path(os.environ["SVM_TOOLS"]) / "guest"
    os_node = root.find("os")
    for tag, value in (("kernel", guest / "bzImage"), ("initrd", guest / "initrd"),
                       ("cmdline", "console=ttyS0 panic=-1")):
        node = ET.SubElement(os_node, tag)
        node.text = str(value.resolve()) if isinstance(value, Path) else value
    conn.defineXML(ET.tostring(root, encoding="unicode"))

    # 6. Start it from the list; the guest writes into the shared folder.
    t = time.time()
    key("ctrl+r")
    if not check(said(f"{NAME} started", t), "Control+R starts it with the shared folder"):
        print(f"NOTE the window says: {alert_text() or 'nothing'}", flush=True)
        stop("the machine did not start with its shared folder")
    written = shared / "from-guest.txt"
    check(wait(written.exists, 120), "the guest wrote into the shared folder")
    if written.exists():
        check("hello from the host" in written.read_text(),
              f"after reading the host's file through it ({written.read_text().strip()!r})")
    check(wait(lambda: state(domain) == "off", 60), "and then the guest powered itself off")
    root = ET.fromstring(domain.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE))
    check(root.find("os/kernel") is not None, "the window kept the machine's own settings it does not show")

    # 7. Quit.
    key("ctrl+q")
    check(wait(lambda: not subprocess.run(["xdotool", "search", "--name", "^Sona Virtual Machines$"],
                                          capture_output=True).stdout.strip(), 20), "Control+Q quits")
    errors = [e for e in events() if e["kind"] == "error"]
    check(not errors, f"the listener read everything ({errors[:3]})")
    slow = [e for e in events() if e["kind"] == "slow"]
    if slow:
        print(f"NOTE the window was busy and did not answer the accessibility bus at once {len(slow)} time(s)",
              flush=True)


if __name__ == "__main__":
    if sys.argv[1:] == ["--listen"]:
        listen()
    else:
        sys.exit(main())
