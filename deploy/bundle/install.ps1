# CICT 一键部署（Windows + Docker Desktop，仅本机开发/演示）
#
# 生产环境仍使用同目录 install.sh，在 Ubuntu 24.04 上安装 Docker Engine。
# 本脚本不安装 Docker、不改系统服务，只要求本机已经装好 Docker Desktop（Linux 容器 / WSL2）。
#
# 本文件必须保存为 UTF-8（带 BOM）。Windows PowerShell 5.1 否则会把中文读错。
#
# 用法见 install.cmd，或在本目录执行:
#   powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1 -Help
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
Set-StrictMode -Version 2.0
if (Test-Path variable:PSNativeCommandUseErrorActionPreference) {
  $PSNativeCommandUseErrorActionPreference = $false
}

$script:Utf8 = New-Object System.Text.UTF8Encoding $false
$script:Report = $null
$script:LowMemoryProfile = $false
$script:NetstatCache = $null
$script:ReusedTarget = $false
$script:PreferredDenied = $false
$script:EnvPath = ''

function Add-ReportLine([string]$Line) {
  if (-not $script:Report) { return }
  try {
    [System.IO.File]::AppendAllText($script:Report, ($Line + "`r`n"), $script:Utf8)
  } catch {}
}

function Log([string]$Message) {
  $line = "[install] $Message"
  Write-Host $line
  Add-ReportLine $line
}

function Die([string]$Message) {
  Log "错误: $Message"
  exit 1
}

function Show-Usage {
  @(
    'CICT Windows 一键部署（Docker Desktop，仅本机开发/演示）'
    ''
    '双击 install.cmd'
    '  不带 JAR/zip 时只装 Docker 依赖环境（MariaDB/Redis/RabbitMQ/RustFS）。'
    '  若同目录只有一个 JAR 和一个前端 zip，会直接使用它们做完整部署。'
    ''
    '把后端 JAR 和前端 zip 拖到 install.cmd 上（完整部署）'
    ''
    '命令行（在 deploy\bundle 目录）:'
    '  install.cmd'
    '  install.cmd -AppJar D:\pkg\cict.jar -Frontend D:\pkg\dist.zip -Tag 2.1.2'
    '  install.cmd --app-jar D:\pkg\cict.jar --frontend D:\pkg\dist.zip --tag 2.1.2'
    ''
    '选项:'
    '  -AppJar PATH       后端 JAR。可不传：只装依赖环境，或沿用部署目录里的 app.jar'
    '  -Frontend PATH     前端 zip 或含 index.html 的目录。可不传'
    '  -Tag VERSION       镜像版本号，带 -AppJar 时必须；每次发后端换新值，例如 2.1.2'
    '  -TargetDir DIR     部署目录。默认 C:\cict-docker；写不了则用用户目录。'
    '                     成功过后会记住路径，下次不带本参数就沿用'
    '  -ComposeProfiles LIST  本机组件，逗号分隔：mariadb,rustfs,rabbitmq,app。'
    '                     写入 .env 的 COMPOSE_PROFILES。不传则沿用已有 .env，仍没有则四个全开。'
    '                     不含 app 时不要求 JAR 和前端'
    '  -ForceEnv          丢掉现有 .env，重新生成随机密码（旧数据卷里的密码不会变）'
    '  -LowMemory         强制把 MariaDB buffer pool 降到 1G、JVM 降到 -Xmx1536m'
    '                     Docker 可用内存不到 12GB 时会自动这样做'
    '  -RegistryMirror URL  镜像加速地址，可重复传入。Hub 拉不动时也会自动试公共加速器'
    '  -NoBrowser         完成后不打开浏览器'
    '  -Help              显示本说明'
    ''
    '幂等: 重跑会保留 .env 和 data 目录，只更新你新给的 JAR/前端并重新拉起容器。'
    '生产部署不要用本脚本，请在 Ubuntu 上使用 install.sh。'
  ) | ForEach-Object { Write-Host $_ }
}

function Read-ArgValue([object[]]$Arr, [int]$Index, [string]$Flag) {
  $next = $Index + 1
  if ($next -ge $Arr.Count) { Die "$Flag 缺少参数值" }
  $val = [string]$Arr[$next]
  if ($val.StartsWith('-') -and $val -notmatch '^[A-Za-z]:\\') { Die "$Flag 缺少参数值" }
  return $val
}

function Test-ValidTag([string]$Value) {
  return ($Value -match '^[A-Za-z0-9][A-Za-z0-9._-]*$')
}

function Test-UserInteractive {
  if (-not [Environment]::UserInteractive) { return $false }
  $cmdLine = [Environment]::GetCommandLineArgs() -join ' '
  if ($cmdLine -match '(?i)-NonInteractive') { return $false }
  return $true
}

function Get-StatePath {
  return (Join-Path $env:LOCALAPPDATA 'cict-docker\deploy.env')
}

$script:ActiveProfiles = @('mariadb', 'rustfs', 'rabbitmq', 'app')
$script:ProfilesExplicit = $false

function Test-Profile([string]$Name) {
  return @($script:ActiveProfiles) -contains $Name
}

function Resolve-Profiles([string]$Explicit, [string]$EnvFile) {
  $raw = ''
  if ($Explicit) {
    $raw = $Explicit
  } elseif ($EnvFile -and (Test-Path -LiteralPath $EnvFile)) {
    $raw = Get-EnvValue $EnvFile 'COMPOSE_PROFILES'
  }
  if (-not $raw) { $raw = 'mariadb,rustfs,rabbitmq,app' }
  $allowed = @('mariadb', 'rustfs', 'rabbitmq', 'app')
  $parts = New-Object 'System.Collections.Generic.List[string]'
  foreach ($item in $raw.Split(',')) {
    $name = $item.Trim()
    if (-not $name) { continue }
    if ($allowed -notcontains $name) {
      Die "未知组件: $name（可选 mariadb,rustfs,rabbitmq,app）"
    }
    if (-not $parts.Contains($name)) { [void]$parts.Add($name) }
  }
  if ($parts.Count -eq 0) { Die "COMPOSE_PROFILES 不能为空" }
  $script:ActiveProfiles = @($parts)
}

function Set-RustfsUpstream([string]$ConfPath, [string]$EnvFile) {
  if (-not (Test-Path -LiteralPath $ConfPath)) { return }
  $upstream = Get-EnvValue $EnvFile 'CICT_RUSTFS_UPSTREAM'
  if (-not $upstream) { $upstream = 'http://rustfs:9000' }
  if ($upstream -notmatch '^https?://\S+$') {
    Die "CICT_RUSTFS_UPSTREAM 必须以 http:// 或 https:// 开头: $upstream"
  }
  $text = [System.IO.File]::ReadAllText($ConfPath)
  $text = $text.Replace('__CICT_RUSTFS_UPSTREAM__', $upstream)
  $pattern = '(?m)^(\s*set\s+\$rustfs_s3\s+)\S+;'
  $text = [regex]::Replace($text, $pattern, { param($m) $m.Groups[1].Value + $upstream + ';' }, 1)
  Write-LfText $ConfPath $text
  Log "Nginx /pike/ 上游: $upstream"
}

function Get-EnvValue([string]$Path, [string]$Key) {
  if (-not (Test-Path -LiteralPath $Path)) { return '' }
  $pattern = '^' + [regex]::Escape($Key) + '=(.*)$'
  foreach ($line in [System.IO.File]::ReadAllLines($Path)) {
    if ($line -match $pattern) { return $Matches[1] }
  }
  return ''
}

function Write-LfLines([string]$Path, [string[]]$Lines) {
  $text = ((@($Lines) -join "`n") + "`n")
  [System.IO.File]::WriteAllText($Path, $text, $script:Utf8)
}

function Write-LfText([string]$Path, [string]$Text) {
  $Text = $Text -replace "`r`n", "`n" -replace "`r", "`n"
  if (-not $Text.EndsWith("`n")) { $Text += "`n" }
  $parent = Split-Path -Parent $Path
  if ($parent -and -not (Test-Path -LiteralPath $parent)) {
    New-Item -ItemType Directory -Path $parent -Force | Out-Null
  }
  [System.IO.File]::WriteAllText($Path, $Text, $script:Utf8)
}

function Update-EnvLine([string]$Path, [string]$Key, [string]$Value) {
  $lines = New-Object 'System.Collections.Generic.List[string]'
  $found = $false
  $pattern = '^' + [regex]::Escape($Key) + '='
  foreach ($line in [System.IO.File]::ReadAllLines($Path)) {
    if ($line -match $pattern) {
      [void]$lines.Add("$Key=$Value")
      $found = $true
    } else {
      [void]$lines.Add($line)
    }
  }
  if (-not $found) { [void]$lines.Add("$Key=$Value") }
  Write-LfLines $Path $lines.ToArray()
}

function Install-TextFile([string]$Source, [string]$Destination) {
  $text = [System.IO.File]::ReadAllText($Source)
  Write-LfText $Destination $text
}

function New-Hex([int]$NumBytes) {
  $buf = New-Object byte[] $NumBytes
  $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
  try { $rng.GetBytes($buf) } finally { $rng.Dispose() }
  return (([System.BitConverter]::ToString($buf)) -replace '-', '').ToLower()
}

