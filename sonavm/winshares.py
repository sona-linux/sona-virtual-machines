"""Shared folders in a Windows guest, set up by themselves.

Windows needs three things before a virtiofs shared folder shows up as
a drive: WinFsp, the VirtIO-FS driver and service (part of the virtio-win
guest tools), and the service started. When the shared folders of a
Windows machine change, the settings window marks the machine
(shares-setup="pending" on the Sona marker). Once the machine runs and
its guest agent answers, the main window calls push(): it copies a
PowerShell script into Windows through the guest agent and runs it as a
startup task of the SYSTEM account. The script downloads what is
missing, checks WinFsp's signature, installs them, gives each
shared folder a drive letter and mounts it. The task runs again at
every start of Windows, so the drives come back by themselves.

One shared folder uses the VirtIO-FS service itself (VirtioFsSvc, as
the virtio-win documentation describes). The service mounts one folder
only, so two or more use WinFsp's launcher instead, one instance per
folder, and the service is set back to start by hand.

The script reports to C:\\ProgramData\\Sona\\shared-folders-status.txt,
one line: the run's identifier, a state (working, done, restart,
failed) and a text for the person. status() reads it back.

The approach follows vmctl by kcrpine (github.com/sona-groop/
vmctl-accessible-vms, MIT licence); the files here are written anew.
Everything but the guest agent calls is pure text.
"""
import base64
import json
import secrets
import time

from . import machinexml as mx

try:
    import libvirt
    import libvirt_qemu
    LibvirtError = libvirt.libvirtError
    INACTIVE = libvirt.VIR_DOMAIN_XML_INACTIVE
    AFFECT_LIVE = libvirt.VIR_DOMAIN_AFFECT_LIVE
except ImportError:  # the unit tests run without libvirt's Python module
    libvirt = libvirt_qemu = None
    LibvirtError = OSError
    INACTIVE = 2
    AFFECT_LIVE = 1

GUEST_DIR = "C:\\ProgramData\\Sona"
SCRIPT_PATH = GUEST_DIR + "\\shared-folders.ps1"
STATUS_PATH = GUEST_DIR + "\\shared-folders-status.txt"
TASK_NAME = "Sona shared folders"
WINFSP_API = "https://api.github.com/repos/winfsp/winfsp/releases/latest"
TOOLS_URL = ("https://fedorapeople.org/groups/virt/virtio-win/direct-downloads/"
             "latest-virtio/virtio-win-guest-tools.exe")
STATES = ("working", "done", "restart", "failed")
CHUNK = 48 * 1024


# What the machine needs ------------------------------------------------

def is_windows(root):
    return mx.get_general(root)["os"].startswith("windows")


def tags(root):
    """The share names of the machine's virtiofs folders, in order.
    (9p has no Windows driver, so those are left out.)"""
    return [fs["target"] for fs in mx.list_filesystems(root) if fs["driver"] == "virtiofs"]


def needs_setup(before, after):
    """True when saving AFTER (the machine's XML) over BEFORE changes
    what Windows has to mount."""
    if not is_windows(after):
        return False
    return tags(after) != tags(before) or (not is_windows(before) and bool(tags(after)))


def pending(root):
    return mx.mark_get(root, "shares-setup") == "pending"


def set_pending(root, on=True):
    mx.mark(root, shares_setup="pending" if on else None)


# The script that runs in Windows ---------------------------------------

