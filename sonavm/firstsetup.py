"""Windows by itself: the discs go away when the setup is finished.

A machine made with "Install Windows by itself" has three discs in it:
the Windows installer, the Windows drivers disc (virtio-win) and the
small setup disc (unattend.py), whose answer file holds the Windows
password. The first sign-in script writes "Finished." to
C:\\Sona\\setup.log after the drivers, the guest agent and NVDA. Once the
guest agent answers and that line is there, the main window calls
finish(): every CD and DVD drive is ejected, at once and in the saved
settings, the setup disc file is deleted, and the machine is marked
unattended="done". As vmctl does at the end of its Windows installs
(github.com/sona-groop/vmctl-accessible-vms); written anew here.

The drives themselves stay, empty, for discs the person puts in later.
"""
from pathlib import Path

from . import host
from . import machinexml as mx
from . import winshares

LOG_PATH = "C:\\Sona\\setup.log"


def waiting(root):
    """True while the Windows setup of this machine is not finished.
    "pending" too: the window marks it "started" when it starts the new
    machine, but a machine whose first start failed and was started
    again some other way stays "pending"."""
    return mx.mark_get(root, "unattended") in ("pending", "started")


def finished(domain):
    """True when the first sign-in script wrote its last line."""
    try:
        text = winshares.read_file(domain, LOG_PATH)
    except winshares.AgentError:
        return False
    return any(line.rstrip().endswith(" Finished.") for line in text.splitlines())


# (When libvirt can't say, the disc counts as used: it is not deleted.)
def in_snapshots(domain, path):
    try:
        return any(path in snap.getXMLDesc(0) for snap in domain.listAllSnapshots(0))
    except winshares.LibvirtError:
        return True


def in_other_machines(domain, path):
    try:
        for other in domain.connect().listAllDomains(0):
            if other.UUIDString() == domain.UUIDString():
                continue
            if path in other.XMLDesc(winshares.INACTIVE):
                return True
    except winshares.LibvirtError:
        return True
    return False


def disc_name(path, setup):
    """What the person hears for an ejected disc."""
    name = Path(path).name
    if setup and path == setup:
        return "the setup disc"
    if name.lower().startswith("virtio-win") or host.is_virtio_win(path):
        return f"the drivers disc ({name})"
    return f"the disc {name}"


def finish(domain):
    """Eject every disc, delete the setup disc, mark the setup done.
    Returns (what the ejected discs are called, in drive order, what
    happened to the setup disc: "deleted", "kept" or None)."""
    root = mx.parse(domain.XMLDesc(winshares.INACTIVE))
    setup = mx.mark_get(root, "setup-disc")
    paths = []
    if domain.isActive():
        live = mx.parse(domain.XMLDesc(0))
        for drive in mx.list_disks(live, "cdrom"):
            if drive["path"]:
                node = mx.set_media(live, drive["target"], None)
                domain.updateDeviceFlags(mx.device_xml(node), winshares.AFFECT_LIVE)
                paths.append(drive["path"])
    root = mx.parse(domain.XMLDesc(winshares.INACTIVE))
    for drive in mx.list_disks(root, "cdrom"):
        if drive["path"]:
            mx.set_media(root, drive["target"], None)
            if drive["path"] not in paths:
                paths.append(drive["path"])
    ejected = [disc_name(path, setup) for path in paths]
    # The Windows installer is the one disc that is neither of Sona's.
    others = [i for i, path in enumerate(paths) if ejected[i].startswith("the disc ")]
    if len(others) == 1:
        ejected[others[0]] = f"the Windows installer disc ({Path(paths[others[0]]).name})"
    mx.mark(root, unattended="done", setup_disc=None)
    domain.connect().defineXML(mx.to_string(root))
    disc = None
    if setup and Path(setup).exists():
        if in_snapshots(domain, setup) or in_other_machines(domain, setup):
            # A snapshot from during the setup, or a clone, still needs it.
            mx.mark(root, setup_disc=setup)
            domain.connect().defineXML(mx.to_string(root))
            disc = "kept"
        else:
            Path(setup).unlink(missing_ok=True)
            disc = "deleted"
    return ejected, disc


def spoken_list(items):
    if len(items) < 2:
        return "".join(items)
    return ", ".join(items[:-1]) + " and " + items[-1]


def notice(name, ejected, disc):
    """(summary, body) of the notification: the screen reader says it
    even when this window is not the one in front (on Sona, Linda speaks
    every notification), and it stays in the notifications list."""
    if ejected:
        summary = f"{name}: Windows setup is finished, and its discs were ejected"
        body = f"Ejected {spoken_list(ejected)}."
    else:
        summary = f"{name}: Windows setup is finished"
        body = "No disc was in its drives."
    if disc == "deleted":
        body += " The setup disc, which held the Windows password, was deleted."
    elif disc == "kept":
        body += " The setup disc, which holds the Windows password, was kept, because a snapshot or another machine uses it."
    return summary, body


def told(name, ejected, disc):
    summary, body = notice(name, ejected, disc)
    return f"{summary}. {body}"


class Watcher:
    """Called every few seconds with the person's running machines;
    returns what to tell the person, as (state, summary, body)."""

    def __init__(self, finished=None, finish=None):
        self.finished = finished or globals()["finished"]
        self.finish = finish or globals()["finish"]
        # Machines whose failure was told: it is tried again each time, but
        # said once, because everything said here is spoken.
        self.told = set()

    def step(self, domains):
        events = []
        for domain in domains:
            try:
                root = mx.parse(domain.XMLDesc(winshares.INACTIVE))
                if not waiting(root) or not domain.isActive() or not self.finished(domain):
                    continue
                ejected, disc = self.finish(domain)
                self.told.discard(domain.UUIDString())
                events.append(("done",) + notice(domain.name(), ejected, disc))
            except (winshares.LibvirtError, OSError, ValueError) as exc:
                if domain.UUIDString() in self.told:
                    continue
                self.told.add(domain.UUIDString())
                events.append(("failed", f"{domain.name()}: the setup discs could not be ejected",
                               f"{exc}. Settings, CD and DVD drives can eject them."))
        return events