function Expand-EnvLine([string]$Line, [string]$ImageTag) {
  if ($Line -notmatch '^[A-Za-z_][A-Za-z0-9_]*=') { return $Line }
  $expanded = [regex]::Replace($Line, '__RANDOM_HEX_(\d+)__', {
      param($m)
      New-Hex ([int]$m.Groups[1].Value)
    })
  $expanded = $expanded.Replace('__CICT_IMAGE_TAG__', $ImageTag)
  if ($script:LowMemoryProfile -and $expanded -match '^JAVA_TOOL_OPTIONS=') {
    $expanded = 'JAVA_TOOL_OPTIONS=-Xms512m -Xmx1536m'
  }
  return $expanded
}

function Get-TagFromJar([string]$Path) {
  $name = [System.IO.Path]::GetFileNameWithoutExtension($Path)
  $m = [regex]::Match($name, '(\d+\.\d+\.\d+(?:[._-][A-Za-z0-9]+)*)')
  if ($m.Success) { return $m.Groups[1].Value }
  return ''
}

function Find-Candidates([string]$Filter) {
  # 用 -NoEnumerate 把列表当成一个对象返回。直接 return @() 时，空列表会被管道拆掉，调用方会拿到 $null。
  $list = New-Object 'System.Collections.Generic.List[object]'
  if (Test-Path -LiteralPath $PSScriptRoot) {
    foreach ($file in @(Get-ChildItem -LiteralPath $PSScriptRoot -Filter $Filter -File -ErrorAction SilentlyContinue)) {
      if ($null -ne $file) { [void]$list.Add($file) }
    }
  }
  Write-Output -NoEnumerate $list
}

function Find-FrontendRoot([string]$Dir) {
  if (Test-Path -LiteralPath (Join-Path $Dir 'index.html')) { return $Dir }
  $dist = Join-Path $Dir 'dist'
  if (Test-Path -LiteralPath (Join-Path $dist 'index.html')) { return $dist }
  $found = @(Get-ChildItem -LiteralPath $Dir -Filter 'index.html' -Recurse -File -ErrorAction SilentlyContinue)
  if ($found.Count -eq 0) { return '' }
  $best = $found | Sort-Object { $_.FullName.Length } | Select-Object -First 1
  return [string]$best.DirectoryName
}

function Expand-Zip([string]$Zip, [string]$Dest) {
  if (Test-Path -LiteralPath $Dest) { Remove-Item -LiteralPath $Dest -Recurse -Force }
  New-Item -ItemType Directory -Path $Dest -Force | Out-Null
  $tar = Join-Path $env:SystemRoot 'System32\tar.exe'
  if (Test-Path -LiteralPath $tar) {
    $prev = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
      & $tar -xf $Zip -C $Dest
      if ($LASTEXITCODE -eq 0) { return }
      Log "tar 解压失败（退出码 $LASTEXITCODE），改用 Expand-Archive"
    } finally {
      $ErrorActionPreference = $prev
    }
    Remove-Item -LiteralPath $Dest -Recurse -Force
    New-Item -ItemType Directory -Path $Dest -Force | Out-Null
  }
  try {
    Expand-Archive -LiteralPath $Zip -DestinationPath $Dest -Force
  } catch {
    Die "解压前端 zip 失败: $($_.Exception.Message)"
  }
}

function Test-JarFile([string]$Path) {
  $fs = [System.IO.File]::Open($Path, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]::ReadWrite)
  try {
    $buf = New-Object byte[] 2
    $n = $fs.Read($buf, 0, 2)
    return ($n -eq 2 -and $buf[0] -eq 0x50 -and $buf[1] -eq 0x4B)
  } finally {
    $fs.Close()
  }
}

function Select-PathInteractive([string]$Title, [string]$Filter, [string]$Prompt) {
  try {
    Add-Type -AssemblyName System.Windows.Forms
    $dlg = New-Object System.Windows.Forms.OpenFileDialog
    $dlg.Title = $Title
    $dlg.Filter = $Filter
    $dlg.CheckFileExists = $true
    $dlg.Multiselect = $false
    if ($dlg.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) {
      return [string]$dlg.FileName
    }
    return ''
  } catch {
    Log "无法打开文件选择框，改为命令行输入"
    return (Read-Host $Prompt)
  }
}

function Read-TagInteractive {
  try {
    Add-Type -AssemblyName Microsoft.VisualBasic
    $value = [Microsoft.VisualBasic.Interaction]::InputBox('请输入本次版本号（唯一，例如 2.1.2）', 'CICT 部署')
    if ($value) { return $value.Trim() }
  } catch {}
  return (Read-Host '请输入版本号（例如 2.1.2）').Trim()
}

function Test-DirWritable([string]$Path) {
  try {
    if (Test-Path -LiteralPath $Path -PathType Leaf) { return $false }
    if (-not (Test-Path -LiteralPath $Path)) {
      New-Item -ItemType Directory -Path $Path -Force | Out-Null
    }
    $probe = Join-Path $Path ('.probe-' + [guid]::NewGuid().ToString('N'))
    [System.IO.File]::WriteAllText($probe, 'ok')
    Remove-Item -LiteralPath $probe -Force
    return $true
  } catch {
    return $false
  }
}

function Resolve-TargetDir([string]$Explicit) {
  $script:ReusedTarget = $false
  $script:PreferredDenied = $false
  if ($Explicit) { return [System.IO.Path]::GetFullPath($Explicit) }
  $state = Get-StatePath
  if (Test-Path -LiteralPath $state) {
    $last = Get-EnvValue $state 'TARGET_DIR'
    if ($last) {
      $hasCompose = Test-Path -LiteralPath (Join-Path $last 'docker-compose.yml')
      $hasEnv = Test-Path -LiteralPath (Join-Path $last '.env')
      if ($hasCompose -or $hasEnv) {
        $script:ReusedTarget = $true
        return [System.IO.Path]::GetFullPath($last)
      }
    }
  }
  $preferred = 'C:\cict-docker'
  if (Test-DirWritable $preferred) { return [System.IO.Path]::GetFullPath($preferred) }
  $script:PreferredDenied = $true
  $fallback = Join-Path $env:USERPROFILE 'cict-docker'
  if (-not (Test-DirWritable $fallback)) {
    Die "无法创建部署目录 $preferred 或 $fallback"
  }
  return [System.IO.Path]::GetFullPath($fallback)
}

function Invoke-Robocopy([string]$Source, [string]$Destination, [string[]]$Extra) {
  $exe = Join-Path $env:SystemRoot 'System32\robocopy.exe'
  if (-not (Test-Path -LiteralPath $exe)) { Die "找不到 robocopy.exe" }
  $prev = $ErrorActionPreference
  $ErrorActionPreference = 'Continue'
  $code = 16
  try {
    & $exe $Source $Destination @Extra > $null
    $code = $LASTEXITCODE
  } finally {
    $ErrorActionPreference = $prev
  }
  # robocopy 用 0–7 表示成功（含“有文件被复制”），8 及以上才是失败
  if ($code -ge 8) { Die "同步文件失败（robocopy $code）：$Source -> $Destination" }
}

function Grant-ContainerWrite([string]$Dir) {
  try {
    $acl = Get-Acl -LiteralPath $Dir
    $rights = [System.Security.AccessControl.FileSystemRights]'Modify'
    $inherit = [System.Security.AccessControl.InheritanceFlags]'ContainerInherit,ObjectInherit'
    $prop = [System.Security.AccessControl.PropagationFlags]::None
    $allow = [System.Security.AccessControl.AccessControlType]::Allow
    $user = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
    $acl.AddAccessRule((New-Object System.Security.AccessControl.FileSystemAccessRule($user, $rights, $inherit, $prop, $allow)))
    $users = New-Object System.Security.Principal.SecurityIdentifier('S-1-5-32-545')
    $acl.AddAccessRule((New-Object System.Security.AccessControl.FileSystemAccessRule($users, $rights, $inherit, $prop, $allow)))
    Set-Acl -LiteralPath $Dir -AclObject $acl
  } catch {
    Log "警告: 未能调整 $Dir 的 NTFS 权限: $($_.Exception.Message)。若容器报 Permission denied，请检查该目录是否可写"
  }
}

function Protect-EnvFile([string]$Path) {
  try {
    $acl = Get-Acl -LiteralPath $Path
    $acl.SetAccessRuleProtection($true, $false)
    $user = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
    $acl.SetAccessRule((New-Object System.Security.AccessControl.FileSystemAccessRule($user, 'Modify', 'Allow')))
    $admins = New-Object System.Security.Principal.SecurityIdentifier('S-1-5-32-544')
    $acl.AddAccessRule((New-Object System.Security.AccessControl.FileSystemAccessRule($admins, 'FullControl', 'Allow')))
    Set-Acl -LiteralPath $Path -AclObject $acl
  } catch {
    Log "警告: 未能收紧 .env 的访问权限: $($_.Exception.Message)"
  }
}