GUEST_SCRIPT = r"""# Sona Virtual Machines: shared folders in Windows.
# Written by Sona Virtual Machines through the guest agent, and run at
# every start of Windows by the task "Sona shared folders" (SYSTEM).
# 1. Downloads and installs WinFsp, if it is missing.
# 2. Downloads and installs the virtio-win guest tools (driver and the
#    VirtIO-FS service), if the service is missing. A drivers disc in a
#    CD drive is used instead of the download. WinFsp must be signed;
#    the guest tools are not signed by Fedora, but their drivers are.
# 3. Gives each shared folder a drive letter (from Z: down, the same one
#    each time) and mounts it: one folder with the VirtIO-FS service,
#    more than one with WinFsp's launcher.
# What it does goes to C:\ProgramData\Sona\shared-folders.log.
$ErrorActionPreference = 'Continue'
$ProgressPreference = 'SilentlyContinue'
$Run = '__RUN__'
$Tags = @(__TAGS__)
$Dir = 'C:\ProgramData\Sona'
$LetterKey = 'HKLM:\SOFTWARE\Sona\SharedFolders'
New-Item -ItemType Directory -Force -Path $Dir | Out-Null

function Say([string]$text) {
    Add-Content -Path "$Dir\shared-folders.log" -Value ("{0} {1}" -f (Get-Date -Format s), $text)
}

function Report([string]$state, [string]$text) {
    Say "$state $text"
    Set-Content -Path "$Dir\shared-folders-status.tmp" -Value "$Run $state $text" -Encoding ASCII
    Move-Item -Force "$Dir\shared-folders-status.tmp" "$Dir\shared-folders-status.txt"
}

function Fetch([string]$url, [string]$file) {
    for ($i = 0; $i -lt 20; $i++) {
        try {
            # A plain user agent: Fedora's server sends a page that checks
            # for robots to PowerShell's own, which looks like a browser's.
            Invoke-WebRequest -UseBasicParsing -Uri $url -OutFile $file -TimeoutSec 900 -UserAgent 'sona-virtual-machines'
            return $true
        } catch {
            Say "The download of $url failed: $_"
            if ($i -eq 0) { Report working 'Waiting for the internet in Windows.' }
            Start-Sleep 15
        }
    }
    return $false
}

function Signed([string]$file) {
    $signature = Get-AuthenticodeSignature -FilePath $file
    Say ("Signature of {0}: {1}, {2}" -f $file, $signature.Status, $signature.SignerCertificate.Subject)
    return $signature.Status -eq 'Valid'
}

function Install-WinFsp {
    $release = $null
    for ($i = 0; $i -lt 20 -and -not $release; $i++) {
        try {
            $release = Invoke-RestMethod -UseBasicParsing -Uri '__WINFSP_API__' -TimeoutSec 60 `
                -Headers @{ 'User-Agent' = 'sona-virtual-machines' }
        } catch {
            Say "Asking GitHub for WinFsp failed: $_"
            if ($i -eq 0) { Report working 'Waiting for the internet in Windows.' }
            Start-Sleep 15
        }
    }
    if (-not $release) { throw 'WinFsp could not be found on GitHub. Is the machine on the internet?' }
    $asset = $release.assets | Where-Object { $_.name -match '^winfsp-[0-9.]+\.msi$' } | Select-Object -First 1
    if (-not $asset) { throw 'The newest WinFsp release on GitHub has no installer.' }
    Report working ("Downloading WinFsp {0}." -f $release.tag_name)
    $msi = "$Dir\winfsp.msi"
    if (-not (Fetch $asset.browser_download_url $msi)) { throw 'The WinFsp download failed.' }
    if (-not (Signed $msi)) { Remove-Item -Force $msi; throw 'The WinFsp download is not signed; it was not installed.' }
    Report working 'Installing WinFsp.'
    $p = Start-Process -Wait -PassThru msiexec.exe -ArgumentList '/i', "`"$msi`"", '/qn', '/norestart'
    Remove-Item -Force $msi -ErrorAction SilentlyContinue
    if ($p.ExitCode -ne 0 -and $p.ExitCode -ne 3010) { throw "The WinFsp installer failed (code $($p.ExitCode))." }
    Say 'WinFsp is installed.'
}

function Install-GuestTools {
    $tools = $null
    $downloaded = $false
    foreach ($drive in [IO.DriveInfo]::GetDrives()) {
        try {
            $candidate = Join-Path $drive.RootDirectory.FullName 'virtio-win-guest-tools.exe'
            if (Test-Path $candidate) { $tools = $candidate; break }
        } catch { }
    }
    if (-not $tools) {
        Report working 'Downloading the virtio-win guest tools.'
        $tools = "$Dir\virtio-win-guest-tools.exe"
        if (-not (Fetch '__TOOLS_URL__' $tools)) { throw 'The download of the virtio-win guest tools failed.' }
        $downloaded = $true
    }
    # The Fedora project does not sign this installer (nor publish its
    # checksum); it comes over HTTPS from Fedora's server, and Windows
    # itself refuses drivers that are not signed. Check that it is a
    # Windows program and not an error page.
    [void](Signed $tools)
    $head = [byte[]]::new(2)
    $stream = [IO.File]::OpenRead($tools)
    try { [void]$stream.Read($head, 0, 2) } finally { $stream.Close() }
    if ((Get-Item $tools).Length -lt 1MB -or $head[0] -ne 0x4D -or $head[1] -ne 0x5A) {
        if ($downloaded) { Remove-Item -Force $tools }
        throw 'The download of the virtio-win guest tools is not a Windows program; it was not run.'
    }
    Report working 'Installing the virtio-win guest tools.'
    $p = Start-Process -Wait -PassThru -FilePath $tools -ArgumentList '/install', '/quiet', '/norestart'
    if ($downloaded) { Remove-Item -Force $tools -ErrorAction SilentlyContinue }
    Say ("The guest tools installer ended with code {0}." -f $p.ExitCode)
    if (-not (Get-Service VirtioFsSvc -ErrorAction SilentlyContinue)) {
        # Guest tools that are installed already leave a missing service
        # missing; make it from their virtiofs.exe, as their installer does.
        $exe = Get-ChildItem -Path "$env:ProgramFiles\Virtio-Win" -Recurse -Filter virtiofs.exe -ErrorAction SilentlyContinue |
            Select-Object -First 1
        if (-not $exe) { throw "The guest tools did not install the VirtIO-FS service (code $($p.ExitCode))." }
        Say "Making the VirtIO-FS service from $($exe.FullName)."
        New-Service -Name VirtioFsSvc -BinaryPathName "`"$($exe.FullName)`"" -StartupType Manual `
            -DisplayName 'VirtIO-FS Service' -DependsOn 'VirtioFsDrv' | Out-Null
    }
}

function Used-Letters {
    $used = @()
    $used += @(Get-PSDrive -PSProvider FileSystem -ErrorAction SilentlyContinue | ForEach-Object { $_.Name })
    $used += @(Get-CimInstance Win32_LogicalDisk -ErrorAction SilentlyContinue | ForEach-Object { $_.DeviceID.TrimEnd(':') })
    return $used
}

[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
try {
    Say ("Shared folders: {0}" -f ($Tags -join ', '))
    if ($Tags.Count -gt 0) {
        if (-not (Get-Service 'WinFsp.Launcher' -ErrorAction SilentlyContinue)) { Install-WinFsp }
        if (-not (Get-Service VirtioFsSvc -ErrorAction SilentlyContinue)) { Install-GuestTools }
    }

    $fsp = (Get-ItemProperty 'HKLM:\SOFTWARE\WOW6432Node\WinFsp' -ErrorAction SilentlyContinue).InstallDir
    if (-not $fsp) { $fsp = Join-Path ${env:ProgramFiles(x86)} 'WinFsp\' }
    $launchctl = Join-Path $fsp 'bin\launchctl-x64.exe'

    # Take down what this script mounted before, then give out the letters again.
    $old = @{}
    if (Test-Path $LetterKey) {
        $props = Get-ItemProperty $LetterKey
        foreach ($p in $props.PSObject.Properties) {
            if ($p.Name -notlike 'PS*') { $old[$p.Name] = [string]$p.Value }
        }
    }
    Stop-Service VirtioFsSvc -Force -ErrorAction SilentlyContinue
    if (Test-Path $launchctl) {
        foreach ($letter in $old.Values) { & $launchctl stop virtiofs "viofs$letter" 2>&1 | Out-Null }
    }
    $used = Used-Letters
    $letters = [ordered]@{}
    foreach ($tag in $Tags) {
        $letter = $old[$tag]
        if (-not $letter -or ($used -contains $letter) -or ($letters.Values -contains $letter)) {
            $letter = 90..68 | ForEach-Object { [string][char]$_ } |
                Where-Object { ($used -notcontains $_) -and ($letters.Values -notcontains $_) } | Select-Object -First 1
        }
        if (-not $letter) { throw "There is no free drive letter for the shared folder $tag." }
        $letters[$tag] = $letter
    }
    if (Test-Path $LetterKey) { Remove-Item -Force $LetterKey }
    New-Item -Force -Path $LetterKey | Out-Null
    foreach ($tag in $letters.Keys) { Set-ItemProperty -Path $LetterKey -Name $tag -Value $letters[$tag] }

    if ($Tags.Count -eq 0) {
        Set-Service VirtioFsSvc -StartupType Manual -ErrorAction SilentlyContinue
        Unregister-ScheduledTask -TaskName '__TASK__' -Confirm:$false -ErrorAction SilentlyContinue
        Report done 'There are no shared folders any more; their drives are gone.'
        exit 0
    }

    Report working 'Starting the shared folder drives.'
    if ($Tags.Count -eq 1) {
        $fsKey = 'HKLM:\SOFTWARE\VirtIO-FS'
        if (-not (Test-Path $fsKey)) { New-Item -Path $fsKey | Out-Null }
        Set-ItemProperty -Path $fsKey -Name MountPoint -Value ($letters[$Tags[0]] + ':')
        Set-Service VirtioFsSvc -StartupType Automatic
        Start-Service VirtioFsSvc -ErrorAction SilentlyContinue
    } else {
        # The service mounts one folder only; the launcher mounts each of them.
        Set-Service VirtioFsSvc -StartupType Manual
        $svc = Get-CimInstance Win32_Service -Filter "Name='VirtioFsSvc'"
        if ($svc.PathName -match '^"([^"]+)"') { $exe = $Matches[1] }
        elseif ($svc.PathName -match '^(.+?\.exe)') { $exe = $Matches[1] }
        else { $exe = $svc.PathName }
        $reg = 'HKLM:\SOFTWARE\WOW6432Node\WinFsp\Services\virtiofs'
        New-Item -Force -Path $reg | Out-Null
        Set-ItemProperty -Path $reg -Name Executable -Value $exe
        Set-ItemProperty -Path $reg -Name CommandLine -Value '-t %1 -m %2'
        Set-ItemProperty -Path $reg -Name Security -Value 'D:P(A;;RPWPLC;;;SY)(A;;RPWPLC;;;BA)'
        Set-ItemProperty -Path $reg -Name JobControl -Value 1 -Type DWord
        Start-Service 'WinFsp.Launcher' -ErrorAction SilentlyContinue
        foreach ($tag in $Tags) {
            $letter = $letters[$tag]
            & $launchctl start virtiofs "viofs$letter" $tag "$($letter):" 2>&1 | ForEach-Object { Say "launchctl: $_" }
        }
    }

    $missing = @()
    foreach ($tag in $Tags) {
        $letter = $letters[$tag]
        $ok = $false
        for ($i = 0; $i -lt 30 -and -not $ok; $i++) {
            $ok = Test-Path "$($letter):\"
            if (-not $ok) { Start-Sleep 2 }
        }
        if (-not $ok) { $missing += $tag }
    }
    $names = ($Tags | ForEach-Object { "$_ is drive $($letters[$_]):" }) -join ', '
    if ($missing.Count -eq 0) {
        Report done "The shared folders are ready: $names."
    } else {
        $devices = @(Get-PnpDevice -PresentOnly -ErrorAction SilentlyContinue |
            Where-Object { ($_.HardwareID -match 'VEN_1AF4&DEV_(105A|1049)') -or ($_.FriendlyName -like '*VirtIO FS*') })
        if ($devices.Count -lt $Tags.Count) {
            Report restart "WinFsp and the VirtIO-FS service are ready. Shut the machine down and start it again; then $names."
        } else {
            $state = (Get-Service VirtioFsSvc -ErrorAction SilentlyContinue).Status
            Report failed ("These shared folders did not show up: {0}. VirtIO-FS service: {1}. See C:\ProgramData\Sona\shared-folders.log." -f ($missing -join ', '), $state)
        }
    }
} catch {
    Report failed ("{0}" -f $_.Exception.Message)
    exit 1
}
"""


