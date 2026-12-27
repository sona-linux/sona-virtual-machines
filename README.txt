Sona Virtual Machines

Virtual machines with QEMU and KVM, made to be used by keyboard and with
a screen reader. It is a plain window with a list of machines and
menus, like VMware Workstation, and every control has a name the screen
reader says. It is by Chase Cichorz, for Sona, and works on other Linux
systems too.

It uses libvirt's session service (qemu:///session): the machines are
your own, run as you, and need no administrator password. Their disks
are in ~/.local/share/sona-virtual-machines/disks.

A disk is not made at its full size. It takes only the space the
machine has written and grows as the machine writes more, up to the
size you gave. When files are deleted inside the machine, their space
goes back to this computer too (Discard: Give freed space back). Windows
and Linux do this by themselves. Machines made before this get the
setting at their next start, once; a disk you set back to Default in
Settings stays so.


WHAT IT DOES

- New machines from an installer disc (an ISO file): Linux, Windows 10
  and 11, and other systems, on 64-bit and 32-bit PCs, and emulated ARM,
  RISC-V, POWER and IBM Z.
- Windows by itself: a new Windows machine can install Windows with
  nobody at the screen, then download NVDA and start it at the first
  sign-in, so it talks. Then the Windows installer disc, the drivers disc
  and the setup disc are ejected, and the setup disc, which holds the
  Windows password, is deleted. A notification says which discs were
  ejected; on Sona, Linda speaks it whatever window is in front, and it
  stays in the Notifications list.
- The Windows drivers disc (virtio-win) is downloaded once and put in a
  second drive, for the drivers and the guest agent.
- The guest's screen in the window (SPICE or VNC), with its sound,
  straight to PipeWire with little delay, for a screen reader in the
  guest. A text console (the guest's serial console) for Linux guests.
- Start, pause, resume, shut down, reboot, reset, force off, and save
  and stop (the next start goes on where it was).
- Snapshots: take one, go back to one, delete one, also while the
  machine runs.
- Settings in categories, as in Sona Manager: name and description,
  processors, memory, firmware (BIOS, UEFI, UEFI with Secure Boot) and
  TPM, disks, CD and DVD drives, network (with ports from this computer
  to the guest), display, sound and microphone, USB, shared folders
  (virtiofs or 9p), and other devices.
- Shared folders in Windows set themselves up: when a virtiofs shared
  folder is added to a Windows machine, Windows downloads and installs
  WinFsp, and the virtio-win guest tools if they are missing, through
  the guest agent, once the machine runs. WinFsp must be signed.
  Then it starts the VirtIO-FS service, and each folder is a drive,
  from Z: down, at every start of Windows. You hear when it is ready.
  Machine, Set up shared folders in Windows does it again; Windows
  writes what happened to C:\ProgramData\Sona\shared-folders.log.
- USB devices: when one is plugged in while a machine's screen is open,
  it asks whether the device goes to the machine, as VMware does, and
  can remember the answer. A device remembered as "connect" that is
  plugged in already is connected when the screen opens. Up to four
  devices at once go from the screen to a machine. Devices passed
  through in Settings, USB, are left out when they are not plugged in
  (the machine starts and says so); when this computer does not let
  you open one, the machine is not started and the message names the
  device and the udev rule that allows it.
- Clone, rename, delete, export a disk (for VMware, VirtualBox or
  Hyper-V), and import a VMware machine (.vmx), an OVA file or a disk
  image.
- Machine information: state, memory and processor use, disks, and the
  guest's address when its guest agent runs.
- vmctl's machines: if vmctl (the Sona team's terminal program for
  virtual machines) is installed, its machines are in the list too, and
  can be started, shown and changed here.


KEYS

In the machine list:
  Enter                start the machine, or open its screen
  Control+N            new machine
  Control+Shift+N      import a machine or a disk
  Control+R            start
  Control+O            open the screen
  Control+T            text console
  Control+P            pause
  Control+Shift+P      resume
  Control+Shift+D      shut down
  Control+Shift+R      reboot
  Control+Shift+F      force off
  Control+Shift+S      save and stop
  Alt+Enter            settings
  Control+I            machine information
  Control+Shift+T      take a snapshot
  Control+Shift+H      snapshots
  F2                   rename
  Delete               delete
  F1                   the list of keys
  Control+Q            quit