function Get-NetstatLines {
  if ($null -eq $script:NetstatCache) {
    $exe = Join-Path $env:SystemRoot 'System32\netstat.exe'
    $prev = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
      $script:NetstatCache = @(& $exe -ano -p tcp)
    } finally {
      $ErrorActionPreference = $prev
    }
  }
  Write-Output -NoEnumerate @($script:NetstatCache)
}

function Get-ListenPids([int]$Port) {
  $set = New-Object 'System.Collections.Generic.List[int]'
  foreach ($line in (Get-NetstatLines)) {
    $lineText = [string]$line
    if ($lineText -match '^\s*TCP\s+\S+:(\d+)\s+\S+\s+\S+\s+(\d+)\s*$') {
      if ([int]$Matches[1] -eq $Port) {
        $procId = [int]$Matches[2]
        if (-not $set.Contains($procId)) { [void]$set.Add($procId) }
      }
    }
  }
  Write-Output -NoEnumerate $set
}

function Test-DockerOwnedPid([int]$ProcessId) {
  if ($ProcessId -le 4) { return $false }
  try {
    $proc = Get-Process -Id $ProcessId -ErrorAction Stop
  } catch {
    return $false
  }
  if ($proc.ProcessName -match 'docker|wslrelay|vpnkit') { return $true }
  try {
    if ([string]$proc.Path -match '\\Docker\\') { return $true }
  } catch {}
  return $false
}

function Test-PortAvailable([int]$Port) {
  $pids = Get-ListenPids $Port
  if ($null -eq $pids -or $pids.Count -eq 0) { return $true }
  foreach ($procId in $pids) {
    if (-not (Test-DockerOwnedPid $procId)) { return $false }
  }
  return $true
}

function Get-PortOrDefault([string]$Path, [string]$Key, [int]$Default) {
  $value = Get-EnvValue $Path $Key
  $n = 0
  if ([int]::TryParse($value, [ref]$n) -and $n -gt 0 -and $n -lt 65536) { return $n }
  return $Default
}

function Ensure-Port([string]$Path, [string]$Key, [int]$Default, [int[]]$Fallbacks, [bool]$Fresh) {
  $current = Get-PortOrDefault $Path $Key $Default
  if (-not (Get-EnvValue $Path $Key)) { Update-EnvLine $Path $Key "$current" }
  if (Test-PortAvailable $current) { return $current }
  if (-not $Fresh) {
    Die "端口 $current（.env 的 $Key）已被其他程序占用。请修改 .env 或结束占用它的程序后重试"
  }
  foreach ($candidate in @($Fallbacks)) {
    if ($candidate -eq $current) { continue }
    if (Test-PortAvailable $candidate) {
      Update-EnvLine $Path $Key "$candidate"
      Log "$Key 的 $current 已被占用，改用 $candidate"
      return $candidate
    }
  }
  Die "端口 $current（$Key）已被占用，备选端口也不可用"
}

function Initialize-DockerPath {
  $prev = $ErrorActionPreference
  $ErrorActionPreference = 'SilentlyContinue'
  $cmd = Get-Command docker -ErrorAction SilentlyContinue
  $ErrorActionPreference = $prev
  if ($cmd) { return }
  $bins = New-Object 'System.Collections.Generic.List[string]'
  if ($env:ProgramFiles) {
    [void]$bins.Add((Join-Path $env:ProgramFiles 'Docker\Docker\resources\bin'))
  }
  $pf86 = ${env:ProgramFiles(x86)}
  if ($pf86) { [void]$bins.Add((Join-Path $pf86 'Docker\Docker\resources\bin')) }
  foreach ($bin in $bins) {
    if (Test-Path -LiteralPath (Join-Path $bin 'docker.exe')) {
      $env:PATH = "$bin;$env:PATH"
      return
    }
  }
  Die "未检测到 docker 命令。请先安装 Docker Desktop（https://docs.docker.com/desktop/setup/install/windows-install/），并使用 WSL 2 后端"
}

function Get-DockerOut([string[]]$DockerArgs) {
  $prev = $ErrorActionPreference
  $ErrorActionPreference = 'Continue'
  try {
    $out = & docker @DockerArgs 2>$null
    if ($LASTEXITCODE -ne 0) { return '' }
    return ([string]($out | Out-String)).Trim()
  } finally {
    $ErrorActionPreference = $prev
  }
}

function Start-DockerDesktop {
  $candidates = @(
    (Join-Path $env:ProgramFiles 'Docker\Docker\Docker Desktop.exe')
  )
  $pf86 = ${env:ProgramFiles(x86)}
  if ($pf86) { $candidates += (Join-Path $pf86 'Docker\Docker\Docker Desktop.exe') }
  $exe = $candidates | Where-Object { $_ -and (Test-Path -LiteralPath $_) } | Select-Object -First 1
  if (-not $exe) {
    Die "未安装 Docker Desktop。请先安装并启用 WSL 2：https://docs.docker.com/desktop/setup/install/windows-install/"
  }
  Log "正在启动 Docker Desktop ..."
  Start-Process -FilePath $exe | Out-Null
  $sw = [Diagnostics.Stopwatch]::StartNew()
  $nextLog = 0
  while ($sw.Elapsed.TotalSeconds -lt 180) {
    $ver = Get-DockerOut @('info', '--format', '{{.ServerVersion}}')
    if ($ver) {
      Log "Docker Desktop 已就绪（引擎 $ver）"
      return
    }
    if ($sw.Elapsed.TotalSeconds -ge $nextLog) {
      Log "等待 Docker Desktop 引擎就绪 ..."
      $nextLog = [int]$sw.Elapsed.TotalSeconds + 15
    }
    Start-Sleep -Seconds 3
  }
  Die "Docker Desktop 在 3 分钟内未就绪。请打开它，等到托盘图标显示 Running 后重跑本脚本"
}

function Assert-Compose {
  $prev = $ErrorActionPreference
  $ErrorActionPreference = 'Continue'
  try {
    & docker compose version > $null
    $ok = ($LASTEXITCODE -eq 0)
  } finally {
    $ErrorActionPreference = $prev
  }
  if (-not $ok) { Die "未找到 docker compose。请把 Docker Desktop 更新到当前版本后重试" }
}

function Invoke-ComposeChecked([string[]]$ComposeArgs, [string]$ErrorMessage) {
  $prev = $ErrorActionPreference
  $ErrorActionPreference = 'Continue'
  try {
    & docker compose @ComposeArgs
    if ($LASTEXITCODE -ne 0) { Die $ErrorMessage }
  } finally {
    $ErrorActionPreference = $prev
  }
}

function Try-Pull([string]$Image) {
  $prev = $ErrorActionPreference
  $ErrorActionPreference = 'Continue'
  try {
    & docker pull $Image
    return ($LASTEXITCODE -eq 0)
  } finally {
    $ErrorActionPreference = $prev
  }
}

function Test-LocalImage([string]$Image) {
  $prev = $ErrorActionPreference
  $ErrorActionPreference = 'Continue'
  try {
    & docker image inspect $Image > $null 2>&1
    return ($LASTEXITCODE -eq 0)
  } finally {
    $ErrorActionPreference = $prev
  }
}

function Test-RegistryLatency([string]$BaseUrl) {
  $url = $BaseUrl.TrimEnd('/') + '/v2/'
  $req = [System.Net.HttpWebRequest]::Create($url)
  $req.Method = 'GET'
  $req.Timeout = 6000
  $req.ReadWriteTimeout = 6000
  $req.AllowAutoRedirect = $true
  $sw = [Diagnostics.Stopwatch]::StartNew()
  $code = 0
  try {
    $resp = $req.GetResponse()
    $code = [int]$resp.StatusCode
    $resp.Close()
  } catch [System.Net.WebException] {
    $http = $_.Exception.Response
    if ($http -is [System.Net.HttpWebResponse]) {
      $code = [int]$http.StatusCode
      $http.Close()
    } else {
      return -1
    }
  } catch {
    return -1
  } finally {
    $sw.Stop()
  }
  if ($code -eq 200 -or $code -eq 401) { return [int]$sw.ElapsedMilliseconds }
  return -1
}

function Get-MirrorRef([string]$Mirror, [string]$Image) {
  $hostName = $Mirror.Trim() -replace '^https?://', ''
  $hostName = $hostName.TrimEnd('/')
  $name = $Image
  $tag = 'latest'
  $colon = $Image.LastIndexOf(':')
  if ($colon -gt 0 -and $Image.Substring($colon + 1) -notmatch '/') {
    $name = $Image.Substring(0, $colon)
    $tag = $Image.Substring($colon + 1)
  }
  if ($name -notmatch '/') { $name = "library/$name" }
  return "${hostName}/${name}:${tag}"
}

