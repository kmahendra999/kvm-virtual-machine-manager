<#
.SYNOPSIS
    Copies the portal to the controller node and (re)starts it.

.DESCRIPTION
    Does not need an elevated PowerShell. Run again after changing anything
    under portal\ or scripts\node\provision-vm.sh.

.EXAMPLE
    .\Deploy-Portal.ps1
#>
[CmdletBinding()]
param(
    [string]$NodeIp = '192.168.250.11',
    [string]$User = 'kvmadmin',
    [string]$KeyPath = (Join-Path $env:USERPROFILE '.ssh\kvm_lab_ed25519')
)

$ErrorActionPreference = 'Stop'
$repo = Split-Path $PSScriptRoot -Parent
$target = "$User@$NodeIp"
$sshOpts = @('-i', $KeyPath, '-o', 'StrictHostKeyChecking=no', '-o', 'UserKnownHostsFile=NUL', '-o', 'LogLevel=ERROR')

ssh @sshOpts $target 'mkdir -p ~/kvm-portal/node'
if ($LASTEXITCODE -ne 0) { throw "Cannot reach $target over SSH." }

scp @sshOpts -r (Join-Path $repo 'portal\backend') (Join-Path $repo 'portal\frontend') (Join-Path $repo 'portal\deploy') "${target}:kvm-portal/"
if ($LASTEXITCODE -ne 0) { throw 'Copying the portal files failed.' }
scp @sshOpts (Join-Path $repo 'scripts\node\provision-vm.sh') "${target}:kvm-portal/node/"
if ($LASTEXITCODE -ne 0) { throw 'Copying provision-vm.sh failed.' }

ssh @sshOpts $target "sed -i 's/\r`$//' ~/kvm-portal/deploy/install.sh; bash ~/kvm-portal/deploy/install.sh"
if ($LASTEXITCODE -ne 0) { throw 'The portal installer reported an error (see above).' }

Write-Host "Portal: http://${NodeIp}:8080" -ForegroundColor Green
