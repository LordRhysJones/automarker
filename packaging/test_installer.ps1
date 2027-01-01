# Really installs, runs, updates and uninstalls AutoMarker for the current user.  Refuses to touch an existing
# installation or its data.  RadioBOSS is only read, except that the test song may be written and verified.
param([string]$Log = (Join-Path $env:TEMP 'automarker-installer-test.txt'), [string]$Song = 'deck the hall', [string]$Old = '')
$setup = (Get-ChildItem (Join-Path (Split-Path $PSScriptRoot) 'dist\AutoMarker-Setup-*.exe') |
    Sort-Object LastWriteTime | Select-Object -Last 1).FullName
$name = 'AutoMarker'
$app = "$env:LOCALAPPDATA\Programs\$name"
$data = "$env:LOCALAPPDATA\$name"
$other = Join-Path $env:TEMP "AutoMarker d$([char]0xE4)ta test"
$key = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\{6B0E6B5C-3D0B-4F5E-9C55-7A1E6C2F4D18}_is1'
$links = "$([Environment]::GetFolderPath('Programs'))\$name.lnk", "$([Environment]::GetFolderPath('Desktop'))\$name.lnk"
$script:failed = 0
function Write-Line($t) { $t; Add-Content $Log $t -Encoding utf8 }
function Assert-That($what, $ok) { if (-not $ok) { $script:failed++ }; Write-Line ("{0}  {1}" -f $(if ($ok) { 'ok  ' } else { 'FAIL' }), $what) }
function Install-App([string[]]$more, $file = $setup) {
    $sw = [Diagnostics.Stopwatch]::StartNew()
    $p = Start-Process $file -PassThru -Wait -ArgumentList (@('/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART', '/TASKS=desktopicon') + @($more | Where-Object { $_ }))
    Write-Line "      setup ended with $($p.ExitCode) after $([int]$sw.Elapsed.TotalSeconds) s"
    $p.ExitCode
}
function Read-Folder { (Get-Content "$app\data-folder.txt" -Encoding UTF8 -ErrorAction SilentlyContinue | Select-Object -First 1) }

Set-Content $Log "Testing $setup" -Encoding utf8
$oldName = 'RadioBOSS AutoMarker'
foreach ($x in $app, $data, $other, $key, "$env:LOCALAPPDATA\Programs\$oldName", "$env:LOCALAPPDATA\$oldName") { if (Test-Path $x) { Write-Line "STOP  already exists: $x"; Write-Line 'DONE'; exit 1 } }
Remove-Item env:AUTOMARKER_DATA, env:PYTHONPATH -ErrorAction SilentlyContinue
$env:Path = "$env:SystemRoot\System32;$env:SystemRoot"      # nothing from this computer's tools may be needed

Assert-That 'installs without questions' ((Install-App)[-1] -eq 0)
if ($script:failed) { Write-Line 'DONE'; exit 1 }
Assert-That 'listed in Windows under installed apps' (Test-Path $key)
Assert-That 'Start menu and desktop shortcuts' (-not ($links | Where-Object { -not (Test-Path $_) }))
Assert-That 'default data folder' ((Read-Folder) -eq $data)
Write-Line ('      installed size {0:N1} GB' -f ((Get-ChildItem $app -Recurse -File | Measure-Object Length -Sum).Sum / 1GB))
$out = & "$app\automarker-cli.exe" status
Assert-That "connects to RadioBOSS: $($out | Select-Object -First 1)" ($LASTEXITCODE -eq 0)
$out = & "$app\automarker-cli.exe" process --mode reanalyse --contains $Song
Assert-That 'analyses and verifies a real song' ($LASTEXITCODE -eq 0 -and ($out -match 'Tracks fully verified: 1'))
$out | Where-Object { $_ -match 'completed  |Markers|Processing time' } | ForEach-Object { Write-Line "      $($_.Trim())" }
Assert-That 'history is in the data folder, not in the program folder' ((Test-Path "$data\automarker.db") -and -not (Test-Path "$app\data"))