def _quote(text):
    """A PowerShell single-quoted string. Share names are limited to
    letters, digits, dot, dash and underscore; still, quote properly."""
    return "'" + str(text).replace("'", "''") + "'"


def guest_script(share_tags, run):
    """The script for Windows, with CRLF line ends."""
    for tag in share_tags:
        if not mx.TAG_RE.match(tag):
            raise ValueError(f"{tag} is not a valid share name.")
    text = (GUEST_SCRIPT.replace("__RUN__", run)
            .replace("__TAGS__", ", ".join(_quote(t) for t in share_tags))
            .replace("__WINFSP_API__", WINFSP_API)
            .replace("__TOOLS_URL__", TOOLS_URL)
            .replace("__TASK__", TASK_NAME))
    return text.replace("\r\n", "\n").replace("\n", "\r\n")


TASK_SCRIPT = r"""$ErrorActionPreference = 'Stop'
$action = New-ScheduledTaskAction -Execute 'powershell.exe' `
    -Argument '-NoProfile -ExecutionPolicy Bypass -File "__SCRIPT__"'
$trigger = New-ScheduledTaskTrigger -AtStartup
$principal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit (New-TimeSpan -Hours 2)
Register-ScheduledTask -TaskName '__TASK__' -Action $action -Trigger $trigger -Principal $principal `
    -Settings $settings -Force | Out-Null
Start-ScheduledTask -TaskName '__TASK__'
'started'
"""


