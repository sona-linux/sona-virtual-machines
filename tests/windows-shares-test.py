#!/usr/bin/env python3
"""The shared folders in a real Windows guest, set up by themselves
(sonavm/winshares.py). Long: the first run installs Windows by itself
(30 to 60 minutes), later runs reuse that installation.

Run it only through tests/windows-shares-test.sh, which builds the
program and starts this inside tests/private-env.sh (a private HOME, XDG
folders, D-Bus, libvirt session and hidden display; no sound).

    tests/windows-shares-test.sh WINDOWS.iso

What it checks, with the program's own code (the watchers the window
runs every five seconds), and Windows downloading for real:
 0. (When Windows is installed anew.) Once the first sign-in script has
    set up NVDA, every disc is ejected, at once and in the saved
    settings, and the setup disc with the password is deleted.
 1. A virtiofs folder added while the machine is off marks it; after the
    start Windows downloads and installs WinFsp, starts the VirtIO-FS
    service, and the folder is drive Z:, read and written from both sides.
 2. A second folder added while the machine runs: the setup says to
    restart; after the restart both folders are drives (Z: and Y:)
    without the program doing anything (the startup task).
 3. With the VirtIO-FS service missing and no drivers disc, the guest
    tools are downloaded too, and the folders come back.
 4. Both folders removed: the drives go away.

The installed Windows is deleted with the private test world at the end.
SVM_WIN_KEEP=/tmp/svm-windows-keep keeps it there for the next run
(about 16 GB); delete that folder to get the space back.
"""
import faulthandler
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import libvirt

from sonavm import firstsetup, host, machines, winshares
from sonavm import machinexml as mx

faulthandler.register(signal.SIGUSR1)
FAILED = []
BASE = Path(os.environ.get("SVM_TEST_DIR", "/nonexistent"))
WORK = BASE / "work"
KEEP = Path(os.environ.get("SVM_WIN_KEEP") or BASE / "windows")
ISO = os.environ.get("SVM_WINDOWS_ISO", "")
REAL_VIRTIO = Path(os.environ.get("SVM_REAL_VIRTIO", ""))
NAME = "Shares test"


def say(text):
    print(time.strftime("%H:%M:%S ") + text, flush=True)


def check(ok, text):
    say(("PASS " if ok else "FAIL ") + text)
    if not ok:
        FAILED.append(text)
    return ok


def stop(text):
    say("STOP " + text)
    sys.exit(2)


def prove_private():
    run = os.environ.get("XDG_RUNTIME_DIR", "")
    if not run.startswith("/tmp/") or run != str(BASE / "run"):
        stop(f"XDG_RUNTIME_DIR is {run!r}, not the private folder")
    if os.environ.get("HOME") != str(BASE / "home"):
        stop("HOME is not private")
    if not str(host.data_dir()).startswith(str(BASE)):
        stop(f"the data folder {host.data_dir()} is not private")
    conn = machines.open_connection()
    names = [d.name() for d in conn.listAllDomains()]
    if names:
        stop(f"the private libvirt session already has machines: {names}")
    return conn


def ps(domain, text, wait=300):
    """PowerShell in the guest through the guest agent; (code, output)."""
    try:
        return winshares.powershell(domain, text, wait)
    except winshares.AgentError as exc:
        return -1, str(exc)


def wait_agent(domain, minutes, what):
    end = time.monotonic() + minutes * 60
    last = 0
    while time.monotonic() < end:
        if winshares.agent_answers(domain):
            return True
        if time.monotonic() - last > 300:
            last = time.monotonic()
            say(f"  still waiting for {what}")
        time.sleep(10)
    return False


def shut_down(domain, minutes=5):
    try:
        domain.shutdownFlags(libvirt.VIR_DOMAIN_SHUTDOWN_GUEST_AGENT)
    except libvirt.libvirtError:
        domain.shutdown()
    end = time.monotonic() + minutes * 60
    while time.monotonic() < end and domain.isActive():
        time.sleep(3)
    if domain.isActive():
        say("  the guest did not shut down; forcing it off")
        domain.destroy()


