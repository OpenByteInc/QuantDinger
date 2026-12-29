param([ValidateSet('start','stop','update','backup','restore','diagnose','menu')][string]$Action = 'menu')

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$Root = (Resolve-Path (Join-Path $PSScriptRoot '../..')).Path
$State = Join-Path $HOME '.quantdinger/desktop'
$Project = 'quantdinger-desktop'
$Helper = 'python:3.12-slim-bookworm'
$Volumes = 'postgres_data','backend_data','backend_logs','celery_redis_data','kafka_data'
$ResearchVolumes = 'research_db','research_token','research_reader','research_writer'
$Ports = 'FRONTEND_PORT','MOBILE_PORT','BACKEND_PORT','DB_PORT','REDIS_BIND','KAFKA_PORT'
$Messages = @{}
$column = if (($env:QD_LAUNCHER_LANG -eq 'zh') -or (!$env:QD_LAUNCHER_LANG -and (Get-UICulture).Name -like 'zh*')) {2} else {1}
foreach ($line in Get-Content -LiteralPath "$PSScriptRoot/messages.tsv" -Encoding UTF8) {
    $fields = $line.Split([char]9)
    $Messages[$fields[0]] = $fields[$column]
}

function Show-Launcher {
    Add-Type -AssemblyName System.Windows.Forms
    Add-Type -AssemblyName System.Drawing
    [Windows.Forms.Application]::EnableVisualStyles()
    $window = New-Object Windows.Forms.Form
    $window.Text = 'QuantDinger'
    $window.StartPosition = 'CenterScreen'
    $window.FormBorderStyle = 'FixedDialog'
    $window.MaximizeBox = $false
    $window.ClientSize = New-Object Drawing.Size(396,272)
    $window.BackColor = [Drawing.Color]::White
    $window.Font = New-Object Drawing.Font('Segoe UI',11)
    $title = New-Object Windows.Forms.Label
    $title.Text = 'QuantDinger'
    $title.Font = New-Object Drawing.Font('Segoe UI',19,[Drawing.FontStyle]::Bold)
    $title.SetBounds(22,16,352,45)
    $window.Controls.Add($title)
    $labels = $Messages.actions.Split('|')
    foreach ($n in 0..5) {
        $item = New-Object Windows.Forms.Button
        $item.Text = $labels[$n]
        $item.Tag = @('start','update','stop','diagnose','backup','restore')[$n]
        $item.SetBounds((24 + 180 * ($n % 2)), (70 + 62 * [Math]::Floor($n / 2)),168,50)
        $item.FlatStyle = 'Flat'
        $item.FlatAppearance.BorderSize = 0
        $item.BackColor = [Drawing.ColorTranslator]::FromHtml('#EFF3FF')
        if ($n -eq 0) {
            $item.BackColor = [Drawing.ColorTranslator]::FromHtml('#284AFF')
            $item.ForeColor = [Drawing.Color]::White
            $window.AcceptButton = $item
        }
        $item.Add_Click({ $window.Tag = $this.Tag; $window.Close() })
        $window.Controls.Add($item)
    }
    [void]$window.ShowDialog()
    $choice = $window.Tag
    $window.Dispose()
    return $choice
}

function Invoke-Engine {
    & docker @args
    if ($LASTEXITCODE -ne 0) {throw $Messages.failed}
}

function Connect-Desktop {
    Write-Host $Messages.engine
    if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
        Start-Process 'https://www.docker.com/products/docker-desktop/'
        throw $Messages.install
    }
    if ($env:DOCKER_HOST -or (Invoke-Engine context show) -notin 'desktop-linux','default') {throw $Messages.local}
    $endpoint = Invoke-Engine context inspect --format '{{.Endpoints.docker.Host}}'
    if ($endpoint -notlike 'npipe://*') {throw $Messages.local}
    for ($i=0; $i -lt 60; $i++) {
        try { $os = & docker info --format '{{.OSType}}' 2>$null } catch { $os = $null }
        if ($os -and $LASTEXITCODE -eq 0) {
            if ($os -ne 'linux') {throw $Messages.local}
            Invoke-Engine compose version
            return
        }
        if ($i -eq 0) {
            foreach ($path in "$env:ProgramFiles\Docker\Docker\Docker Desktop.exe","$env:LOCALAPPDATA\Docker\Docker Desktop.exe") {
                if (Test-Path -LiteralPath $path) {Start-Process -FilePath $path -WindowStyle Hidden; break}
            }
        }
        Start-Sleep 2
    }
    throw $Messages.offline
}