def task_script():
    return TASK_SCRIPT.replace("__SCRIPT__", SCRIPT_PATH).replace("__TASK__", TASK_NAME)


def encode_powershell(text):
    """PowerShell's -EncodedCommand form: base64 of UTF-16LE."""
    return base64.b64encode(text.encode("utf-16-le")).decode("ascii")


def parse_status(text, run):
    """(state, message) from the status file, or None when it is from
    another run or not readable."""
    line = (text or "").lstrip("\ufeff").strip().splitlines()
    if not line:
        return None
    parts = line[0].split(" ", 2)
    if len(parts) < 2 or parts[0] != run or parts[1] not in STATES:
        return None
    return parts[1], (parts[2] if len(parts) > 2 else "")


def new_run():
    return secrets.token_hex(6)


# The guest agent -------------------------------------------------------

class AgentError(Exception):
    pass


def agent(domain, command, arguments=None, timeout=10):
    """One guest agent command; its "return" value."""
    if libvirt_qemu is None:
        raise AgentError("libvirt's QEMU module is missing.")
    request = {"execute": command}
    if arguments is not None:
        request["arguments"] = arguments
    try:
        answer = libvirt_qemu.qemuAgentCommand(domain, json.dumps(request), timeout, 0)
    except LibvirtError as exc:
        raise AgentError(str(exc)) from exc
    try:
        return json.loads(answer).get("return")
    except (TypeError, ValueError) as exc:
        raise AgentError(f"The guest agent gave an answer that is not JSON: {answer!r}") from exc