function Get-MirrorPlan($UserMirrors) {
  $hubMs = Test-RegistryLatency 'https://registry-1.docker.io'
  $hubOk = ($hubMs -ge 0)
  if ($hubOk) {
    Log "Docker Hub 探测可达（${hubMs}ms）"
  } else {
    Log "Docker Hub 探测不可达，将优先走镜像加速"
  }

  $candidates = New-Object 'System.Collections.Generic.List[string]'
  $userSpecified = ($UserMirrors -and @($UserMirrors).Count -gt 0)
  if ($userSpecified) {
    foreach ($m in @($UserMirrors)) { if ($m) { [void]$candidates.Add([string]$m) } }
  } else {
    foreach ($m in @('https://docker.1ms.run', 'https://docker.m.daocloud.io', 'https://docker.1panel.live', 'https://hub.rat.dev')) {
      [void]$candidates.Add($m)
    }
  }

  $ranked = New-Object 'System.Collections.Generic.List[object]'
  $fallback = New-Object 'System.Collections.Generic.List[string]'
  foreach ($c in $candidates) {
    $ms = Test-RegistryLatency $c
    if ($ms -ge 0) {
      [void]$ranked.Add([pscustomobject]@{ Url = $c; Ms = $ms })
    } else {
      Log "镜像源 $c 探测不可达"
      if ($userSpecified) { [void]$fallback.Add($c) }
    }
  }

  $ordered = New-Object 'System.Collections.Generic.List[string]'
  if ($ranked.Count -gt 0) {
    $bits = @()
    foreach ($row in @($ranked | Sort-Object Ms)) {
      [void]$ordered.Add([string]$row.Url)
      $bits += "$($row.Url)($($row.Ms)ms)"
    }
    Log ('镜像源测速: ' + ($bits -join ', '))
  }
  foreach ($c in $fallback) {
    if (-not $ordered.Contains($c)) { [void]$ordered.Add($c) }
  }
  Write-Output -NoEnumerate ([pscustomobject]@{ HubOk = [bool]$hubOk; Mirrors = $ordered })
}

function Add-UniqueImage($List, [string]$Image) {
  if ([string]::IsNullOrWhiteSpace($Image)) { return }
  if ($Image -match '\$\{') { return }
  if ($Image -eq 'scratch') { return }
  if (-not $List.Contains($Image)) { [void]$List.Add($Image) }
}

function Get-ImageList([string]$ComposePath, [string]$DockerfilePath) {
  $list = New-Object 'System.Collections.Generic.List[string]'
  if (Test-Path -LiteralPath $DockerfilePath) {
    foreach ($line in [System.IO.File]::ReadAllLines($DockerfilePath)) {
      if ($line -match '^\s*FROM\s+(\S+)') { Add-UniqueImage $list $Matches[1] }
    }
  }
  foreach ($line in [System.IO.File]::ReadAllLines($ComposePath)) {
    if ($line -match '^\s+image:\s*(\S+)\s*$') { Add-UniqueImage $list $Matches[1] }
  }
  Write-Output -NoEnumerate $list
}

function Pull-WithFallback([string]$Image, $MirrorHosts, [bool]$TryDirect) {
  Log "拉取 $Image ..."
  if ($TryDirect) {
    if (Try-Pull $Image) { return }
    Log "直连拉取 $Image 失败，改试镜像加速"
  }
  foreach ($m in @($MirrorHosts)) {
    if (-not $m) { continue }
    $ref = Get-MirrorRef $m $Image
    Log "从 $ref 拉取 ..."
    if (Try-Pull $ref) {
      $prev = $ErrorActionPreference
      $ErrorActionPreference = 'Continue'
      & docker tag $ref $Image
      $tagged = ($LASTEXITCODE -eq 0)
      if ($tagged) { & docker rmi $ref > $null 2>&1 }
      $ErrorActionPreference = $prev
      if (-not $tagged) { Die "无法把 $ref 标记为 $Image" }
      Log "已标记为 $Image"
      return
    }
  }
  if (Test-LocalImage $Image) {
    Log "警告: 拉取 $Image 失败，继续使用本机已有镜像"
    return
  }
  Die "拉取 $Image 失败。可重跑本脚本（已下载的层会保留），或用 -RegistryMirror 指定可用加速器"
}

function Get-Sha256Hex([byte[]]$Bytes) {
  $sha = [System.Security.Cryptography.SHA256]::Create()
  try {
    $hash = $sha.ComputeHash($Bytes)
  } finally {
    $sha.Dispose()
  }
  return (([System.BitConverter]::ToString($hash)) -replace '-', '').ToLower()
}

function Get-HmacBytes([byte[]]$Key, [string]$Data) {
  $hmac = New-Object System.Security.Cryptography.HMACSHA256
  try {
    $hmac.Key = $Key
    return $hmac.ComputeHash([System.Text.Encoding]::UTF8.GetBytes($Data))
  } finally {
    $hmac.Dispose()
  }
}

function Add-RequestHeader($Request, [string]$Name, [string]$Value) {
  try {
    [void]$Request.Headers.Add($Name, $Value)
  } catch {
    # .NET Framework 把 Authorization 当成受限头，公开 API 加不进去
    $flags = [System.Reflection.BindingFlags]'NonPublic,Instance,InvokeMethod'
    [void]$Request.Headers.GetType().InvokeMember('ChangeInternal', $flags, $null, $Request.Headers, @($Name, $Value))
  }
}

function Invoke-S3CreateBucket([string]$Url, [string]$AccessKey, [string]$SecretKey) {
  $uri = [Uri]$Url
  $now = [DateTime]::UtcNow
  $amzDate = $now.ToString('yyyyMMddTHHmmssZ')
  $dateStamp = $now.ToString('yyyyMMdd')
  $payloadHash = Get-Sha256Hex ([byte[]]@())
  $canonicalUri = $uri.AbsolutePath
  if ([string]::IsNullOrEmpty($canonicalUri)) { $canonicalUri = '/' }
  $defaultPort = (($uri.Scheme -eq 'https') -and ($uri.Port -eq 443)) -or (($uri.Scheme -eq 'http') -and ($uri.Port -eq 80))
  $hostHeader = $uri.Host
  if (-not $defaultPort) { $hostHeader = '{0}:{1}' -f $uri.Host, $uri.Port }
  $canonicalHeaders = "host:${hostHeader}`nx-amz-content-sha256:${payloadHash}`nx-amz-date:${amzDate}`n"
  $signedHeaders = 'host;x-amz-content-sha256;x-amz-date'
  $canonicalRequest = "PUT`n${canonicalUri}`n`n${canonicalHeaders}`n${signedHeaders}`n${payloadHash}"
  $creqHash = Get-Sha256Hex ([System.Text.Encoding]::UTF8.GetBytes($canonicalRequest))
  $scope = "$dateStamp/us-east-1/s3/aws4_request"
  $stringToSign = "AWS4-HMAC-SHA256`n${amzDate}`n${scope}`n${creqHash}"
  $kDate = Get-HmacBytes ([System.Text.Encoding]::UTF8.GetBytes("AWS4$SecretKey")) $dateStamp
  $kRegion = Get-HmacBytes $kDate 'us-east-1'
  $kService = Get-HmacBytes $kRegion 's3'
  $kSigning = Get-HmacBytes $kService 'aws4_request'
  $signature = (([System.BitConverter]::ToString((Get-HmacBytes $kSigning $stringToSign))) -replace '-', '').ToLower()
  $auth = "AWS4-HMAC-SHA256 Credential=$AccessKey/$scope, SignedHeaders=$signedHeaders, Signature=$signature"

  $req = [System.Net.HttpWebRequest]::Create($Url)
  $req.Method = 'PUT'
  $req.ContentLength = 0
  $req.AllowAutoRedirect = $false
  $req.Timeout = 15000
  Add-RequestHeader $req 'x-amz-date' $amzDate
  Add-RequestHeader $req 'x-amz-content-sha256' $payloadHash
  Add-RequestHeader $req 'Authorization' $auth
  try {
    $resp = $req.GetResponse()
    try { return [int]$resp.StatusCode } finally { $resp.Close() }
  } catch [System.Net.WebException] {
    $http = $_.Exception.Response
    if ($http -is [System.Net.HttpWebResponse]) {
      try { return [int]$http.StatusCode } finally { $http.Close() }
    }
    return 0
  }
}

function Get-Inspect([string]$Name, [string]$Format) {
  $prev = $ErrorActionPreference
  $ErrorActionPreference = 'Continue'
  try {
    $out = & docker inspect -f $Format $Name 2>$null
    if ($LASTEXITCODE -ne 0) { return '' }
    return ([string]($out | Out-String)).Trim()
  } finally {
    $ErrorActionPreference = $prev
  }
}

function Test-AppPort {
  $prev = $ErrorActionPreference
  $ErrorActionPreference = 'Continue'
  try {
    & docker exec cict-app bash -c 'exec 3<>/dev/tcp/127.0.0.1/9090' 2>$null
    return ($LASTEXITCODE -eq 0)
  } finally {
    $ErrorActionPreference = $prev
  }
}

function Write-UnreadyLogs([string[]]$Names) {
  foreach ($name in $Names) {
    $state = Get-Inspect $name '{{.State.Status}}'
    if (-not $state) { $state = 'missing' }
    $health = Get-Inspect $name '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}'
    $ok = ($state -eq 'running' -and ($health -eq '' -or $health -eq 'none' -or $health -eq 'healthy'))
    if ($ok) { continue }
    Log "===== $name（状态: $state，健康: $health）最近 30 行 ====="
    $prev = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
      & docker logs --tail 30 $name 2>&1 | ForEach-Object { Log ([string]$_) }
    } finally {
      $ErrorActionPreference = $prev
    }
  }
}