'{"playout": "radioboss"}' | Set-Content "$data\settings.json" -Encoding ascii      # as if chosen in the first window
$g = Start-Process $links[0] -PassThru
$sw = [Diagnostics.Stopwatch]::StartNew()
do { Start-Sleep -Milliseconds 500; $w = Get-Process $name -ErrorAction SilentlyContinue | Where-Object MainWindowTitle } until ($w -or $sw.Elapsed.TotalSeconds -gt 60)
Assert-That "opens from the Start menu ($([int]$sw.Elapsed.TotalSeconds) s)" ([bool]$w)
$code = (Install-App)[-1]
Assert-That 'setup refuses while AutoMarker is open' ($w -and $code -is [int] -and $code -ne 0)
if ($w) { [void]$w[0].CloseMainWindow(); Assert-That 'closes' ($w[0].WaitForExit(20000)) }

Set-Content "$app\_internal\old-part.txt" 'from an older version'
$before = (Get-FileHash "$data\automarker.db").Hash
Assert-That 'updates over itself, with another data folder' ((Install-App "/DATADIR=`"$other`"")[-1] -eq 0)
Assert-That 'old program parts are gone' (-not (Test-Path "$app\_internal\old-part.txt"))
Assert-That 'history untouched by the update' ((Get-FileHash "$data\automarker.db").Hash -eq $before)
Assert-That 'new data folder is set' ((Read-Folder) -eq $other)
$null = & "$app\automarker-cli.exe" process --mode failed --contains no-such-song    # opens the history, changes nothing
Assert-That 'new data folder is used' (Test-Path -LiteralPath "$other\automarker.db")
Assert-That 'updates again' ((Install-App)[-1] -eq 0)
Assert-That 'remembers the chosen data folder' ((Read-Folder) -eq $other)

$p = Start-Process "$app\unins000.exe" -PassThru -Wait -ArgumentList '/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART'
$sw.Restart(); while ((Test-Path $app) -and $sw.Elapsed.TotalSeconds -lt 30) { Start-Sleep -Milliseconds 300 }
Assert-That 'uninstalls completely' ($p.ExitCode -eq 0 -and -not (Test-Path $app) -and -not (Test-Path $key) -and -not ($links | Where-Object { Test-Path $_ }))
Assert-That 'history survives uninstalling' ((Test-Path "$data\automarker.db") -and (Test-Path -LiteralPath "$other\automarker.db"))
# both folders were created by this test (checked at the start)
Remove-Item -LiteralPath $data, $other -Recurse -Force -Confirm:$false

if ($Old) {     # from version 1.0, which had another name
    $app = "$env:LOCALAPPDATA\Programs\$oldName"; $data = "$env:LOCALAPPDATA\$oldName"
    Assert-That 'version 1.0 installs' ((Install-App @() $Old)[-1] -eq 0)
    $null = & "$app\automarker-cli.exe" process --mode missing --contains $Song
    Assert-That 'version 1.0 wrote its history' (Test-Path "$data\automarker.db")
    Assert-That 'updates version 1.0' ((Install-App)[-1] -eq 0)
    Assert-That 'the old history folder stays in use' ((Read-Folder) -eq $data)
    $oldLinks = $links | ForEach-Object { Join-Path (Split-Path $_) "$oldName.lnk" }
    Assert-That 'nothing with the old name is left' (-not ((@("$app\$oldName.exe") + $oldLinks) | Where-Object { Test-Path $_ }) -and (Test-Path "$app\$name.exe") -and -not ($links | Where-Object { -not (Test-Path $_) }))
    $out = & "$app\automarker-cli.exe" process --mode missing --contains $Song
    Assert-That "old history is understood: $($out | Select-Object -First 1)" ($LASTEXITCODE -eq 0 -and -not (Test-Path "$env:LOCALAPPDATA\$name"))
    $p = Start-Process "$app\unins000.exe" -PassThru -Wait -ArgumentList '/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART'
    $sw.Restart(); while ((Test-Path $app) -and $sw.Elapsed.TotalSeconds -lt 30) { Start-Sleep -Milliseconds 300 }
    Assert-That 'uninstalls completely after the update' (-not (Test-Path $app) -and -not (Test-Path $key) -and -not ($links | Where-Object { Test-Path $_ }))
    Remove-Item -LiteralPath $data -Recurse -Force -Confirm:$false
}
Write-Line "$script:failed failed"
Write-Line 'DONE'