def lookup(conn):
    return conn.lookupByName(NAME)


# Making the machine ----------------------------------------------------

def make_machine(conn):
    disk, nvram = KEEP / "windows.qcow2", KEEP / "nvram.fd"
    drivers = host.virtio_win_path()
    drivers.parent.mkdir(parents=True, exist_ok=True)
    if REAL_VIRTIO.is_file() and not drivers.exists():
        drivers.symlink_to(REAL_VIRTIO)
    spec = {"name": NAME, "os": "windows11", "arch": "x86_64", "firmware": "uefi-secure", "tpm": True,
            "memory": 4096, "vcpus": 4, "sound_output": "spice", "sound": "none"}
    if disk.is_file():
        say(f"Reusing the installed Windows in {KEEP} (a new layer on top; the kept disk is not changed)")
        layer = host.disks_dir() / "layer.qcow2"
        subprocess.run(["qemu-img", "create", "-q", "-f", "qcow2", "-b", str(disk), "-F", "qcow2", str(layer)],
                       check=True)
        spec.update(disk=str(layer), disk_format="qcow2", disk_bus="virtio", net_model="virtio",
                    isos=[str(drivers)])
        domain = machines.create_machine(conn, spec)
        if nvram.is_file():
            target = mx.get_firmware(machines.inactive_xml(domain)).get("nvram") or machines.nvram_path(
                domain.UUIDString())
            shutil.copyfile(nvram, target)
        machines.start(conn, domain)
        if not check(wait_agent(domain, 15, "Windows to start"), "the kept Windows starts and its guest agent answers"):
            stop("no guest agent")
        return lookup(conn)

    if not ISO or not Path(ISO).is_file():
        stop("give the Windows installer disc: tests/windows-shares-test.sh WINDOWS.iso")
    say("Installing Windows by itself; this takes 30 to 60 minutes")
    spec.update(size=64, isos=[ISO, str(drivers)],
                unattend={"user": "sona", "password": "shares-test", "edition": "Pro", "language": "en-US"})
    domain = machines.create_machine(conn, spec)
    domain = machines.start(conn, domain)
    for _ in range(25):
        try:
            machines.press_boot_key(domain)
        except libvirt.libvirtError:
            pass
        time.sleep(1)
    if not check(wait_agent(domain, 90, "Windows Setup and the first sign-in"),
                 "Windows installs by itself and its guest agent answers"):
        stop("no guest agent after 90 minutes")
    # The window's own watcher (firstsetup): once the first sign-in script
    # has set up NVDA, every disc is ejected and the setup disc deleted.
    setup_disc = mx.mark_get(machines.inactive_xml(domain), "setup-disc")
    check(bool(setup_disc) and Path(setup_disc).is_file(), "the new machine has its setup disc")
    watcher = firstsetup.Watcher()
    end = time.monotonic() + 30 * 60
    events = []
    while time.monotonic() < end and not events:
        events = watcher.step([d for d in machines.managed(conn) if d.isActive()])
        time.sleep(10)
    for state, summary, body in events:
        say(f"  notification ({state}): {summary}. {body}")
    check(bool(events) and "the drivers disc" in events[0][2] and "the setup disc" in events[0][2],
          "the notification names the discs that were ejected")
    check([e[0] for e in events] == ["done"], "the window says Windows setup is finished")
    code, out = ps(domain, "Get-Content C:\\Sona\\setup.log | Select-Object -Last 3")
    say("  first sign-in script: " + out.strip().replace("\n", " / "))
    check("NVDA is installed and talking" in out and "Finished" in out, "it was after NVDA was set up")
    for what, xml in (("at once", machines.live_xml(domain)), ("in the saved settings", machines.inactive_xml(domain))):
        left = [d["path"] for d in mx.list_disks(xml, "cdrom") if d["path"]]
        check(not left, f"every disc is ejected {what} ({left})")
    check(not Path(setup_disc).exists(), "the setup disc, with the password, is deleted")
    check(Path(ISO).is_file(), "the Windows installer ISO itself is left alone")
    check(mx.mark_get(machines.inactive_xml(domain), "unattended") == "done", "the machine is marked done")
    code, out = ps(domain, "@(Get-CimInstance Win32_CDROMDrive | Where-Object MediaLoaded).Count")
    check(out.strip() == "0", f"Windows sees no disc in any drive ({out.strip()})")
    shut_down(domain)
    KEEP.mkdir(parents=True, exist_ok=True)
    root = machines.inactive_xml(domain)
    disk_path = mx.list_disks(root)[0]["path"]
    shutil.move(disk_path, KEEP / "windows.qcow2")
    nv = mx.get_firmware(root).get("nvram")
    if nv and Path(nv).is_file():
        shutil.copyfile(nv, KEEP / "nvram.fd")
    say(f"  kept the installed Windows in {KEEP}")
    domain.undefineFlags(libvirt.VIR_DOMAIN_UNDEFINE_NVRAM | libvirt.VIR_DOMAIN_UNDEFINE_MANAGED_SAVE)
    return make_machine(conn)