function Invoke-Stack {
    param($Slot, [switch]$BaseOnly, [Parameter(ValueFromRemainingArguments=$true)]$Command)
    $dir = Join-Path $State $Slot
    $opts = @('compose','-p',$Project,'--env-file',"$dir/.env",'-f',"$dir/compose.yml",'-f',"$dir/storage.yml")
    if (!$BaseOnly) {$opts += @('-f',"$dir/images.yml")}
    Invoke-Engine @opts @Command
}

function Invoke-StateTask {
    param($Task,$Slot,[string[]]$Values=@())
    $opts = @('run','--rm','--network','none','--read-only','--security-opt','no-new-privileges',
        '--mount',"type=bind,source=$State,target=/state",
        '--mount',"type=bind,source=$Root/scripts/launcher/state.py,target=/kit/state.py,readonly",
        '--mount',"type=bind,source=$Root/scripts/bootstrap_env.py,target=/kit/bootstrap_env.py,readonly",
        '--mount',"type=bind,source=$Root/.env.example,target=/kit/.env.example,readonly",
        '--mount',"type=bind,source=$Root/docker-compose.ghcr.yml,target=/kit/docker-compose.ghcr.yml,readonly")
    if ($Task -in 'restore','backup','init') {
        foreach ($volume in ($Volumes + $ResearchVolumes)) {
            $spec = "type=volume,source=$($Slot)_$volume,target=/volumes/$volume"
            if ($Task -eq 'backup') {$spec += ',readonly'}
            $opts += @('--mount',$spec)
        }
    }
    Invoke-Engine @opts $Helper python -B /kit/state.py $Task $Slot @Values
}

function Test-FreePort([int]$Port) {
    $listener = [Net.Sockets.TcpListener]::new([Net.IPAddress]::Loopback,$Port)
    try { $listener.Start(); return $true } catch { return $false } finally { $listener.Stop() }
}

function Get-NewPorts {
    $picked = @()
    foreach ($default in 8888,8889,5000,5432,6379,29092) {
        $p = $default
        while ($p -in $picked -or !(Test-FreePort $p)) {
            if (++$p -gt $default+100) {throw "$($Messages.port) $default"}
        }
        if ($p -ne $default) {Write-Host "$($Messages.port) $default -> $p"}
        $picked += $p
    }
    return $picked
}

function Get-Setting($Slot,$Key) {
    $matchesFound = @(Get-Content -LiteralPath "$State/$Slot/.env" -Encoding UTF8 | Where-Object { $_ -cmatch "^$Key=" })
    if ($matchesFound.Count -ne 1) {throw $Messages.invalid}
    return $matchesFound[0].Split('=',2)[1].Trim().Trim('"').Trim("'")
}

function Get-WebPort($Slot, $Key = 'FRONTEND_PORT') {
    $web = Get-Setting $Slot $Key
    if ($web -notmatch '^[0-9]{4,5}$') {throw $Messages.invalid}
    return $web
}

function Test-Application($Port) {
    foreach ($route in '/health','/api/health') {
        try {
            $resp = Invoke-WebRequest -UseBasicParsing -Uri "http://127.0.0.1:$Port$route" -TimeoutSec 2 -MaximumRedirection 0
            if ($resp.StatusCode -ne 200) {return $false}
        } catch {return $false}
    }
    return $true
}

function Show-ServiceChecks($Slot, $Services, [switch]$Diagnose) {
    $legacy = $false
    if ($Diagnose) {
        foreach ($key in 'desktop','mobile') {
            $setting = if ($key -eq 'mobile') {'MOBILE_PORT'} else {'FRONTEND_PORT'}
            $port = Get-WebPort $Slot $setting
            $result = if (Test-Application $port) {$Messages.ready} else {$Messages.unavailable}
            Write-Host "$($Messages[$key]) ($port) - $result"
        }
        $rows = @(Invoke-Stack $Slot -Command @('ps','-a','--format','{{.Service}}|{{.State}}|{{.Health}}'))
    }
    foreach ($name in 'chart-stream','research-init','research-db','research-api','research-collector') {
        if ($name -notin $Services) {
            $legacy = $true
            Write-Host "$name - $($Messages.absent)"
            continue
        }
        # The one-shot initializer is expected to exit after creating credentials.
        if (!$Diagnose -or $name -eq 'research-init') {continue}
        $result = $Messages.inactive
        if ("$name|running|healthy" -in $rows) {
            $result = $Messages.ready
        } elseif ($rows -like "$name|running|*") {
            $result = $Messages.unavailable
            if ($name -eq 'research-collector') {
                $result = $Messages.running
            } elseif ($name -eq 'research-api') {
                # GET is rejected before authentication or a research job can run.
                $probe = "import http.client as h; c=h.HTTPConnection('127.0.0.1',8080,timeout=2); c.request('GET','/research/v1/context'); raise SystemExit(c.getresponse().status!=405)"
                try {
                    Invoke-Stack $Slot -Command @('exec','-T',$name,'python','-c',$probe) 2>$null | Out-Null
                    $result = $Messages.ready
                } catch { $result = $Messages.unavailable }
            }
        }
        Write-Host "$name - $result"
    }
    if ($legacy) {Write-Host $Messages.legacy -ForegroundColor Yellow}
}

