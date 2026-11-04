param([string]$ToolsRoot = (Join-Path $env:USERPROFILE 'Documents/Codex/DevTools'))
$ErrorActionPreference = 'Stop'
$registryPath = Join-Path $ToolsRoot 'registry.json'
$registry = Get-Content -LiteralPath $registryPath -Raw | ConvertFrom-Json
$python = $registry.python.executable
if (-not (Test-Path -LiteralPath $python)) { throw "Registered Python was not found: $python" }
$projectsRoot = Join-Path (Split-Path $ToolsRoot -Parent) 'Projects'
$destination = [IO.Path]::GetFullPath((Join-Path $projectsRoot 'ic-remote'))
$source = [IO.Path]::GetFullPath($PSScriptRoot)
$files = @('ic_remote.py', 'remote_worker.py', 'README.md', 'runtime.json',
    'config.example.json', '.gitignore', 'install.ps1',
    'tests/test_remote.py', '.github/workflows/tests.yml')
foreach ($file in $files) {
    $target = Join-Path $destination $file
    New-Item -ItemType Directory -Path (Split-Path $target -Parent) -Force | Out-Null
    if ($source -ne $destination) {
        Copy-Item -LiteralPath (Join-Path $source $file) -Destination $target -Force
    }
}
$launcher = @'
param([Parameter(ValueFromRemainingArguments=$true)][string[]]$RemoteArguments)
$ErrorActionPreference = 'Stop'
$registry = Get-Content -LiteralPath (Join-Path $PSScriptRoot 'registry.json') -Raw | ConvertFrom-Json
$project = Join-Path (Split-Path $PSScriptRoot -Parent) 'Projects/ic-remote/ic_remote.py'
& $registry.python.executable $project @RemoteArguments
exit $LASTEXITCODE
'@
$launcherPath = Join-Path $ToolsRoot 'ic-remote.ps1'
[IO.File]::WriteAllText($launcherPath, $launcher + "`n", [Text.UTF8Encoding]::new($false))
$entry = [pscustomobject]@{
    version = '0.1.0'
    launcher = $launcherPath
    source_checkout = $destination
    python = $python
    config = (Join-Path $ToolsRoot 'config/ic-remote/lab.json')
    restore = 'Run install.ps1, restore protected config/key, then doctor'
}
$registry.applications | Add-Member -MemberType NoteProperty -Name 'ic-remote' -Value $entry -Force
[IO.File]::WriteAllText($registryPath, ($registry | ConvertTo-Json -Depth 20) + "`n", [Text.UTF8Encoding]::new($false))
Write-Output "Installed: $destination"
Write-Output "Launcher: $launcherPath"
Write-Output 'No server authentication or server configuration was changed.'
