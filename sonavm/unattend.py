"""Windows by itself: the answer file (autounattend.xml) and the first
sign-in script for a Windows install that needs nobody at the screen,
and ends with NVDA talking.

Windows Setup reads autounattend.xml from the root of any CD it finds.
It goes on a small extra disc with the script, sona/setup.ps1, which
runs once at the first sign-in: it installs the drivers and the guest
agent from the Windows drivers disc (virtio-win), then downloads and
installs NVDA and starts it. Narrator is the fallback.

The approach follows vmctl by kcrpine (github.com/sona-groop/
vmctl-accessible-vms, MIT licence); the files here are written anew.
Everything here is pure text except build_disc.
"""
import base64
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from xml.etree import ElementTree as ET

NS = "urn:schemas-microsoft-com:unattend"
WCM = "http://schemas.microsoft.com/WMIConfig/2002/State"
ET.register_namespace("", NS)
ET.register_namespace("wcm", WCM)

EDITIONS = [("Pro", "Pro"), ("Home", "Home")]
# Microsoft's generic keys: they choose the edition and install it
# without activating it.
GENERIC_KEYS = {"Pro": "VK7JG-NPHTM-C97JM-9MPGT-3V66T", "Home": "YTMG3-N6DKC-DKB77-7M9GH-8HVX7"}
DRIVER_FOLDERS = ("viostor", "vioscsi", "NetKVM", "Balloon", "vioserial", "viorng", "vioinput")
DRIVE_LETTERS = "DEFGHIJK"
SETUP_LABEL = "SONA-SETUP"

TIMEZONES = {
    "UTC": "UTC", "Etc/UTC": "UTC", "Etc/GMT": "UTC", "GMT": "UTC",
    "Europe/London": "GMT Standard Time", "Europe/Dublin": "GMT Standard Time",
    "Europe/Lisbon": "GMT Standard Time", "Atlantic/Reykjavik": "Greenwich Standard Time",
    "Europe/Berlin": "W. Europe Standard Time", "Europe/Amsterdam": "W. Europe Standard Time",
    "Europe/Vienna": "W. Europe Standard Time", "Europe/Rome": "W. Europe Standard Time",
    "Europe/Stockholm": "W. Europe Standard Time", "Europe/Oslo": "W. Europe Standard Time",
    "Europe/Zurich": "W. Europe Standard Time", "Europe/Luxembourg": "W. Europe Standard Time",
    "Europe/Paris": "Romance Standard Time", "Europe/Brussels": "Romance Standard Time",
    "Europe/Madrid": "Romance Standard Time", "Europe/Copenhagen": "Romance Standard Time",
    "Europe/Warsaw": "Central European Standard Time", "Europe/Zagreb": "Central European Standard Time",
    "Europe/Prague": "Central Europe Standard Time", "Europe/Budapest": "Central Europe Standard Time",
    "Europe/Belgrade": "Central Europe Standard Time", "Europe/Bratislava": "Central Europe Standard Time",
    "Europe/Ljubljana": "Central Europe Standard Time",
    "Europe/Athens": "GTB Standard Time", "Europe/Bucharest": "GTB Standard Time",
    "Europe/Helsinki": "FLE Standard Time", "Europe/Kiev": "FLE Standard Time", "Europe/Kyiv": "FLE Standard Time",
    "Europe/Riga": "FLE Standard Time", "Europe/Sofia": "FLE Standard Time", "Europe/Tallinn": "FLE Standard Time",
    "Europe/Vilnius": "FLE Standard Time", "Europe/Istanbul": "Turkey Standard Time",
    "Europe/Moscow": "Russian Standard Time",
    "America/New_York": "Eastern Standard Time", "America/Detroit": "Eastern Standard Time",
    "America/Toronto": "Eastern Standard Time", "America/Indiana/Indianapolis": "US Eastern Standard Time",
    "America/Chicago": "Central Standard Time", "America/Winnipeg": "Central Standard Time",
    "America/Denver": "Mountain Standard Time", "America/Edmonton": "Mountain Standard Time",
    "America/Boise": "Mountain Standard Time", "America/Phoenix": "US Mountain Standard Time",
    "America/Los_Angeles": "Pacific Standard Time", "America/Vancouver": "Pacific Standard Time",
    "America/Anchorage": "Alaskan Standard Time", "Pacific/Honolulu": "Hawaiian Standard Time",
    "America/Halifax": "Atlantic Standard Time", "America/St_Johns": "Newfoundland Standard Time",
    "America/Regina": "Canada Central Standard Time", "America/Mexico_City": "Central Standard Time (Mexico)",
    "America/Sao_Paulo": "E. South America Standard Time",
    "America/Argentina/Buenos_Aires": "Argentina Standard Time", "America/Buenos_Aires": "Argentina Standard Time",
    "America/Bogota": "SA Pacific Standard Time", "America/Lima": "SA Pacific Standard Time",
    "America/Santiago": "Pacific SA Standard Time", "America/Caracas": "Venezuela Standard Time",
    "Asia/Tokyo": "Tokyo Standard Time", "Asia/Seoul": "Korea Standard Time",
    "Asia/Shanghai": "China Standard Time", "Asia/Hong_Kong": "China Standard Time",
    "Asia/Taipei": "Taipei Standard Time", "Asia/Singapore": "Singapore Standard Time",
    "Asia/Kuala_Lumpur": "Singapore Standard Time", "Asia/Manila": "Singapore Standard Time",
    "Asia/Kolkata": "India Standard Time", "Asia/Calcutta": "India Standard Time",
    "Asia/Dubai": "Arabian Standard Time", "Asia/Jerusalem": "Israel Standard Time",
    "Asia/Bangkok": "SE Asia Standard Time", "Asia/Jakarta": "SE Asia Standard Time",
    "Asia/Ho_Chi_Minh": "SE Asia Standard Time", "Asia/Karachi": "Pakistan Standard Time",
    "Asia/Dhaka": "Bangladesh Standard Time", "Asia/Tehran": "Iran Standard Time",
    "Asia/Riyadh": "Arab Standard Time",
    "Australia/Sydney": "AUS Eastern Standard Time", "Australia/Melbourne": "AUS Eastern Standard Time",
    "Australia/Brisbane": "E. Australia Standard Time", "Australia/Adelaide": "Cen. Australia Standard Time",
    "Australia/Darwin": "AUS Central Standard Time", "Australia/Perth": "W. Australia Standard Time",
    "Australia/Hobart": "Tasmania Standard Time", "Pacific/Auckland": "New Zealand Standard Time",
    "Africa/Johannesburg": "South Africa Standard Time", "Africa/Cairo": "Egypt Standard Time",
    "Africa/Lagos": "W. Central Africa Standard Time", "Africa/Nairobi": "E. Africa Standard Time",
}

