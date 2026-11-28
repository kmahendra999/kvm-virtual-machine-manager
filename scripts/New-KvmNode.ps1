<#
.SYNOPSIS
    Creates one KVM "node": an Ubuntu Server VM in Hyper-V with nested
    virtualization enabled and KVM/libvirt installed.

.DESCRIPTION
    Run from an elevated (Administrator) PowerShell. The script:
      1. Creates an internal Hyper-V switch with NAT (192.168.250.0/24) - once.
      2. Uses the existing WSL distro to download the Ubuntu cloud image,
         convert it to VHDX and build a cloud-init seed ISO.
      3. Creates a Generation 2 VM with nested virtualization exposed.
      4. Boots it; cloud-init installs KVM, libvirt and virt-install.
      5. Waits for SSH and verifies that KVM works inside the node.

    Run again with -NodeIndex 2 (3, 4 ...) to add more nodes.

.EXAMPLE
    .\New-KvmNode.ps1
    .\New-KvmNode.ps1 -NodeIndex 2 -Cpu 8 -MemoryGB 48
#>
[CmdletBinding()]
param(
    [ValidateRange(1, 200)]
    [int]$NodeIndex = 1,
    [string]$NodeName = "kvm-node$NodeIndex",
    [int]$Cpu = 8,
    [int]$MemoryGB = 32,
    [int]$DiskGB = 200,
    [string]$Root = 'D:\HyperV\kvm-lab',
    [string]$WslDistro = 'Ubuntu',
    [string]$AdminUser = 'kvmadmin',
    [string]$ImageUrl = 'https://cloud-images.ubuntu.com/noble/current/noble-server-cloudimg-amd64.img'
)

$ErrorActionPreference = 'Stop'

$SwitchName = 'KvmLab'
$NatName    = 'KvmLabNat'
$Subnet     = '192.168.250'
$GatewayIp  = "$Subnet.1"
$NodeIp     = "$Subnet.$(10 + $NodeIndex)"
$KeyPath    = Join-Path $env:USERPROFILE '.ssh\kvm_lab_ed25519'

function Write-Step([string]$Text) { Write-Host "`n==> $Text" -ForegroundColor Cyan }

function Write-LfFile([string]$Path, [string]$Content) {
    # Linux tools need LF line endings and no BOM.
    $utf8 = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllText($Path, $Content.Replace("`r`n", "`n"), $utf8)
}

function ConvertTo-WslPath([string]$WindowsPath) {
    $full = [System.IO.Path]::GetFullPath($WindowsPath)
    '/mnt/' + $full.Substring(0, 1).ToLower() + $full.Substring(2).Replace('\', '/')
}

function Test-TcpPort([string]$Address, [int]$Port) {
    $client = New-Object System.Net.Sockets.TcpClient
    try {
        $async = $client.BeginConnect($Address, $Port, $null, $null)
        if ($async.AsyncWaitHandle.WaitOne(2000) -and $client.Connected) { return $true }
        return $false
    } catch { return $false } finally { $client.Close() }
}

# ---------------------------------------------------------------- checks ---
Write-Step 'Checking prerequisites'

$identity  = [Security.Principal.WindowsIdentity]::GetCurrent()
$principal = New-Object Security.Principal.WindowsPrincipal($identity)
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw 'Run this script from an elevated (Administrator) PowerShell.'
}
if (-not (Get-Module -ListAvailable -Name Hyper-V)) {
    throw 'The Hyper-V PowerShell module is missing. Enable "Hyper-V Management Tools" in Windows Features.'
}
if (Get-VM -Name $NodeName -ErrorAction SilentlyContinue) {
    throw "A VM named '$NodeName' already exists. Use -NodeIndex to create another node, or remove the old VM first."
}
$cpuVendor = (Get-CimInstance Win32_Processor | Select-Object -First 1).Manufacturer
if ($cpuVendor -notmatch 'Intel') {
    Write-Warning "CPU vendor is '$cpuVendor'. Nested virtualization on Windows 10 is only supported on Intel."
}
if (-not (Get-Command ssh-keygen -ErrorAction SilentlyContinue)) {
    throw 'OpenSSH client (ssh, ssh-keygen) not found. Install the "OpenSSH Client" optional feature.'
}
wsl -d $WslDistro -u root -- true
if ($LASTEXITCODE -ne 0) { throw "WSL distro '$WslDistro' could not be started." }

$NodeDir = Join-Path $Root $NodeName
if (Test-Path $NodeDir) {
    throw "Folder '$NodeDir' already exists (left over from an earlier attempt?). Delete it and run again."
}
New-Item -ItemType Directory -Force -Path (Join-Path $Root 'cache') | Out-Null
New-Item -ItemType Directory -Force -Path $NodeDir | Out-Null