function Get-Release {
    Write-Host $Messages.release
    $url = 'https://api.github.com/repos/OpenByteInc/QuantDinger/releases/latest'
    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
    $release = Invoke-RestMethod -Uri $url -TimeoutSec 20
    if ($release.tag_name -notmatch '^v?(\d+\.\d+\.\d+)$') {throw $Messages.invalid}
    Write-Host "$($Messages.stable) $($Matches[1])"
    return $Matches[1]
}

function New-Slot {return 'qd'+[guid]::NewGuid().ToString('N').Substring(0,16)}

function Lock-Images($Slot) {
    Write-Host $Messages.pull
    Invoke-Stack $Slot -BaseOnly -Command @('config','--lock-image-digests','-o',"$State/$Slot/images.yml")
    Invoke-Stack $Slot -Command @('config','--quiet')
    Invoke-Stack $Slot -Command @('pull')
}

function Start-Deployment($Slot) {
    $port = Get-WebPort $Slot
    $running = @(Invoke-Stack $Slot -Command @('ps','--status','running','--services'))
    if (!$running.Count) {
        foreach ($key in $Ports) {
            $check = [int]((Get-Setting $Slot $key).Split(':')[-1])
            if (!(Test-FreePort $check)) {throw "$($Messages.port) $check"}
        }
    }
    Write-Host $Messages.boot
    if ('frontend' -notin $running -or !(Test-Application $port)) {
        Invoke-Stack $Slot -Command @('up','-d','--pull','missing')
    }
    for ($i=0; $i -lt 60; $i++) {
        if (Test-Application $port) {
            $url = "http://localhost:$port/"
            Write-Host "$($Messages.ready) $url"
            if (Test-Path -LiteralPath "$State/$Slot/first-login") {
                if ((Read-Host $Messages.admin) -eq 'Y') {
                    Write-Host (Get-Setting $Slot 'ADMIN_PASSWORD')
                    Remove-Item -LiteralPath "$State/$Slot/first-login"
                }
            }
            Start-Process $url
            return
        }
        Start-Sleep 2
    }
    throw $Messages.timeout
}