function Format-HttpUrl([string]$HostName, [int]$Port) {
  if ($Port -eq 80) { return "http://${HostName}/" }
  return "http://${HostName}:${Port}/"
}

function Get-LanIPv4 {
  try {
    $ips = @(Get-NetIPAddress -AddressFamily IPv4 -ErrorAction Stop | Where-Object {
        $_.IPAddress -notlike '127.*' -and $_.IPAddress -notlike '169.254*'
      })
  } catch {
    return ''
  }
  if ($ips.Count -eq 0) { return '' }
  $picked = $ips | Sort-Object InterfaceMetric | Select-Object -First 1
  return [string]$picked.IPAddress
}

function Set-LowMemoryCnf([string]$Path) {
  $text = [System.IO.File]::ReadAllText($Path)
  $updated = $text.Replace('innodb_buffer_pool_size = 4G', 'innodb_buffer_pool_size = 1G')
  if ($updated -eq $text) {
    Log "警告: 未在 server.cnf 中找到 innodb_buffer_pool_size = 4G，低内存机器请手工调小"
    return
  }
  Write-LfText $Path $updated
  Log "已将 MariaDB innodb_buffer_pool_size 调整为 1G"
}

# ===== 参数 =====
$rawArgs = @($args)
$AppJar = ''
$Frontend = ''
$Tag = ''
$TargetDirArg = ''
$ForceEnv = $false
$ComposeProfiles = ''
$LowMemory = $false
$NoBrowser = $false
$RegistryMirror = New-Object 'System.Collections.Generic.List[string]'
$Dropped = New-Object 'System.Collections.Generic.List[string]'

$i = 0
while ($i -lt $rawArgs.Count) {
  $a = [string]$rawArgs[$i]
  if ([string]::IsNullOrWhiteSpace($a)) { $i++; continue }
  if ($a -in @('-h', '--help', '-Help')) {
    Show-Usage
    exit 0
  } elseif ($a -eq '--online' -or $a -eq '--skip-engine' -or $a -eq '-SkipEngine') {
    $i++
  } elseif ($a -eq '--console-only' -or $a -eq '--gui') {
    Die "Windows 脚本不安装 Linux 运维控制台。部署完成后用浏览器打开脚本打印的地址"
  } elseif ($a -eq '--docker-apt-mirror') {
    Die "Docker Desktop 不使用 apt 源。需要加速时用 -RegistryMirror，或在 Docker Desktop 的 Docker Engine 设置里配置"
  } elseif ($a -in @('-AppJar', '--app-jar', '-app-jar')) {
    $AppJar = Read-ArgValue $rawArgs $i $a
    $i += 2
  } elseif ($a -in @('-Frontend', '--frontend', '-frontend')) {
    $Frontend = Read-ArgValue $rawArgs $i $a
    $i += 2
  } elseif ($a -in @('-Tag', '--tag', '-tag')) {
    $Tag = Read-ArgValue $rawArgs $i $a
    $i += 2
  } elseif ($a -in @('-TargetDir', '--target-dir', '-target-dir')) {
    $TargetDirArg = Read-ArgValue $rawArgs $i $a
    $i += 2
  } elseif ($a -in @('-RegistryMirror', '--registry-mirror', '-registry-mirror')) {
    [void]$RegistryMirror.Add((Read-ArgValue $rawArgs $i $a))
    $i += 2
  } elseif ($a -in @('-ComposeProfiles', '--profiles', '--compose-profiles')) {
    $ComposeProfiles = Read-ArgValue $rawArgs $i $a
    $script:ProfilesExplicit = $true
    $i += 2
  } elseif ($a -in @('-ForceEnv', '--force-env')) {
    $ForceEnv = $true
    $i++
  } elseif ($a -in @('-LowMemory', '--low-memory')) {
    $LowMemory = $true
    $i++
  } elseif ($a -in @('-NoBrowser', '--no-browser')) {
    $NoBrowser = $true
    $i++
  } elseif ($a.StartsWith('-')) {
    Die "未知参数: $a（执行 -Help 查看用法）"
  } else {
    [void]$Dropped.Add($a)
    $i++
  }
}

foreach ($item in $Dropped) {
  if ($item -like '*.jar') {
    if ($AppJar) { Die "只能指定一个 JAR: $AppJar 与 $item" }
    $AppJar = $item
  } elseif ($item -like '*.zip' -or (Test-Path -LiteralPath $item -PathType Container)) {
    if ($Frontend) { Die "只能指定一个前端产物: $Frontend 与 $item" }
    $Frontend = $item
  } else {
    Die "无法识别: $item 。JAR 使用 .jar，前端使用 .zip 或目录"
  }
}

if ($env:OS -ne 'Windows_NT') {
  Die "此脚本仅用于 Windows 上的 Docker Desktop。Linux 请使用同目录 install.sh --online"
}

try {
  [Console]::OutputEncoding = [System.Text.Encoding]::UTF8
  $OutputEncoding = [System.Text.Encoding]::UTF8
} catch {}
try {
  [System.Net.ServicePointManager]::SecurityProtocol = [System.Net.ServicePointManager]::SecurityProtocol -bor [System.Net.SecurityProtocolType]::Tls12
} catch {}
[System.Net.ServicePointManager]::Expect100Continue = $false
$env:DOCKER_CLI_HINTS = 'false'

