$ErrorActionPreference = 'Stop'
$env:Path = [Environment]::GetEnvironmentVariable('Path','Machine') + ';' + [Environment]::GetEnvironmentVariable('Path','User')
$Url = if ($env:LOCAL_URL) { $env:LOCAL_URL } else { 'http://127.0.0.1:9510' }
Write-Output "Starting Cloudflare quick tunnel for $Url"
Write-Output 'Share the root URL that cloudflared prints, not /mobile_test/index.html.'
cloudflared tunnel --url $Url --no-autoupdate