function Invoke-Launcher {
    if ($Action -eq 'menu') {$Action = Show-Launcher}
    if (!$Action) {return}
    Connect-Desktop
    [void][IO.Directory]::CreateDirectory($State)
    Set-Location -LiteralPath $State
    foreach ($key in $Ports + @('POSTGRES_DATA_SOURCE','POSTGRES_PGDATA','POSTGRES_PASSWORD','IMAGE_TAG','BACKEND_TAG','FRONTEND_TAG','MOBILE_TAG','IMAGE_PREFIX','FRONTEND_HOST','MOBILE_HOST','BACKEND_IMAGE','FRONTEND_IMAGE','MOBILE_IMAGE','KAFKA_IMAGE','REDIS_IMAGE','POSTGRES_IMAGE','COMPOSE_FILE','COMPOSE_ENV_FILES')) {
        if ([Environment]::GetEnvironmentVariable($key)) {throw "$($Messages.wrong) $key"}
    }
    try {$lock = [IO.File]::Open("$State/lock",'OpenOrCreate','ReadWrite','None')} catch {throw $Messages.busy}
    try {
        Write-Host $Messages.config
        $slot = ''
        if (Test-Path -LiteralPath "$State/current") {
            $slot = [IO.File]::ReadAllText("$State/current").Trim()
            if ($slot -cnotmatch '^qd[a-f0-9]{16}$') {throw $Messages.invalid}
        }
        $owned = @(Invoke-Engine ps -a --format '{{.Names}}' --filter "label=com.docker.compose.project=$Project")
        $containers = @(Invoke-Engine ps -a --format '{{.Names}}' --filter 'name=^/quantdinger-' | Where-Object {$_ -notin $owned})
        if ($containers.Count -and !$slot -and $Action -in 'start','restore') {throw $Messages.conflict}
        if ($Action -eq 'diagnose') {
            if ($containers.Count) {Write-Host $Messages.conflict}
            Write-Host $Messages.diagnose
            Write-Host $State
            if (!$slot) {Write-Host $Messages.empty; return}
            $services = @(Invoke-Stack $slot -Command @('config','--services'))
            Invoke-Stack $slot -Command @('ps','-a','--format','table {{.Service}}\t{{.State}}\t{{.Health}}\t{{.Ports}}')
            Write-Host "$($Messages.version) $(Get-Setting $slot BACKEND_TAG)"
            Show-ServiceChecks $slot $services -Diagnose
            return
        }
        if (!$slot -and $Action -eq 'start') {
            if (Invoke-Engine ps -aq --filter "label=com.docker.compose.project=$Project") {throw $Messages.conflict}
            $version = Get-Release
            $slot = New-Slot
            Invoke-StateTask init $slot (@($version) + @(Get-NewPorts))
            Lock-Images $slot
            Invoke-StateTask activate $slot
        }
        if (!$slot -and $Action -ne 'restore') {throw $Messages.empty}
        if ($slot) {
            $services = @(Invoke-Stack $slot -Command @('config','--services'))
            if ($Action -notin @('stop','restore')) {
                $names = @($Volumes | ForEach-Object {"$($slot)_$_"})
                if (Select-String -LiteralPath (Join-Path $State "$slot/storage.yml") -Pattern '^  research_db:' -Quiet) {
                    $names += @($ResearchVolumes | ForEach-Object {"$($slot)_$_"})
                }
                Invoke-Engine volume inspect --format '{{.Name}}' @names | Out-Null
            }
        }
        if ($Action -eq 'start') {
            Show-ServiceChecks $slot $services
            Start-Deployment $slot
            return
        }
        if ($Action -eq 'update') {
            $old = Get-Setting $slot BACKEND_TAG
            Write-Host "$($Messages.version) $old"
            $version = Get-Release
            if ([version]$version -lt [version]$old) {throw $Messages.invalid}
            if ((Read-Host $Messages.update) -cne 'YES') {return}
        }
        if ($Action -eq 'restore') {
            $available = @(Get-ChildItem -LiteralPath "$State/backups" -Directory | Where-Object {
                $_.Name -cmatch '^\d{8}-\d{6}-[a-f0-9]{6}$' -and (Test-Path -LiteralPath "$($_.FullName)/complete.json")
            } | Sort-Object Name -Descending | Select-Object -ExpandProperty Name)
            if (!$available.Count) {throw $Messages.empty}
            $available | Write-Host
            $backup = Read-Host $Messages.restore
            if ($backup -cnotin $available) {throw $Messages.invalid}
        }
        if ((Read-Host $Messages.confirm) -cne 'YES') {Write-Host $Messages.cancel; return}
        if ($slot) {
            Invoke-Stack $slot -Command @('stop')
            if (Invoke-Stack $slot -Command @('ps','-q','--status','running')) {throw $Messages.failed}
            Write-Host $Messages.stopped
        }
        if ($Action -eq 'stop') {return}
        if ($Action -in 'update','backup') {
            $backup = (Get-Date -Format 'yyyyMMdd-HHmmss-')+[guid]::NewGuid().ToString('N').Substring(0,6)
            Write-Host "$($Messages.backup) $State/backups/$backup"
            Invoke-StateTask backup $slot @($backup)
            Write-Host $Messages.saved
            if ($Action -eq 'backup') {return}
        }
        $next = New-Slot
        Invoke-StateTask restore $next @($backup)
        if ($Action -eq 'update') {
            Invoke-StateTask prepare $next @($version)
            Lock-Images $next
        }
        Invoke-Stack $next -Command @('config','--quiet')
        if ($slot) {Invoke-Stack $slot -Command @('down')}
        Invoke-StateTask activate $next
        if ($Action -eq 'restore') {Write-Host $Messages.restored; return}
        Start-Deployment $next
    } finally {
        $lock.Dispose()
    }
}

try {Invoke-Launcher} catch {
    Write-Host $_.Exception.Message -ForegroundColor Red
    Write-Host "$($Messages.failed) $Root/docs/deployment/DESKTOP_LAUNCHER.md" -ForegroundColor Yellow
    exit 1
}