USER_BAD = re.compile(r'["/\\\[\]:;|=,+*?<>@%]')


# This computer's settings -------------------------------------------------

def host_timezone(localtime="/etc/localtime"):
    name = os.environ.get("TZ", "").lstrip(":")
    if not name:
        try:
            target = os.path.realpath(localtime)
            if "zoneinfo/" in target:
                name = target.split("zoneinfo/", 1)[1]
        except OSError:
            name = ""
    return name or "UTC"


def windows_timezone(name):
    return TIMEZONES.get(name, "UTC")


def host_language():
    for key in ("LC_ALL", "LC_MESSAGES", "LANG"):
        value = os.environ.get(key, "")
        match = re.match(r"^([a-z]{2,3})_([A-Z]{2})", value)
        if match:
            return f"{match.group(1)}-{match.group(2)}"
    return "en-US"


# Checks -------------------------------------------------------------------

def valid_user(name):
    name = (name or "").strip()
    if not name:
        raise ValueError("Enter a user name for Windows.")
    if len(name) > 20 or USER_BAD.search(name) or name.endswith(".") or \
            name.lower() in ("administrator", "guest", "defaultaccount", "system"):
        raise ValueError("A Windows user name has at most 20 letters or digits, without "
                         'these signs: " / \\ [ ] : ; | = , + * ? < > @ %. It may not be Administrator or Guest.')
    return name


def valid_language(tag):
    tag = (tag or "").strip()
    if not re.match(r"^[a-z]{2,3}-[A-Z]{2}$", tag):
        raise ValueError("A Windows language looks like en-US or de-DE.")
    return tag


def computer_name(machine_name):
    name = re.sub(r"[^A-Za-z0-9-]+", "-", machine_name or "").strip("-")[:15].strip("-")
    if not name or name.isdigit():
        name = "SONA-PC"
    return name


def encode_password(password, suffix="Password"):
    """Windows' own hidden form for passwords in an answer file: not
    plain text in the file. It is not encryption; the disc stays in
    Sona's private folder."""
    return base64.b64encode((password + suffix).encode("utf-16-le")).decode("ascii")


# The answer file ------------------------------------------------------------

