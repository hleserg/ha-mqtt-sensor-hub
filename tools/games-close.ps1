# Body of the HASS.Agent PowerShell command "games_close" on bigpc
# (packages/games_limit.yaml); pasted inline into commands.json, not run as a
# file: bigpc's execution policy is AllSigned, and HASS.Agent runs inline
# commands via -EncodedCommand, which the policy does not cover.
# Closes Minecraft gracefully (never force-killed: modpack world save takes ~18 s)
# and closes other running games (Steam/Epic/EA/Xbox/VKPlay/Riot/Games/Roblox).
# Logs the last run to %TEMP%\games-close.log.
$DryRun = $false
$sw = [Diagnostics.Stopwatch]::StartNew()
$nowEpoch = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
$log = @((Get-Date -Format s) + ' dry=' + $DryRun)

$skipDirs = @('steamvr','steamworks shared','mixedrealityvrdriver','wallpaper_engine','lossless scaling','launcher','epic online services','directxredist','riot client','vanguard')
$skipExeRe = 'unins|crash|redist|vc_redist|vcredist|dxsetup|helper|report|update|webhelper|cef|setup|install|awesomium|overlay|launcher|easyanticheat|eac_|battleye|beservice|steamerror|bspzip|hammer|hlmv|studiomdl|gmad|vpk|vtex|vbsp|vrad|vvis|captioncompiler|shadercompile|splitskybox|elementviewer|mksheet|demoinfo|vtf2tga|hlfaceposer|gmpublish|dmxconvert|dmxedit'
$libMarkers = @('\steamapps\common\','\epic games\','\ea games\','\xboxgames\','\vkplay\','\riot games\',':\games\')

# Cooldown map for Minecraft PIDs already asked to save & quit (avoid spamming WM_CLOSE during ~18 s save)
$cdFile = Join-Path $env:TEMP 'games-close-mc.txt'
$cdMap = @{}
if (Test-Path $cdFile) {
  foreach ($line in (Get-Content $cdFile -ErrorAction SilentlyContinue)) {
    if ($line -match '^(\d+)=(\d+)$') {
      $ts = [long]$Matches[2]
      if (($nowEpoch - $ts) -lt 40) { $cdMap[[int]$Matches[1]] = $ts }
    }
  }
}

$allWmi = @(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue)
$mcProcs = @()
$otherProcs = @()

foreach ($w in $allWmi) {
  $n = if ($w.Name) { $w.Name.ToLowerInvariant() } else { '' }
  if ($n -in 'javaw.exe','java.exe') {
    if ($w.CommandLine -and $w.CommandLine -match 'minecraft') {
      $p = Get-Process -Id $w.ProcessId -ErrorAction SilentlyContinue
      if ($p -and $p.MainWindowHandle -ne 0) { $mcProcs += $p }
    }
    continue
  }
  if ($n -in 'minecraft.windows.exe','robloxplayerbeta.exe','robloxplayer.exe') {
    $p = Get-Process -Id $w.ProcessId -ErrorAction SilentlyContinue
    if ($p) { $otherProcs += $p }
    continue
  }
  if (-not $w.ExecutablePath) { continue }
  $el = $w.ExecutablePath.ToLowerInvariant().Replace('/', '\')
  $matched = $false
  foreach ($m in $libMarkers) {
    $idx = $el.IndexOf($m)
    if ($idx -lt 0) { continue }
    $rest = $el.Substring($idx + $m.Length)
    $dir = ($rest -split '\\', 2)[0]
    if (-not $dir -or $skipDirs -contains $dir -or $dir.StartsWith('proton') -or $dir.StartsWith('steamlinuxruntime')) { break }
    if ($n -match $skipExeRe) { break }
    $matched = $true
    break
  }
  if ($matched) {
    $p = Get-Process -Id $w.ProcessId -ErrorAction SilentlyContinue
    if ($p -and $p.MainWindowHandle -ne 0) { $otherProcs += $p }
  }
}

$log += 'minecraft=' + $mcProcs.Count + ' other=' + $otherProcs.Count
$closedNew = 0

foreach ($p in $mcProcs) {
  if ($cdMap.ContainsKey($p.Id)) {
    $log += 'mc skip cooldown pid=' + $p.Id
    continue
  }
  $log += 'mc close pid=' + $p.Id + ' title=' + $p.MainWindowTitle
  if (-not $DryRun) {
    [void]$p.CloseMainWindow()
    $cdMap[$p.Id] = $nowEpoch
  }
  $closedNew++
}

if (-not $DryRun) {
  $cdLines = @($cdMap.GetEnumerator() | ForEach-Object { "$($_.Key)=$($_.Value)" })
  Set-Content -Path $cdFile -Value $cdLines -ErrorAction SilentlyContinue
}

foreach ($p in $otherProcs) {
  $log += 'game close pid=' + $p.Id + ' name=' + $p.ProcessName
  if (-not $DryRun) { [void]$p.CloseMainWindow() }
  $closedNew++
}

if (-not $DryRun -and $otherProcs.Count) {
  $waitSw = [Diagnostics.Stopwatch]::StartNew()
  $alive = @($otherProcs)
  while ($alive.Count -and $waitSw.ElapsedMilliseconds -lt 4000) {
    Start-Sleep -Milliseconds 250
    $alive = @($alive | Where-Object { $_.Refresh(); -not $_.HasExited })
  }
  foreach ($p in $alive) {
    $log += 'game force-stop pid=' + $p.Id + ' name=' + $p.ProcessName
    Stop-Process -Id $p.Id -Force -ErrorAction SilentlyContinue
  }
}

$log += 'closedNew=' + $closedNew + ' t=' + $sw.ElapsedMilliseconds
$log | Set-Content "$env:TEMP\games-close.log"

if (-not $DryRun -and $closedNew -gt 0) {
  $shell = New-Object -ComObject WScript.Shell
  [void]$shell.Popup('Уже поздно, пора спать! Настройка времени: «Пульт» → «YouTube на компе».', 8, 'Лимит игр', 64)
}