# --------------------------------------------------------------- network ---
Write-Step "Preparing virtual network '$SwitchName' ($Subnet.0/24)"

if (-not (Get-VMSwitch -Name $SwitchName -ErrorAction SilentlyContinue)) {
    New-VMSwitch -Name $SwitchName -SwitchType Internal | Out-Null
}
$ifAlias = "vEthernet ($SwitchName)"
if (-not (Get-NetIPAddress -InterfaceAlias $ifAlias -IPAddress $GatewayIp -ErrorAction SilentlyContinue)) {
    New-NetIPAddress -InterfaceAlias $ifAlias -IPAddress $GatewayIp -PrefixLength 24 | Out-Null
}
if (-not (Get-NetNat -Name $NatName -ErrorAction SilentlyContinue)) {
    $otherNat = Get-NetNat -ErrorAction SilentlyContinue
    try {
        New-NetNat -Name $NatName -InternalIPInterfaceAddressPrefix "$Subnet.0/24" | Out-Null
    } catch {
        if ($otherNat) {
            throw "Could not create NAT '$NatName'. Another NAT already exists ($($otherNat.Name -join ', ')) and Windows 10 may allow only one. Original error: $($_.Exception.Message)"
        }
        throw
    }
}
# Let the host route between this switch and WSL, so tools in WSL can reach the node.
Get-NetIPInterface -AddressFamily IPv4 |
    Where-Object { $_.InterfaceAlias -eq $ifAlias -or $_.InterfaceAlias -like 'vEthernet (WSL*' } |
    Set-NetIPInterface -Forwarding Enabled

$dns = @()
$route = Get-NetRoute -DestinationPrefix '0.0.0.0/0' -ErrorAction SilentlyContinue |
    Sort-Object RouteMetric | Select-Object -First 1
if ($route) {
    $dns = @((Get-DnsClientServerAddress -InterfaceIndex $route.ifIndex -AddressFamily IPv4).ServerAddresses)
}
if ($dns.Count -eq 0) { $dns = @('8.8.8.8', '1.1.1.1') }
Write-Host "Node IP: $NodeIp   Gateway: $GatewayIp   DNS: $($dns -join ', ')"

# --------------------------------------------------------------- ssh key ---
Write-Step 'Preparing SSH key'

if (-not (Test-Path $KeyPath)) {
    New-Item -ItemType Directory -Force -Path (Split-Path $KeyPath) | Out-Null
    ssh-keygen -q -t ed25519 -N '""' -C 'kvm-lab' -f $KeyPath
    if ($LASTEXITCODE -ne 0) { throw 'ssh-keygen failed.' }
}
$publicKey = (Get-Content "$KeyPath.pub" -Raw).Trim()

# ------------------------------------------------------------ cloud-init ---
Write-Step 'Writing cloud-init configuration'

$userData = @"
#cloud-config
hostname: $NodeName
manage_etc_hosts: true
users:
  - name: $AdminUser
    gecos: KVM Lab Admin
    shell: /bin/bash
    sudo: ALL=(ALL) NOPASSWD:ALL
    lock_passwd: true
    ssh_authorized_keys:
      - $publicKey
ssh_pwauth: false
package_update: true
packages:
  - qemu-kvm
  - libvirt-daemon-system
  - libvirt-clients
  - virtinst
  - cpu-checker
  - cloud-image-utils
  - ovmf
  - swtpm
  - netcat-openbsd
runcmd:
  - usermod -aG libvirt,kvm $AdminUser
  - systemctl enable --now libvirtd
  - virsh net-autostart default
  - virsh net-start default || true
"@

$metaData = @"
instance-id: $NodeName-$(Get-Date -Format 'yyyyMMddHHmmss')
local-hostname: $NodeName
"@

$networkConfig = @"
version: 2
ethernets:
  nic0:
    match:
      name: "e*"
    addresses:
      - $NodeIp/24
    routes:
      - to: default
        via: $GatewayIp
    nameservers:
      addresses: [$($dns -join ', ')]
"@

Write-LfFile (Join-Path $NodeDir 'user-data') $userData
Write-LfFile (Join-Path $NodeDir 'meta-data') $metaData
Write-LfFile (Join-Path $NodeDir 'network-config') $networkConfig

# ------------------------------------------------- image + seed (in WSL) ---
Write-Step "Downloading the Ubuntu image and building the disk (inside WSL '$WslDistro')"

$buildScript = @'
#!/usr/bin/env bash
set -euo pipefail
ROOT="$1"; NODE="$2"; URL="$3"
export DEBIAN_FRONTEND=noninteractive

if ! command -v qemu-img >/dev/null || ! command -v cloud-localds >/dev/null || ! command -v wget >/dev/null; then
    apt-get update -y
    apt-get install -y qemu-utils cloud-image-utils wget