def agent_answers(domain):
    try:
        agent(domain, "guest-ping", timeout=3)
        return True
    except AgentError:
        return False


def run_in_guest(domain, path, args, wait=120):
    """Run PATH ARGS in the guest and wait for it; (exit code, output)."""
    pid = agent(domain, "guest-exec", {"path": path, "arg": list(args), "capture-output": True})["pid"]
    end = time.monotonic() + wait
    while time.monotonic() < end:
        status = agent(domain, "guest-exec-status", {"pid": pid})
        if status.get("exited"):
            out = base64.b64decode(status.get("out-data", "")).decode("utf-8", "replace")
            err = base64.b64decode(status.get("err-data", "")).decode("utf-8", "replace")
            return status.get("exitcode", -1), (out + err).strip()
        time.sleep(1)
    raise AgentError(f"{path} did not end in {wait} seconds in the guest.")


def clean_output(text):
    """PowerShell's output without its progress records (#< CLIXML and
    the XML after it), which it writes to the error stream."""
    return "\n".join(line for line in text.splitlines()
                     if not line.startswith(("#< CLIXML", "<Objs "))).strip()


def powershell(domain, text, wait=120):
    code, out = run_in_guest(domain, "powershell.exe",
                             ["-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                              "-EncodedCommand", encode_powershell("$ProgressPreference = 'SilentlyContinue'\n" + text)],
                             wait)
    return code, clean_output(out)


def write_file(domain, path, data):
    handle = agent(domain, "guest-file-open", {"path": path, "mode": "wb"})
    try:
        for start in range(0, len(data), CHUNK):
            piece = data[start:start + CHUNK]
            done = agent(domain, "guest-file-write",
                         {"handle": handle, "buf-b64": base64.b64encode(piece).decode("ascii")})
            if done.get("count") != len(piece):
                raise AgentError(f"Writing {path} in the guest stopped short.")
    finally:
        agent(domain, "guest-file-close", {"handle": handle})


def read_file(domain, path, limit=65536):
    handle = agent(domain, "guest-file-open", {"path": path, "mode": "rb"})
    try:
        got = agent(domain, "guest-file-read", {"handle": handle, "count": limit})
        return base64.b64decode(got.get("buf-b64", "")).decode("utf-8", "replace")
    finally:
        agent(domain, "guest-file-close", {"handle": handle})


def push(domain, share_tags):
    """Put the script in Windows and start its task. Returns the run's
    identifier for status(). Raises AgentError when it cannot."""
    run = new_run()
    code, out = powershell(domain, f"New-Item -ItemType Directory -Force -Path '{GUEST_DIR}' | Out-Null; 'ok'")
    if code != 0:
        raise AgentError(f"Could not make {GUEST_DIR} in Windows: {out}")
    write_file(domain, SCRIPT_PATH, guest_script(share_tags, run).encode("ascii"))
    code, out = powershell(domain, task_script())
    if code != 0:
        raise AgentError(f"Could not start the task {TASK_NAME} in Windows: {out}")
    return run


def status(domain, run):
    """(state, message) of the run, or None while there is nothing yet
    (or the guest agent is away, as it is while the guest tools are
    installed)."""
    try:
        return parse_status(read_file(domain, STATUS_PATH), run)
    except AgentError:
        return None


# Watching the machines -------------------------------------------------

class Watcher:
    """Called every few seconds with the person's machines (step); sets
    up the shared folders of each running Windows machine that waits for
    it, and returns what to tell the person: a list of (state, text),
    state being started, working, done, restart, failed or no-agent.
    No GTK here, so it can be tested with stand-in machines."""

    TELL_AFTER = 600      # seconds running with no guest agent before saying so
    GIVE_UP = 3600        # seconds without a final word from Windows
    TRIES = 3             # failed attempts to start the script

    def __init__(self, clock=time.monotonic, push=None, status=None, answers=None):
        self.clock = clock
        self.push = push or globals()["push"]
        self.status = status or globals()["status"]
        self.answers = answers or agent_answers
        self.jobs = {}
        self.waiting = {}
        self.told = set()
        self.failures = {}

    def forget(self, uuid):
        for table in (self.jobs, self.waiting, self.failures):
            table.pop(uuid, None)
        self.told.discard(uuid)

    @staticmethod
    def clear(domain):
        root = mx.parse(domain.XMLDesc(INACTIVE))
        set_pending(root, False)
        domain.connect().defineXML(mx.to_string(root))

    def step(self, domains):
        events = []
        for domain in domains:
            try:
                events += self.one(domain)
            except LibvirtError:
                continue
        return events

    def one(self, domain):
        uuid, name = domain.UUIDString(), domain.name()
        root = mx.parse(domain.XMLDesc(INACTIVE))
        if not pending(root) or not is_windows(root):
            self.forget(uuid)
            return []
        if not domain.isActive():
            self.waiting.pop(uuid, None)
            return []
        now = self.clock()
        job = self.jobs.get(uuid)
        if job:
            found = self.status(domain, job["run"])
            if found is None:
                if now - job["since"] > self.GIVE_UP:
                    self.clear(domain)
                    self.forget(uuid)
                    return [("failed", f"Shared folders in {name}: Windows did not finish setting them up in an hour. "
                                       "See C:\\ProgramData\\Sona\\shared-folders.log in Windows. "
                                       "Machine, Set up shared folders in Windows tries again.")]
                return []
            state, text = found
            if state == "working":
                if text != job.get("last"):
                    job["last"] = text
                    return [("working", f"{name}: {text}")]
                return []
            self.clear(domain)
            self.forget(uuid)
            if state == "failed":
                return [("failed", f"Shared folders in {name} could not be set up: {text} "
                                   "Machine, Set up shared folders in Windows tries again.")]
            return [(state, f"{name}: {text}")]
        if not self.answers(domain):
            first = self.waiting.setdefault(uuid, now)
            if now - first >= self.TELL_AFTER and uuid not in self.told:
                self.told.add(uuid)
                return [("no-agent", f"{name} has shared folders to set up in Windows, but its guest agent does not "
                                     "answer. Install the guest tools from the Windows drivers disc (Help, Guest "
                                     "tools); then the folders are set up by themselves.")]
            return []
        try:
            run = self.push(domain, tags(root))
        except AgentError as exc:
            count = self.failures[uuid] = self.failures.get(uuid, 0) + 1
            if count >= self.TRIES:
                self.clear(domain)
                self.forget(uuid)
                return [("failed", f"Shared folders in {name} could not be set up: {exc} "
                                   "Machine, Set up shared folders in Windows tries again.")]
            return []
        self.jobs[uuid] = {"run": run, "since": now}
        self.failures.pop(uuid, None)
        if not tags(root):
            return [("started", f"{name}: taking the shared folder drives away in Windows.")]
        return [("started", f"{name}: setting up the shared folders in Windows. Windows downloads and installs "
                            "WinFsp and the guest tools if they are missing; this takes a few minutes.")]