# ===== 0. 路径与产物 =====
$SourceRoot = [System.IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..'))
foreach ($rel in @(
    'docker-compose.yml', '.env.example', 'cict\Dockerfile', 'cict\application.properties',
    'nginx\nginx.conf', 'nginx\conf.d\cict.conf', 'mariadb\server.cnf'
  )) {
  if (-not (Test-Path -LiteralPath (Join-Path $SourceRoot $rel))) {
    Die "部署文件不完整，缺少 $rel 。请在仓库的 deploy\bundle 目录里运行本脚本"
  }
}

$TargetDir = Resolve-TargetDir $TargetDirArg
if ($TargetDir.TrimEnd('\').Equals($SourceRoot.TrimEnd('\'), [System.StringComparison]::OrdinalIgnoreCase)) {
  Die "部署目录不能是仓库的 deploy 目录。请用 -TargetDir 指定其他路径（默认 C:\cict-docker）"
}
try {
  New-Item -ItemType Directory -Path $TargetDir -Force | Out-Null
} catch {
  Die "无法创建部署目录 ${TargetDir}: $($_.Exception.Message)"
}
$script:Report = Join-Path $TargetDir 'install-report.txt'
Add-ReportLine ''
Add-ReportLine ('======== ' + (Get-Date -Format 'yyyy-MM-dd HH:mm:ss zzz') + ' ========')

if ($script:ReusedTarget) {
  Log "沿用上次部署路径 $TargetDir"
} else {
  Log "部署目录: $TargetDir"
}
if ($script:PreferredDenied) {
  Log "C:\cict-docker 不可写，已改用 $TargetDir"
}

$existingJar = Test-Path -LiteralPath (Join-Path $TargetDir 'cict\app.jar')
$existingHtml = Test-Path -LiteralPath (Join-Path $TargetDir 'nginx\html\index.html')
Resolve-Profiles $ComposeProfiles (Join-Path $TargetDir '.env')
$DeployApp = Test-Profile 'app'
Log ("本机组件: " + ($script:ActiveProfiles -join ','))
if (-not $DeployApp) {
  if ($AppJar -or $Frontend) { Log "本机不含 app，不部署后端和前端" }
  $AppJar = ''
  $Frontend = ''
}

if ($DeployApp -and -not $AppJar) {
  $jars = Find-Candidates '*.jar'
  if ($jars.Count -eq 1) {
    $AppJar = $jars[0].FullName
    Log "使用同目录 JAR: $AppJar"
  } elseif ($jars.Count -gt 1) {
    Log "同目录有多个 JAR，本次不自动选用；需要后端时请用 -AppJar 指定"
  }
}
if ($AppJar) {
  $AppJar = [System.IO.Path]::GetFullPath($AppJar)
  if (-not (Test-Path -LiteralPath $AppJar -PathType Leaf)) { Die "JAR 文件不存在: $AppJar" }
  if (-not (Test-JarFile $AppJar)) { Die "文件不是 JAR: $AppJar" }
}

if ($DeployApp -and -not $Frontend) {
  $zips = Find-Candidates '*.zip'
  if ($zips.Count -eq 1) {
    $Frontend = $zips[0].FullName
    Log "使用同目录前端包: $Frontend"
  } elseif ($zips.Count -gt 1) {
    Log "同目录有多个 zip，本次不自动选用；需要前端时请用 -Frontend 指定"
  }
}
if ($Frontend) {
  $Frontend = [System.IO.Path]::GetFullPath($Frontend)
  if (-not (Test-Path -LiteralPath $Frontend)) { Die "前端产物不存在: $Frontend" }
}

if (-not $DeployApp) {
  if (-not (Test-ValidTag $Tag)) {
    $Tag = Get-EnvValue (Join-Path $TargetDir '.env') 'CICT_IMAGE_TAG'
    if ($Tag -like '*__*') { $Tag = '' }
  }
  if (-not (Test-ValidTag $Tag)) { $Tag = 'unused' }
  Log "未部署后端，版本标签 $Tag 只写入 .env"
} elseif ($AppJar) {
  if (-not $Tag) { $Tag = Get-TagFromJar $AppJar }
  if (-not $Tag -and (Test-UserInteractive)) { $Tag = Read-TagInteractive }
  if (-not (Test-ValidTag $Tag)) {
    Die "需要合法版本号 -Tag（例如 2.1.2）。未能从文件名识别: $([System.IO.Path]::GetFileName($AppJar))"
  }
} else {
  $Tag = Get-EnvValue (Join-Path $TargetDir '.env') 'CICT_IMAGE_TAG'
  if ($Tag -like '*__*') { $Tag = '' }
  if (-not (Test-ValidTag $Tag)) {
    $Tag = 'pending'
    Log "未提供后端 JAR，CICT_IMAGE_TAG 暂用 pending；补 JAR 时请带 -AppJar -Tag 重跑"
  } else {
    Log "未提供新 JAR，沿用版本 $Tag"
  }
}

if (-not $DeployApp) {
  Log "后端与前端: 本机未启用"
} else {
  if ($AppJar) {
    Log "后端 JAR: $AppJar"
  } elseif ($existingJar) {
    Log "后端 JAR: 沿用 $TargetDir\cict\app.jar"
  } else {
    Log "后端 JAR: 无（本次只装依赖环境）"
  }
  if ($Frontend) {
    Log "前端: $Frontend"
  } elseif ($existingHtml) {
    Log "前端: 沿用 $TargetDir\nginx\html"
  } else {
    Log "前端: 无（可稍后用 -Frontend 补）"
  }
}
Log "版本标签: $Tag"

$item = Get-Item -LiteralPath $TargetDir
if ($item.PSDrive -and $null -ne $item.PSDrive.Free -and $item.PSDrive.Free -lt 30GB) {
  Log ("警告: 磁盘可用空间约 {0:N1} GB，低于建议值 30GB" -f ($item.PSDrive.Free / 1GB))
}

# ===== 1. Docker Desktop =====
Initialize-DockerPath
$engine = Get-DockerOut @('info', '--format', '{{.ServerVersion}}')
if ($engine) {
  Log "Docker Desktop 已就绪（引擎 $engine）"
} else {
  Start-DockerDesktop
}
$osType = Get-DockerOut @('info', '--format', '{{.OSType}}')
if (-not $osType) { Die "无法确认 Docker 引擎类型。请确认 Docker Desktop 已经完全启动" }
if ($osType.ToLowerInvariant() -ne 'linux') {
  Die "Docker Desktop 当前不是 Linux 容器模式（现在是 $osType）。请在托盘图标上选择 Switch to Linux containers 后重试"
}
Assert-Compose

$memText = Get-DockerOut @('info', '--format', '{{.MemTotal}}')
$memBytes = [int64]0
[void][int64]::TryParse($memText, [ref]$memBytes)
if ($LowMemory) {
  $script:LowMemoryProfile = $true
  Log "按 -LowMemory 使用低内存配置（MariaDB buffer pool 1G，JVM -Xmx1536m）"
} elseif ($memBytes -gt 0 -and $memBytes -lt 12GB) {
  $script:LowMemoryProfile = $true
  Log ("Docker 可用内存 {0:N1} GB，低于 12GB，使用低内存配置（MariaDB buffer pool 1G，JVM -Xmx1536m）" -f ($memBytes / 1GB))
} elseif ($memBytes -gt 0) {
  Log ("Docker 可用内存 {0:N1} GB，使用标准内存配置" -f ($memBytes / 1GB))
}

# ===== 2. 同步项目文件 =====
foreach ($rel in @(
    'cict', 'nginx\conf.d', 'nginx\html', 'mariadb',
    'data\mariadb', 'data\redis', 'data\rabbitmq', 'data\rustfs',
    'logs\cict', 'logs\nginx', 'logs\rustfs'
  )) {
  New-Item -ItemType Directory -Path (Join-Path $TargetDir $rel) -Force | Out-Null
}
foreach ($rel in @('data', 'logs')) {
  Grant-ContainerWrite (Join-Path $TargetDir $rel)
}

Log "同步项目文件到 $TargetDir ..."
Install-TextFile (Join-Path $SourceRoot 'docker-compose.yml') (Join-Path $TargetDir 'docker-compose.yml')
Install-TextFile (Join-Path $SourceRoot '.env.example') (Join-Path $TargetDir '.env.example')
Install-TextFile (Join-Path $SourceRoot 'cict\Dockerfile') (Join-Path $TargetDir 'cict\Dockerfile')
Install-TextFile (Join-Path $SourceRoot 'cict\application.properties') (Join-Path $TargetDir 'cict\application.properties')
Install-TextFile (Join-Path $SourceRoot 'nginx\nginx.conf') (Join-Path $TargetDir 'nginx\nginx.conf')
Install-TextFile (Join-Path $SourceRoot 'nginx\conf.d\cict.conf') (Join-Path $TargetDir 'nginx\conf.d\cict.conf')
Install-TextFile (Join-Path $SourceRoot 'mariadb\server.cnf') (Join-Path $TargetDir 'mariadb\server.cnf')
if ($script:LowMemoryProfile -and (Test-Profile 'mariadb')) {
  Set-LowMemoryCnf (Join-Path $TargetDir 'mariadb\server.cnf')
}

$initSrc = Join-Path $SourceRoot 'db\init'
if (Test-Path -LiteralPath $initSrc) {
  $initDst = Join-Path $TargetDir 'db\init'
  New-Item -ItemType Directory -Path $initDst -Force | Out-Null
  Invoke-Robocopy $initSrc $initDst @('/E', '/R:1', '/W:1', '/NFL', '/NDL', '/NJH', '/NJS', '/nc', '/ns', '/np')
}

if ($AppJar) {
  $jarDst = Join-Path $TargetDir 'cict\app.jar'
  $jarTmp = Join-Path $TargetDir 'cict\app.jar.new'
  try {
    [System.IO.File]::Copy($AppJar, $jarTmp, $true)
    if (Test-Path -LiteralPath $jarDst) { Remove-Item -LiteralPath $jarDst -Force }
    [System.IO.File]::Move($jarTmp, $jarDst)
  } catch {
    Die "复制 JAR 失败: $($_.Exception.Message)"
  }
  Log "已更新 cict\app.jar"
}

$tempFrontend = ''
if ($Frontend) {
  try {
    $frontendRoot = ''
    if ((Get-Item -LiteralPath $Frontend).PSIsContainer) {
      $frontendRoot = Find-FrontendRoot $Frontend
    } elseif ($Frontend -like '*.zip') {
      $tempFrontend = Join-Path ([System.IO.Path]::GetTempPath()) ('cict-fe-' + [guid]::NewGuid().ToString('N'))
      Expand-Zip $Frontend $tempFrontend
      $frontendRoot = Find-FrontendRoot $tempFrontend
    } else {
      Die "前端产物需要是 zip 或目录: $Frontend"
    }
    if (-not $frontendRoot) { Die "前端产物中找不到 index.html: $Frontend" }
    $htmlDir = Join-Path $TargetDir 'nginx\html'
    New-Item -ItemType Directory -Path $htmlDir -Force | Out-Null
    # /MIR 只清目录内容，不删除 html 目录本身，避免运行中的绑定挂载指向已删除目录
    Invoke-Robocopy $frontendRoot $htmlDir @('/MIR', '/R:1', '/W:1', '/NFL', '/NDL', '/NJH', '/NJS', '/nc', '/ns', '/np')
    if (-not (Test-Path -LiteralPath (Join-Path $htmlDir 'index.html'))) {
      Die "前端目录缺少 index.html"
    }
    Log "已更新 nginx\html"
  } finally {
    if ($tempFrontend -and (Test-Path -LiteralPath $tempFrontend)) {
      Remove-Item -LiteralPath $tempFrontend -Recurse -Force -ErrorAction SilentlyContinue
    }
  }
}

# ===== 3. .env =====
$examplePath = Join-Path $SourceRoot '.env.example'
$script:EnvPath = Join-Path $TargetDir '.env'
$fresh = (-not (Test-Path -LiteralPath $script:EnvPath)) -or $ForceEnv
if ($fresh) {
  if ($ForceEnv -and (Test-Path -LiteralPath $script:EnvPath)) {
    Log "按 -ForceEnv 重新生成 .env。已有数据卷里仍是旧密码，数据库会登不上去，除非这是一次空库重来"
  } else {
    Log "生成随机密码并写入 .env"
  }
  $lines = New-Object 'System.Collections.Generic.List[string]'
  foreach ($line in [System.IO.File]::ReadAllLines($examplePath)) {
    if ($line -match '^COMPOSE_PROFILES=') {
      $line = 'COMPOSE_PROFILES=' + ($script:ActiveProfiles -join ',')
    }
    [void]$lines.Add((Expand-EnvLine $line $Tag))
  }
  Write-LfLines $script:EnvPath $lines.ToArray()
  Log "密码只写在 $($script:EnvPath) ，请自行备份。安装报告里不包含密码"
} else {
  if ($DeployApp) {
    Log "保留现有 .env，同步镜像版本为 $Tag"
    Update-EnvLine $script:EnvPath 'CICT_IMAGE_TAG' $Tag
  } else {
    Log "保留现有 .env（本机不含 app，不改镜像版本标签）"
  }
  if ($script:ProfilesExplicit) {
    Update-EnvLine $script:EnvPath 'COMPOSE_PROFILES' ($script:ActiveProfiles -join ',')
    Log ("已按 -ComposeProfiles 写入 COMPOSE_PROFILES=" + ($script:ActiveProfiles -join ','))
  }
  $have = @{}
  foreach ($line in [System.IO.File]::ReadAllLines($script:EnvPath)) {
    if ($line -match '^([A-Za-z_][A-Za-z0-9_]*)=') { $have[$Matches[1]] = $true }
  }
  $extra = New-Object 'System.Collections.Generic.List[string]'
  foreach ($line in [System.IO.File]::ReadAllLines($examplePath)) {
    if ($line -match '^([A-Za-z_][A-Za-z0-9_]*)=') {
      $key = $Matches[1]
      if (-not $have.ContainsKey($key)) {
        [void]$extra.Add((Expand-EnvLine $line $Tag))
        Log "已补齐 .env 缺失变量: $key"
      }
    }
  }
  if ($extra.Count -gt 0) {
    $all = New-Object 'System.Collections.Generic.List[string]'
    foreach ($line in [System.IO.File]::ReadAllLines($script:EnvPath)) { [void]$all.Add($line) }
    foreach ($line in $extra) { [void]$all.Add($line) }
    Write-LfLines $script:EnvPath $all.ToArray()
  }
}

if ($script:LowMemoryProfile) {
  $jvm = Get-EnvValue $script:EnvPath 'JAVA_TOOL_OPTIONS'
  if ($jvm -eq '-Xms1g -Xmx4g') {
    Update-EnvLine $script:EnvPath 'JAVA_TOOL_OPTIONS' '-Xms512m -Xmx1536m'
    Log "已将 JAVA_TOOL_OPTIONS 调整为 -Xms512m -Xmx1536m"
  } elseif ($jvm -match 'Xmx4g|Xmx4096|Xmx4G') {
    Log "警告: 内存偏紧，但保留已有 JAVA_TOOL_OPTIONS=$jvm 。若后端被杀掉，请把堆改小后重跑"
  }
}

$nginxPort = Ensure-Port $script:EnvPath 'NGINX_PORT' 80 @(8080, 8888, 9080) $fresh
$cictPort = Ensure-Port $script:EnvPath 'CICT_PORT' 9090 @(19090, 29090) $fresh
$mariaPort = Ensure-Port $script:EnvPath 'MARIADB_PORT' 3306 @(13306, 23306) $fresh
$rustfsPort = Ensure-Port $script:EnvPath 'RUSTFS_PORT' 9000 @(19000, 29000) $fresh
$rustfsConsole = Ensure-Port $script:EnvPath 'RUSTFS_CONSOLE_PORT' 9001 @(19001, 29001) $fresh
$rabbitPort = Ensure-Port $script:EnvPath 'RABBITMQ_MGMT_PORT' 15672 @(25672, 35672) $fresh

$s3Public = Get-EnvValue $script:EnvPath 'CICT_PUBLIC_S3_ENDPOINT'
if ($s3Public) {
  Log "保留已填写的 CICT_PUBLIC_S3_ENDPOINT"
} elseif ($fresh -and $DeployApp -and (Test-Profile 'rustfs')) {
  $origin = if ($nginxPort -eq 80) { 'http://127.0.0.1' } else { "http://127.0.0.1:$nginxPort" }
  Update-EnvLine $script:EnvPath 'CICT_PUBLIC_S3_ENDPOINT' $origin
  Log "浏览器直传地址设为 $origin（经 nginx 的 /pike/ 转发）。若改用局域网 IP 打开页面，请把 CICT_PUBLIC_S3_ENDPOINT 改成同一个地址"
}
Protect-EnvFile $script:EnvPath
Set-RustfsUpstream (Join-Path $TargetDir 'nginx\conf.d\cict.conf') $script:EnvPath

# ===== 4. 拉镜像、构建、启动 =====
$plan = Get-MirrorPlan $RegistryMirror
$backendImage = "cict/backend:$Tag"
$haveBackend = $false
if (-not $DeployApp) {
  $haveBackend = $false
} elseif ($AppJar) {
  $haveBackend = $true
} elseif ((Test-Path -LiteralPath (Join-Path $TargetDir 'cict\app.jar')) -and (Test-LocalImage $backendImage)) {
  $haveBackend = $true
} elseif (Test-Path -LiteralPath (Join-Path $TargetDir 'cict\app.jar')) {
  Log "有 app.jar 但无镜像 $backendImage，本次只拉起依赖服务；补后端请带 -AppJar -Tag 重跑"
} else {
  Log "未提供后端 JAR，本次不启动后端和 Nginx"
}
$images = @(Get-ImageList (Join-Path $TargetDir 'docker-compose.yml') (Join-Path $TargetDir 'cict\Dockerfile') | Where-Object {
  $img = [string]$_
  if ($img -like 'cict/backend*') { return $false }
  if ($img -like 'mariadb:*') { return (Test-Profile 'mariadb') }
  if ($img -like 'rabbitmq:*') { return (Test-Profile 'rabbitmq') }
  if ($img -like 'rustfs/*' -or $img -like 'rustfs:*') { return (Test-Profile 'rustfs') }
  if ($img -like 'redis:*') { return $DeployApp }
  if ($img -like 'nginx:*' -or $img -like 'eclipse-temurin:*') { return ($DeployApp -and $haveBackend) }
  return $true
})
$names = New-Object 'System.Collections.Generic.List[string]'
$healthNames = New-Object 'System.Collections.Generic.List[string]'
if (Test-Profile 'mariadb') { [void]$names.Add('cict-mariadb'); [void]$healthNames.Add('cict-mariadb') }
if (Test-Profile 'rabbitmq') { [void]$names.Add('cict-rabbitmq'); [void]$healthNames.Add('cict-rabbitmq') }
if (Test-Profile 'rustfs') { [void]$names.Add('cict-rustfs') }
if ($DeployApp) { [void]$names.Add('cict-redis'); [void]$healthNames.Add('cict-redis') }
if ($DeployApp -and $haveBackend) { [void]$names.Add('cict-app'); [void]$names.Add('cict-nginx') }

Push-Location -LiteralPath $TargetDir
try {
  Invoke-ComposeChecked @('config', '--quiet') 'Compose 配置校验失败，请查看上方输出'
  # 只装环境时不必拉后端基础镜像；有 JAR 时再拉全部（含 Dockerfile 的 FROM）
  foreach ($img in $images) {
    if (-not $AppJar -and $img -notmatch '^(mariadb|redis|rabbitmq|nginx|rustfs/)') { continue }
    if ($img -like 'cict/backend:*') { continue }
    Pull-WithFallback $img $plan.Mirrors ([bool]$plan.HubOk)
  }
  if ($DeployApp -and $haveBackend) {
    Invoke-ComposeChecked @('run', '--rm', '--no-deps', 'nginx', 'nginx', '-t') 'Nginx 配置语法检查失败'
  }
  if ($AppJar) {
    $baseFrom = ''
    foreach ($line in [System.IO.File]::ReadAllLines((Join-Path $TargetDir 'cict\Dockerfile'))) {
      if ($line -match '^\s*FROM\s+(\S+)') { $baseFrom = $Matches[1]; break }
    }
    if ($baseFrom) { Pull-WithFallback $baseFrom $plan.Mirrors ([bool]$plan.HubOk) }
    Log "构建后端镜像 $backendImage ..."
    Invoke-ComposeChecked @('build', 'cict') '后端镜像构建失败，请查看上方输出'
  } elseif ($haveBackend) {
    Log "未更换 JAR，沿用镜像 $backendImage"
  }

  $start = New-Object 'System.Collections.Generic.List[string]'
  if (Test-Profile 'mariadb') { [void]$start.Add('mariadb') }
  if (Test-Profile 'rabbitmq') { [void]$start.Add('rabbitmq') }
  if (Test-Profile 'rustfs') { [void]$start.Add('rustfs') }
  if ($DeployApp) { [void]$start.Add('redis') }
  if ($DeployApp -and $haveBackend) { [void]$start.Add('cict'); [void]$start.Add('nginx') }
  Log ("启动本机服务: " + ($start -join ' '))
  Invoke-ComposeChecked (@('up', '-d') + $start.ToArray()) 'docker compose up 失败。常见原因是端口被占用，或 Docker Desktop 内存不够'
  if ($DeployApp -and $haveBackend) {
    Invoke-ComposeChecked @('up', '-d', '--force-recreate', 'nginx') '重建 nginx 失败'
  }

  Log "等待服务就绪（最多 5 分钟）..."
  $ready = $false
  $failFast = ''
  for ($n = 1; $n -le 60 -and -not $ready -and -not $failFast; $n++) {
    $ok = $true
    foreach ($name in $names) {
      $state = Get-Inspect $name '{{.State.Status}}'
      if (-not $state) { $state = 'missing' }
      if ($state -ne 'running') { $ok = $false }
      if ($state -eq 'restarting') {
        $rc = 0
        [void][int]::TryParse((Get-Inspect $name '{{.RestartCount}}'), [ref]$rc)
        if ($rc -ge 3) { $failFast = "$name（已重启 $rc 次）" }
      }
    }
    if ($failFast) { break }
    foreach ($name in $healthNames) {
      $health = Get-Inspect $name '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}'
      if ($health -ne 'healthy') { $ok = $false }
    }
    if ($DeployApp -and $haveBackend -and $ok -and -not (Test-AppPort)) { $ok = $false }
    if ($ok) { $ready = $true; break }
    if ($n % 3 -eq 0) { Log "仍在等待服务就绪（已等待 $($n * 5) 秒）..." }
    Start-Sleep -Seconds 5
  }

  $prev = $ErrorActionPreference
  $ErrorActionPreference = 'Continue'
  & docker compose ps
  $ErrorActionPreference = $prev

  if ($failFast) {
    Write-UnreadyLogs $names.ToArray()
    Die "服务处于重启循环: $failFast ，详见上方日志"
  }
  if (-not $ready) {
    Write-UnreadyLogs $names.ToArray()
    Die "部分服务未在 5 分钟内就绪，详见上方日志"
  }

  if (Test-Profile 'mariadb') {
    $sql = 'mariadb -uroot -p"$MARIADB_ROOT_PASSWORD" -N -B -e "SELECT COUNT(*) FROM information_schema.tables WHERE table_schema=DATABASE()" cict'
    $prev = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    $rawCount = & docker compose exec -T mariadb sh -c $sql 2>$null
    $ErrorActionPreference = $prev
    # 查询失败时原生命令没有标准输出，$rawCount 为 $null。不能对它调用 Trim，否则安装在服务已就绪后退出。
    $tableCount = ''
    if ($null -ne $rawCount) {
      $lastLine = @($rawCount) | Where-Object { $_ -is [string] -and $_.Trim() -ne '' } | Select-Object -Last 1
      if ($lastLine) { $tableCount = $lastLine.Trim() }
    }
    if ($tableCount -eq '0') {
      Log "提示: cict 库当前是空的。应用第一次成功启动时会用 Liquibase 建表。若一直报某张表不存在，优先看 cict-app 日志，不要对 data\mariadb 做手工改权限"
    }
  }

  if (Test-Profile 'rabbitmq') {
    Log "配置 RabbitMQ 管理账号 ..."
    $rabbitSh = 'rabbitmqctl set_user_tags "$RABBITMQ_DEFAULT_USER" && if ! rabbitmqctl list_users --silent | awk "{print \$1}" | grep -qx cict_admin; then rabbitmqctl add_user cict_admin "$RABBITMQ_ADMIN_PASSWORD"; fi && rabbitmqctl set_user_tags cict_admin administrator && rabbitmqctl set_permissions -p / cict_admin ".*" ".*" ".*"'
    $adminOk = $false
    for ($n = 1; $n -le 6; $n++) {
      $prev = $ErrorActionPreference
      $ErrorActionPreference = 'Continue'
      & docker compose exec -T rabbitmq sh -c $rabbitSh
      $adminOk = ($LASTEXITCODE -eq 0)
      $ErrorActionPreference = $prev
      if ($adminOk) { break }
      Start-Sleep -Seconds 10
    }
    if ($adminOk) {
      Log "RabbitMQ 管理账号 cict_admin 已就绪"
    } else {
      Log "警告: RabbitMQ 管理账号没能创建完成。服务起来后可按部署指南在 rabbitmq 容器里手工执行"
    }
  }

  if (Test-Profile 'rustfs') {
    Log "创建 RustFS 存储桶 pike ..."
    $ak = Get-EnvValue $script:EnvPath 'RUSTFS_ACCESS_KEY'
    $sk = Get-EnvValue $script:EnvPath 'RUSTFS_SECRET_KEY'
    $bucketCode = 0
    for ($n = 1; $n -le 12; $n++) {
      try {
        $bucketCode = Invoke-S3CreateBucket "http://127.0.0.1:${rustfsPort}/pike" $ak $sk
      } catch {
        $bucketCode = 0
      }
      if ($bucketCode -eq 200 -or $bucketCode -eq 409) { break }
      Start-Sleep -Seconds 5
    }
    if ($bucketCode -eq 200) {
      Log "已创建 RustFS 存储桶 pike"
    } elseif ($bucketCode -eq 409) {
      Log "RustFS 存储桶 pike 已存在，跳过"
    } else {
      Log "警告: 创建 pike 桶返回 HTTP $bucketCode 。可打开 http://127.0.0.1:${rustfsConsole} ，用 .env 里的 RUSTFS_ACCESS_KEY / RUSTFS_SECRET_KEY 登录后手工创建"
    }
  }
} finally {
  Pop-Location
}

# ===== 5. 记录并输出 =====
$statePath = Get-StatePath
$stateDir = Split-Path -Parent $statePath
New-Item -ItemType Directory -Path $stateDir -Force | Out-Null
Write-LfLines $statePath @(
  '# CICT Docker Desktop 部署记录（install.ps1 自动维护，下次不带 -TargetDir 时沿用 TARGET_DIR）'
  "TARGET_DIR=$TargetDir"
  'LAST_MODE=docker-desktop'
  "LAST_BUNDLE_TAG=$Tag"
  ('LAST_INSTALL_AT=' + (Get-Date -Format 'yyyy-MM-dd HH:mm:ss zzz'))
)
Log "已记录部署路径到 $statePath"

$localUrl = Format-HttpUrl '127.0.0.1' $nginxPort
$lan = Get-LanIPv4
$lanText = '未检测到局域网 IPv4'
if ($lan) { $lanText = Format-HttpUrl $lan $nginxPort }

$title = if ($DeployApp -and $haveBackend) { 'CICT 安装完成（Docker Desktop）' } else { '依赖环境已就绪（Docker Desktop）' }
$banner = @(
  ''
  ("==================== {0} ====================" -f $title)
  ("本机组件      : " + ($script:ActiveProfiles -join ','))
)
if ($DeployApp -and $haveBackend) {
  $banner += @(
    "本机访问      : $localUrl"
    "局域网访问    : $lanText"
    "后端 API      : http://127.0.0.1:${cictPort}"
    "后端镜像      : $backendImage"
  )
} elseif ($DeployApp) {
  $banner += @(
    '本次未启动后端和 Nginx（未提供 JAR，或没有可用的后端镜像）。'
    '下一步补应用包（会保留本次 .env 与 data）:'
    '  install.cmd -AppJar D:\pkg\cict.jar -Frontend D:\pkg\dist.zip -Tag 2.1.2'
  )
}
if (Test-Profile 'mariadb') {
  $banner += "数据库        : 127.0.0.1:${mariaPort}    账号密码见 .env 的 MARIADB_USER / MARIADB_PASSWORD"
}
if (Test-Profile 'rustfs') {
  $banner += "RustFS 控制台 : http://127.0.0.1:${rustfsConsole}"
}
if (Test-Profile 'rabbitmq') {
  $banner += "RabbitMQ 管理 : http://127.0.0.1:${rabbitPort}    账号 cict_admin，密码见 .env 的 RABBITMQ_ADMIN_PASSWORD"
}
$banner += @(
  "密码文件      : $($script:EnvPath)"
  "部署目录      : $TargetDir"
  "安装报告      : $($script:Report)"
  ''
  '这是本机开发/演示部署。数据落在 Docker Desktop 的 WSL2 磁盘里，不要拿它当生产环境。'
  '生产环境请在 Ubuntu 上使用 install.sh。'
  '跨机时把提供服务那台机器的库账号和 RustFS 密钥原样抄到应用机。已填写的 CICT_PUBLIC_S3_ENDPOINT 不会被覆盖成 127.0.0.1。'
  '用局域网 IP 打开页面时，把 .env 的 CICT_PUBLIC_S3_ENDPOINT 改成同一个地址，浏览器上传才签得过。'
  ''
  '常用命令（先 cd 到部署目录）:'
  '  docker compose ps'
  ''
  '升级: 把新的 JAR / 前端 zip 放到 install.cmd 旁边再运行一次，或带 -AppJar -Frontend -Tag 重跑。'
  '换本机组件用 -ComposeProfiles。已有 .env 和 data 会保留。'
  '======================================================================'
)
Write-Host ($banner -join "`r`n")
foreach ($line in $banner) { Add-ReportLine $line }
Log '安装完成。'

if ($DeployApp -and $haveBackend -and -not $NoBrowser) {
  try { Start-Process $localUrl } catch { Log "未能打开浏览器，请手动访问 $localUrl" }
}
exit 0