fi

IMG="$ROOT/cache/$(basename "$URL")"
if [ ! -f "$IMG.done" ]; then
    wget -c --progress=dot:giga -O "$IMG" "$URL"
    touch "$IMG.done"
fi

qemu-img convert -p -f qcow2 -O vhdx -o subformat=dynamic "$IMG" "$ROOT/$NODE/disk.vhdx"
cloud-localds --network-config="$ROOT/$NODE/network-config" \
    "$ROOT/$NODE/seed.iso" "$ROOT/$NODE/user-data" "$ROOT/$NODE/meta-data"
'@

$buildPath = Join-Path $Root 'cache\build-node.sh'
Write-LfFile $buildPath $buildScript
wsl -d $WslDistro -u root -- bash (ConvertTo-WslPath $buildPath) (ConvertTo-WslPath $Root) $NodeName $ImageUrl
if ($LASTEXITCODE -ne 0) { throw 'Building the disk image inside WSL failed. See the output above.' }

$VhdPath = Join-Path $NodeDir 'disk.vhdx'
$IsoPath = Join-Path $NodeDir 'seed.iso'
if (-not (Test-Path $VhdPath) -or -not (Test-Path $IsoPath)) { throw 'Disk or seed ISO was not produced.' }

# Hyper-V refuses virtual disks that carry the NTFS sparse flag.
fsutil sparse setflag $VhdPath 0 | Out-Null
Resize-VHD -Path $VhdPath -SizeBytes ($DiskGB * 1GB)

# -------------------------------------------------------------------- VM ---
Write-Step "Creating Hyper-V VM '$NodeName' ($Cpu vCPU, $MemoryGB GB RAM, $DiskGB GB disk)"

New-VM -Name $NodeName -Generation 2 -MemoryStartupBytes ($MemoryGB * 1GB) `
    -VHDPath $VhdPath -SwitchName $SwitchName -Path $Root | Out-Null
Set-VMMemory -VMName $NodeName -DynamicMemoryEnabled $false          # required for nested virtualization
Set-VMProcessor -VMName $NodeName -Count $Cpu -ExposeVirtualizationExtensions $true
Set-VMNetworkAdapter -VMName $NodeName -MacAddressSpoofing On
Add-VMDvdDrive -VMName $NodeName -Path $IsoPath
Set-VMFirmware -VMName $NodeName -SecureBootTemplate 'MicrosoftUEFICertificateAuthority' `
    -FirstBootDevice (Get-VMHardDiskDrive -VMName $NodeName)
Set-VM -Name $NodeName -AutomaticCheckpointsEnabled $false -AutomaticStartAction Start -AutomaticStopAction ShutDown
Start-VM -Name $NodeName

# ---------------------------------------------------------------- verify ---
Write-Step "Waiting for the node to boot and answer on SSH ($NodeIp)"

$deadline = (Get-Date).AddMinutes(10)
while (-not (Test-TcpPort $NodeIp 22)) {
    if ((Get-Date) -gt $deadline) {
        throw "No SSH on $NodeIp after 10 minutes. Open the VM console in Hyper-V Manager to see where it stopped."
    }
    Start-Sleep -Seconds 5
}

Write-Step 'Waiting for cloud-init to finish installing KVM (several minutes)'

$sshArgs = @('-i', $KeyPath, '-o', 'StrictHostKeyChecking=no', '-o', 'UserKnownHostsFile=NUL',
             '-o', 'LogLevel=ERROR', '-o', 'ConnectTimeout=10', "$AdminUser@$NodeIp")
$ready = $false
for ($i = 0; $i -lt 30; $i++) {
    ssh @sshArgs 'cloud-init status --wait'
    if ($LASTEXITCODE -ne 255) { $ready = $true; break }   # 255 = SSH itself failed (user not created yet)
    Start-Sleep -Seconds 10
}
if (-not $ready) { throw "Could not log in to $NodeIp as $AdminUser." }

Write-Step 'Verifying KVM inside the node'
ssh @sshArgs 'sudo kvm-ok; echo; virsh -c qemu:///system version; echo; virsh -c qemu:///system net-list --all'
$kvmOk = ($LASTEXITCODE -eq 0)

Write-Host ''
if ($kvmOk) {
    Write-Host "Node '$NodeName' is ready." -ForegroundColor Green
} else {
    Write-Warning "Node '$NodeName' was created, but the KVM check reported a problem (see above)."
}
Write-Host "  SSH:      ssh -i `"$KeyPath`" $AdminUser@$NodeIp"
Write-Host "  libvirt:  qemu+ssh://$AdminUser@$NodeIp/system?keyfile=$($KeyPath.Replace('\', '/'))"
Write-Host "  Files:    $NodeDir"
