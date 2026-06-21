$ErrorActionPreference = 'Stop'
$ruleName = 'ABC_PROJECT Dashboard 9511 Inbound'
$ports = '9511'

# Remove stale copies with same name to keep rule deterministic
Get-NetFirewallRule -DisplayName $ruleName -ErrorAction SilentlyContinue | Remove-NetFirewallRule

New-NetFirewallRule `
  -DisplayName $ruleName `
  -Direction Inbound `
  -Action Allow `
  -Protocol TCP `
  -LocalPort $ports `
  -Profile Any `
  -Enabled True | Out-Null

# Also enable inbound from WSL hosted networking if Windows has Hyper-V firewall active
try {
  Set-NetFirewallHyperVVMSetting -Name '{40E0AC32-46A5-438A-A0B2-2B479E8F2E90}' -DefaultInboundAction Allow -ErrorAction Stop
} catch {
  # Not available or not needed on some WSL/Windows builds
}

Get-NetFirewallRule -DisplayName $ruleName | Select-Object DisplayName,Enabled,Direction,Action,Profile | Format-List