# The settings window's part, without the window ------------------------

def change_shares(conn, add=(), remove=()):
    """What SettingsWindow.save does with the Shared folders page."""
    domain = lookup(conn)
    root = machines.inactive_xml(domain)
    before = mx.copy(root)
    for tag in add:
        folder = WORK / tag
        folder.mkdir(parents=True, exist_ok=True)
        mx.add_filesystem(root, str(folder), tag, "virtiofs", False, host.find_virtiofsd())
    for tag in remove:
        index = [fs["target"] for fs in mx.list_filesystems(root)].index(tag)
        mx.remove_filesystem(root, index)
    if winshares.needs_setup(before, root):
        winshares.set_pending(root)
    machines.define(conn, root)
    return winshares.pending(machines.inactive_xml(lookup(conn)))


def watch(conn, watcher, minutes=45):
    """The window's timer: the watcher every five seconds, until it says
    something final. Returns the final (state, text)."""
    end = time.monotonic() + minutes * 60
    while time.monotonic() < end:
        domains = [d for d in machines.managed(conn) if d.isActive()]
        for state, text in watcher.step(domains):
            say(f"  announced ({state}): {text}")
            if state in ("done", "restart", "failed"):
                return state, text
        time.sleep(5)
    return None, "nothing final in time"


def drive_has(domain, letter, name, text, minutes=5):
    end = time.monotonic() + minutes * 60
    out = ""
    while time.monotonic() < end:
        code, out = ps(domain, f"Get-Content -Raw '{letter}:\\{name}' -ErrorAction Stop", 60)
        if code == 0 and text in out:
            return True
        time.sleep(10)
    say(f"  {letter}:\\{name}: {out.strip()[:300]}")
    return False


def guest_log(domain):
    code, out = ps(domain, "Get-Content C:\\ProgramData\\Sona\\shared-folders.log -Tail 25 -ErrorAction SilentlyContinue")
    say("  Windows log (last lines):\n    " + out.strip().replace("\n", "\n    "))