def _component(parent, name):
    return ET.SubElement(parent, f"{{{NS}}}component", {
        "name": name, "processorArchitecture": "amd64", "publicKeyToken": "31bf3856ad364e35",
        "language": "neutral", "versionScope": "nonSxS"})


def _add(parent, tag, text=None, **attrs):
    node = ET.SubElement(parent, f"{{{NS}}}{tag}", {(f"{{{WCM}}}{k[4:]}" if k.startswith("wcm_") else k): v
                                                   for k, v in attrs.items()})
    if text is not None:
        node.text = str(text)
    return node


def answer_file(opts):
    """OPTS: user, password, language, timezone (Windows name), edition
    (Pro or Home), version ("11" or "10"), uefi, drivers, computer.
    Returns the XML text of autounattend.xml."""
    user = valid_user(opts["user"])
    language = valid_language(opts.get("language") or "en-US")
    version = "11" if str(opts.get("version", "11")) == "11" else "10"
    edition = opts.get("edition") if opts.get("edition") in GENERIC_KEYS else "Pro"
    password = opts.get("password") or ""
    root = ET.Element(f"{{{NS}}}unattend")

    # 1. Windows PE: language, drivers, bypasses, disk, edition.
    pe = _add(root, "settings", **{"pass": "windowsPE"})
    intl = _component(pe, "Microsoft-Windows-International-Core-WinPE")
    _add(_add(intl, "SetupUILanguage"), "UILanguage", language)
    for tag in ("InputLocale", "SystemLocale", "UILanguage", "UserLocale"):
        _add(intl, tag, language)
    if opts.get("drivers"):
        pnp = _component(pe, "Microsoft-Windows-PnpCustomizationsWinPE")
        paths = _add(pnp, "DriverPaths")
        key = 1
        folder = f"w{version}"
        for letter in DRIVE_LETTERS:
            for driver in DRIVER_FOLDERS:
                item = _add(paths, "PathAndCredentials", wcm_action="add", wcm_keyValue=str(key))
                _add(item, "Path", f"{letter}:\\{driver}\\{folder}\\amd64")
                key += 1
    setup = _component(pe, "Microsoft-Windows-Setup")
    run = _add(setup, "RunSynchronous")
    # TPM and Secure Boot are there already; these only keep setup going
    # if a check still fails.
    for order, value in enumerate(("BypassTPMCheck", "BypassSecureBootCheck", "BypassRAMCheck"), 1):
        command = _add(run, "RunSynchronousCommand", wcm_action="add")
        _add(command, "Order", order)
        _add(command, "Path", f"reg add HKLM\\SYSTEM\\Setup\\LabConfig /v {value} /t REG_DWORD /d 1 /f")
    disk = _add(_add(setup, "DiskConfiguration"), "Disk", wcm_action="add")
    _add(disk, "DiskID", 0)
    _add(disk, "WillWipeDisk", "true")
    create = _add(disk, "CreatePartitions")
    modify = _add(disk, "ModifyPartitions")
    if opts.get("uefi", True):
        parts = [("EFI", 300, "FAT32", "System"), ("MSR", 16, None, None), ("Primary", None, "NTFS", "Windows")]
    else:
        parts = [("Primary", 500, "NTFS", "System Reserved"), ("Primary", None, "NTFS", "Windows")]
    for order, (kind, size, fmt, label) in enumerate(parts, 1):
        part = _add(create, "CreatePartition", wcm_action="add")
        _add(part, "Order", order)
        _add(part, "Type", kind)
        if size:
            _add(part, "Size", size)
        else:
            _add(part, "Extend", "true")
        mod = _add(modify, "ModifyPartition", wcm_action="add")
        _add(mod, "Order", order)
        _add(mod, "PartitionID", order)
        if fmt:
            _add(mod, "Format", fmt)
        if label:
            _add(mod, "Label", label)
        if label == "Windows":
            _add(mod, "Letter", "C")
        if not opts.get("uefi", True) and order == 1:
            _add(mod, "Active", "true")
    image = _add(_add(setup, "ImageInstall"), "OSImage")
    meta = _add(_add(image, "InstallFrom"), "MetaData", wcm_action="add")
    _add(meta, "Key", "/IMAGE/NAME")
    _add(meta, "Value", f"Windows {version} {edition}")
    target = _add(image, "InstallTo")
    _add(target, "DiskID", 0)
    _add(target, "PartitionID", len(parts))
    data = _add(setup, "UserData")
    _add(data, "AcceptEula", "true")
    _add(data, "FullName", user)
    key = _add(data, "ProductKey")
    _add(key, "Key", GENERIC_KEYS[edition])
    _add(key, "WillShowUI", "OnError")

    # 2. Specialize: name, time zone, local account allowed, no BitLocker.
    special = _add(root, "settings", **{"pass": "specialize"})
    shell = _component(special, "Microsoft-Windows-Shell-Setup")
    _add(shell, "ComputerName", computer_name(opts.get("computer")))
    _add(shell, "TimeZone", opts.get("timezone") or "UTC")
    deploy = _component(special, "Microsoft-Windows-Deployment")
    run = _add(deploy, "RunSynchronous")
    for order, path in enumerate((
            "reg add HKLM\\SOFTWARE\\Microsoft\\Windows\\CurrentVersion\\OOBE /v BypassNRO /t REG_DWORD /d 1 /f",
            "reg add HKLM\\SYSTEM\\CurrentControlSet\\Control\\BitLocker /v PreventDeviceEncryption "
            "/t REG_DWORD /d 1 /f"), 1):
        command = _add(run, "RunSynchronousCommand", wcm_action="add")
        _add(command, "Order", order)
        _add(command, "Path", path)

    # 3. Out of box: skip every screen, one local account, sign in once.
    oobe = _add(root, "settings", **{"pass": "oobeSystem"})
    intl = _component(oobe, "Microsoft-Windows-International-Core")
    for tag in ("InputLocale", "SystemLocale", "UILanguage", "UserLocale"):
        _add(intl, tag, language)
    shell = _component(oobe, "Microsoft-Windows-Shell-Setup")
    screens = _add(shell, "OOBE")
    for tag in ("HideEULAPage", "HideOEMRegistrationScreen", "HideOnlineAccountScreens",
                "HideWirelessSetupInOOBE", "HideLocalAccountScreen"):
        _add(screens, tag, "true")
    _add(screens, "ProtectYourPC", 3)
    account = _add(_add(_add(shell, "UserAccounts"), "LocalAccounts"), "LocalAccount", wcm_action="add")
    secret = _add(account, "Password")
    _add(secret, "Value", encode_password(password))
    _add(secret, "PlainText", "false")
    _add(account, "Name", user)
    _add(account, "DisplayName", user)
    _add(account, "Group", "Administrators")
    logon = _add(shell, "AutoLogon")
    secret = _add(logon, "Password")
    _add(secret, "Value", encode_password(password))
    _add(secret, "PlainText", "false")
    _add(logon, "Enabled", "true")
    _add(logon, "LogonCount", 1)
    _add(logon, "Username", user)
    first = _add(_add(shell, "FirstLogonCommands"), "SynchronousCommand", wcm_action="add")
    _add(first, "Order", 1)
    _add(first, "Description", "Sona: drivers, guest agent and NVDA")
    _add(first, "CommandLine", "cmd /c for %d in (" + " ".join(DRIVE_LETTERS) + ") do @if exist "
         "%d:\\sona\\setup.ps1 powershell -NoProfile -ExecutionPolicy Bypass -File %d:\\sona\\setup.ps1")
    ET.indent(root)
    return '<?xml version="1.0" encoding="utf-8"?>\n' + ET.tostring(root, encoding="unicode") + "\n"