On a machine's screen:
  Control+Alt+G        capture the keyboard and mouse: every key goes to
                       the guest, also Alt+Tab, the Windows key and the
                       screen reader's keys, so a screen reader in the
                       guest gets them
  Control and Alt      pressed together, alone: release them again
  Shift+F12            back to the machine list
  Shift+F11            full screen on or off
Every other key goes to the guest.

In the text console:
  Shift+F12            back to the machine list

In the settings window, Tab goes round the categories, the page and the
buttons. Control+Page Down and Control+Page Up go to the next and the
previous category. Control+S saves, Escape closes without saving.

Help, Guest tools says what to install in a guest for a shared
clipboard, the screen size following the window and a clean shut down.


INSTALLING IT IN SONA

Sona offers it; it is not installed by itself.

- In Sona Manager: All Software, Made by the Sona team, Sona Virtual
  Machines, then Install. Or in a terminal: sona add sona-virtual-machines
- To remove it: Sona Manager, Installed Programs, or
  sona remove sona-virtual-machines. Your machines and their disks stay
  in ~/.local/share/sona-virtual-machines.

Its QEMU, libvirt, the UEFI firmware (with Secure Boot for Windows 11)
and the TPM emulator come with it. No system service is started for it,
and it asks for no password. On Sona (NixOS), installing it also lets
it hand USB devices to a machine (SPICE USB redirection). On Sona on
Arch it is the package sona-virtual-machines from Sona's package
repository (sonalinux.com/arch).


OTHER SYSTEMS

With Nix:
  nix run github:sona-linux/sona-virtual-machines
or, in a NixOS configuration, the package from this flake
(packages.x86_64-linux.default) or its overlay. To hand USB devices to
a machine, NixOS also needs:
  virtualisation.spiceUSBRedirection.enable = true;

Elsewhere it needs Python 3 with PyGObject and libvirt's Python module,
GTK 3, spice-gtk, gtk-vnc, VTE, GStreamer, libvirt, QEMU, the OVMF (EDK
II) UEFI firmware, swtpm, virtiofsd, passt and xorriso. Run it from this
folder with: python3 vm_window.py

KVM needs read and write access to /dev/kvm; most systems give it to
everyone. Without it, machines are emulated, which is much slower.


TESTS

- tests/test_machinexml.py: the machine settings, without libvirt. The
  Nix build runs it.
- tests/test_winshares.py: shared folders in Windows, with a stand-in
  guest agent. The Nix build runs it. With PowerShell (pwsh) on PATH it
  also checks the script for Windows with PowerShell's own parser.
- tests/test_firstsetup.py: ejecting the discs when Windows by itself
  is finished, with the same stand-in. The Nix build runs it.
- tests/windows-shares-test.sh WINDOWS.iso: the same in a real Windows
  11 in the private test world (below). It installs Windows by itself
  (30 to 60 minutes; the installed disk is deleted at the end, unless
  SVM_WIN_KEEP=/tmp/svm-windows-keep keeps it for the next run; the
  install checks that the
  discs are ejected and the setup disc deleted when NVDA is set up),
  then adds shared folders
  while the machine is off and while it runs, and checks that Windows
  downloads WinFsp and the guest tools itself and that the drives work
  from both sides and come back after a restart.
- tests/test_usb.py: USB channels, passed through devices that are
  unplugged or not allowed, and remembered devices. The Nix build runs
  it.
- tests/run-integration.sh: builds the program, then makes machines with
  every setting, starts small ones, and drives every action and the
  window, in a private test world (tests/private-env.sh): its own home
  folder, D-Bus, libvirt session and hidden display, and no sound. It
  never touches your own machines. SVM_TEST_DIR (under /tmp) and
  SVM_TEST_DISPLAY choose its folder and display number. At the end the
  folder, with the test machines and their disks, is deleted to give
  the space back; SVM_KEEP_TEST_DIR=1 keeps it.
- tests/window-test.sh: the window itself, used by its keys and read
  through the accessibility bus, in the same private world: a new
  machine, starting it, a snapshot taken and put back, and a shared
  folder that a very small Linux in the machine (tests/guest.nix) reads
  and writes. What the window announces goes to a stand-in spd-say.


LICENSE

GNU General Public License, version 3 or later (LICENSE).