def main():
    conn = prove_private()
    domain = make_machine(conn)

    # 1. One folder, added while the machine is off.
    shut_down(domain)
    check(change_shares(conn, add=["music"]), "adding a virtiofs folder to a Windows machine marks it")
    (WORK / "music" / "hello.txt").write_text("hello from the host\n")
    domain = machines.start(conn, lookup(conn))
    if not wait_agent(domain, 15, "Windows to start"):
        stop("no guest agent after the start")
    watcher = winshares.Watcher()
    state, text = watch(conn, watcher)
    check(state == "done" and "music is drive Z:" in text, f"one folder: Windows sets it up by itself ({text})")
    check(not winshares.pending(machines.inactive_xml(lookup(conn))), "the mark is gone when it is done")
    check(drive_has(domain, "Z", "hello.txt", "hello from the host"), "Windows reads the host's file on Z:")
    ps(domain, "Set-Content -Path 'Z:\\from-windows.txt' -Value 'written in Windows'")
    written = WORK / "music" / "from-windows.txt"
    check(written.is_file() and "written in Windows" in written.read_text(errors="replace"),
          "a file written on Z: in Windows is in the host's folder")
    code, out = ps(domain, "(Get-Service VirtioFsSvc).StartType.ToString() + ' ' + (Get-Service VirtioFsSvc).Status"
                           " + ' ' + [bool](Get-Service WinFsp.Launcher -ErrorAction SilentlyContinue)")
    check(out.split() == ["Automatic", "Running", "True"], f"WinFsp installed, VirtIO-FS service automatic and running ({out.strip()})")
    guest_log(domain)

    # 2. A second folder, added while the machine runs.
    check(change_shares(conn, add=["docs"]), "adding a folder while the machine runs marks it")
    (WORK / "docs" / "note.txt").write_text("second folder\n")
    state, text = watch(conn, watcher)
    check(state == "restart" and "docs is drive Y:" in text, f"a folder added while running asks for a restart ({text})")
    shut_down(domain)
    domain = machines.start(conn, lookup(conn))
    wait_agent(domain, 15, "Windows to start again")
    check(drive_has(domain, "Z", "hello.txt", "hello from the host", 8), "after the restart Z: is back by itself")
    check(drive_has(domain, "Y", "note.txt", "second folder", 3), "after the restart the second folder is Y: (launcher)")
    code, out = ps(domain, "(Get-Service VirtioFsSvc).StartType.ToString()")
    check(out.strip() == "Manual", f"with two folders the service is set back to manual ({out.strip()})")
    guest_log(domain)

    # 3. The VirtIO-FS service missing, no drivers disc: the guest tools
    # are downloaded.
    live = machines.live_xml(domain)
    for cd in mx.list_disks(live, "cdrom"):
        if cd["path"] and host.is_virtio_win(cd["path"]):
            node = mx.set_media(live, cd["target"], None)
            domain.updateDeviceFlags(mx.device_xml(node), libvirt.VIR_DOMAIN_AFFECT_LIVE)
            say(f"  ejected the drivers disc from drive {cd['target']}")
    code, out = ps(domain, "Stop-Service VirtioFsSvc -Force -ErrorAction SilentlyContinue; sc.exe delete VirtioFsSvc")
    say(f"  removed the VirtIO-FS service in Windows: {out.strip()}")
    root = machines.inactive_xml(lookup(conn))
    winshares.set_pending(root)
    machines.define(conn, root)
    watcher.forget(domain.UUIDString())
    code, out = ps(domain, "Get-Volume | Where-Object FileSystemLabel -like 'virtio-win*' | Measure-Object | "
                           "Select-Object -ExpandProperty Count")
    say(f"  drivers discs Windows can see: {out.strip()}")
    state, text = watch(conn, watcher)
    guest_log(domain)
    code, log = ps(domain, "Get-Content C:\\ProgramData\\Sona\\shared-folders.log -Raw")
    check("Installing the virtio-win guest tools" in log, "the guest tools are installed when the service is missing")
    check(state in ("done", "restart") and bool(winshares.parse_status(f"x {state} {text}", "x")),
          f"the folders come back after the guest tools were installed again ({state}: {text})")
    if state == "restart":
        shut_down(domain)
        domain = machines.start(conn, lookup(conn))
        wait_agent(domain, 15, "Windows to start again")
    check(drive_has(domain, "Z", "hello.txt", "hello from the host", 8), "Z: works with the new guest tools")

    # 4. All folders removed.
    shut_down(domain)
    check(change_shares(conn, remove=["music", "docs"]), "removing the folders marks the machine")
    domain = machines.start(conn, lookup(conn))
    wait_agent(domain, 15, "Windows to start")
    state, text = watch(conn, watcher, 15)
    check(state == "done" and "no shared folders" in text, f"the drives are taken away ({text})")
    code, out = ps(domain, "[bool](Get-ScheduledTask -TaskName 'Sona shared folders' -ErrorAction SilentlyContinue)")
    check(out.strip() == "False", "the startup task is gone")
    shut_down(domain)

    say("FAILED: " + "; ".join(FAILED) if FAILED else "ALL PASSED")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