SETUP_SCRIPT = r"""# Sona Virtual Machines: the first sign-in in a Windows made by itself.
# 1. Installs every driver and the guest agent from the Windows drivers
#    disc (virtio-win-guest-tools.exe).
# 2. Downloads NVDA from NV Access, checks it, installs it, makes it start
#    at every sign-in and on the sign-in screen, and starts it.
# 3. If NVDA cannot be had, starts Narrator.
# Each step goes to C:\Sona\setup.log and to the first serial port, which
# Sona's Text console shows. No password is used or written here.
# The steps follow vmctl by kcrpine (MIT licence); this script is Sona's own.
$ErrorActionPreference = 'Continue'
$ProgressPreference = 'SilentlyContinue'
New-Item -ItemType Directory -Force -Path C:\Sona | Out-Null

function Say([string]$text) {
    Add-Content -Path C:\Sona\setup.log -Value ("{0} {1}" -f (Get-Date -Format s), $text)
    try {
        $port = New-Object System.IO.Ports.SerialPort 'COM1', 115200
        $port.Open(); $port.WriteLine("Sona: $text"); $port.Close()
    } catch { }
}

[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
Say 'Windows is installed. Setting up drivers and the NVDA screen reader; this takes a few minutes.'

$tools = $null
foreach ($drive in [IO.DriveInfo]::GetDrives()) {
    $candidate = Join-Path $drive.RootDirectory.FullName 'virtio-win-guest-tools.exe'
    if (Test-Path $candidate) { $tools = $candidate; break }
}
if ($tools) {
    Say 'Installing the drivers and the guest agent from the drivers disc.'
    $p = Start-Process -Wait -PassThru -FilePath $tools -ArgumentList '/install', '/passive', '/norestart'
    Say ("Drivers installed, code {0}." -f $p.ExitCode)
} else {
    Say 'No drivers disc found; the drivers are left out.'
}

$api = 'https://api.nvaccess.org/nvdaUpdateCheck?versionType=stable'
$info = $null
for ($i = 0; $i -lt 40 -and -not $info; $i++) {
    try { $info = (Invoke-WebRequest -UseBasicParsing -Uri $api -TimeoutSec 30).Content }
    catch { if ($i -eq 0) { Say 'Waiting for the internet.' }; Start-Sleep 15 }
}
$nvda = $null
if ($info) {
    $kv = @{}
    foreach ($line in ($info -split "`n")) { if ($line -match '^\s*(\w+):\s*(.+?)\s*$') { $kv[$Matches[1]] = $Matches[2] } }
    $exe = 'C:\Sona\nvda-setup.exe'
    $got = $false
    for ($i = 0; $i -lt 5 -and -not $got; $i++) {
        try {
            Say ("Downloading NVDA {0}." -f $kv['version'])
            Invoke-WebRequest -UseBasicParsing -Uri $kv['launcherUrl'] -OutFile $exe -TimeoutSec 900
            $sha = (Get-FileHash -Algorithm SHA1 $exe).Hash.ToLower()
            if ($kv['launcherHash'] -and $sha -ne $kv['launcherHash'].ToLower()) { throw 'the download is damaged' }
            $got = $true
        } catch { Say "The NVDA download failed: $_. Trying again."; Start-Sleep 20 }
    }
    if ($got) {
        Say 'Installing NVDA.'
        Start-Process -Wait -FilePath $exe -ArgumentList '--install-silent', '--enable-start-on-logon=True' | Out-Null
        $key = 'Software\Microsoft\Windows NT\CurrentVersion\Accessibility'
        $name = (Get-ItemProperty "HKLM:\$key" -ErrorAction SilentlyContinue).Configuration
        if (-not $name) { $name = 'nvda_nvda_v1' }
        New-Item -Force -Path "HKCU:\$key" | Out-Null
        Set-ItemProperty -Path "HKCU:\$key" -Name Configuration -Value $name
        foreach ($folder in "${env:ProgramFiles(x86)}\NVDA", "$env:ProgramFiles\NVDA") {
            if (Test-Path "$folder\nvda.exe") { $nvda = "$folder\nvda.exe" }
        }
        Remove-Item -Force $exe -ErrorAction SilentlyContinue
    }
}
if ($nvda) {
    Start-Process -FilePath $nvda
    Say 'NVDA is installed and talking. It starts by itself at every sign-in.'
} else {
    Start-Process -FilePath "$env:WINDIR\System32\Narrator.exe"
    Say 'NVDA could not be installed, so Narrator was started. Control+Windows+Enter turns Narrator on and off. NVDA is at nvaccess.org.'
}
Say 'Finished.'
"""


def setup_script():
    return SETUP_SCRIPT.replace("\n", "\r\n")


# The extra disc ---------------------------------------------------------------

def build_disc(target, answer, script=None):
    """Write the setup disc (an ISO with autounattend.xml and
    sona/setup.ps1) to TARGET, readable only by this person."""
    target = Path(target)
    tool = shutil.which("xorriso")
    if not tool:
        raise OSError("xorriso is not installed, so the setup disc cannot be made.")
    with tempfile.TemporaryDirectory(dir=target.parent, prefix=".setup-") as folder:
        os.chmod(folder, 0o700)
        Path(folder, "autounattend.xml").write_text(answer.replace("\r\n", "\n").replace("\n", "\r\n"))
        Path(folder, "sona").mkdir()
        Path(folder, "sona", "setup.ps1").write_text(script or setup_script())
        part = target.with_name(target.name + ".part")
        old = os.umask(0o077)
        try:
            subprocess.run([tool, "-as", "mkisofs", "-quiet", "-V", SETUP_LABEL, "-J", "-r", "-o", str(part), folder],
                           check=True, capture_output=True, text=True)
        finally:
            os.umask(old)
        os.chmod(part, 0o600)
        os.replace(part, target)
    return str(target)
