# Open micAI in the browser. Reuse a server that is already answering.
# Start app.py only when nothing is serving http://127.0.0.1:7860/.
$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"

$root = Split-Path $PSScriptRoot -Parent
$url = "http://127.0.0.1:7860/"
$port = 7860
$python = Join-Path $root ".venv\Scripts\python.exe"
$logDir = Join-Path $root "logs"
$outLog = Join-Path $logDir "micai.log"
$errLog = Join-Path $logDir "micai.err.log"

function Show-MicAIError([string]$message) {
    Write-Host ""
    Write-Host $message -ForegroundColor Red
    Add-Type -AssemblyName System.Windows.Forms
    [System.Windows.Forms.MessageBox]::Show($message, "micAI") | Out-Null
}

function Test-MicAI {
    try {
        $req = [System.Net.HttpWebRequest]::Create($url)
        $req.Proxy = New-Object System.Net.WebProxy
        $req.Timeout = 4000
        $req.ReadWriteTimeout = 4000
        $req.AllowAutoRedirect = $true
        $resp = $req.GetResponse()
        try {
            $code = [int]$resp.StatusCode
        } finally {
            $resp.Close()
        }
        return ($code -ge 200 -and $code -lt 500)
    } catch {
        return $false
    }
}

function Test-PortListening {
    $netstat = & netstat.exe -ano -p tcp
    foreach ($line in $netstat) {
        if ($line -match "127\.0\.0\.1:$port\s+\S+\s+LISTENING\s+(\d+)") {
            return $true
        }
    }
    return $false
}

function Test-PortFree {
    $listener = $null
    try {
        $listener = New-Object System.Net.Sockets.TcpListener([System.Net.IPAddress]::Loopback, $port)
        $listener.Start()
        return $true
    } catch {
        return $false
    } finally {
        if ($null -ne $listener) {
            try { $listener.Stop() } catch { }
        }
    }
}

function Stop-MicAIProcesses {
    $killed = @{}
    $candidates = @(Get-CimInstance Win32_Process -Filter "Name = 'python.exe' OR Name = 'pythonw.exe'" |
        Where-Object {
            $_.CommandLine -and $_.CommandLine -like "*$root*app.py*"
        })
    foreach ($p in $candidates) {
        $procId = [int]$p.ProcessId
        if ($procId -gt 0 -and -not $killed.ContainsKey($procId)) {
            $killed[$procId] = $true
            & taskkill.exe /F /T /PID $procId 2>$null | Out-Null
        }
    }

    $netstat = & netstat.exe -ano -p tcp
    foreach ($line in $netstat) {
        if ($line -match "127\.0\.0\.1:$port\s+\S+\s+LISTENING\s+(\d+)") {
            $procId = [int]$Matches[1]
            if ($procId -le 0 -or $killed.ContainsKey($procId)) { continue }
            $owner = Get-CimInstance Win32_Process -Filter "ProcessId = $procId" -ErrorAction SilentlyContinue
            if ($owner -and $owner.Name -match "^python") {
                $killed[$procId] = $true
                & taskkill.exe /F /T /PID $procId 2>$null | Out-Null
            }
        }
    }
}

function Wait-FileWritable([string]$path) {
    for ($i = 0; $i -lt 40; $i++) {
        try {
            $stream = [System.IO.File]::Open($path, "OpenOrCreate", "ReadWrite", "None")
            $stream.Close()
            return $true
        } catch {
            Start-Sleep -Milliseconds 250
        }
    }
    return $false
}

function Open-MicAIBrowser {
    Start-Process $url
}

try {
    if (-not (Test-Path -LiteralPath $python)) {
        Show-MicAIError "micAI の実行環境が見つかりません。`n$python"
        exit 1
    }

    Write-Host "micAI を確認しています..."

    if (Test-MicAI) {
        Write-Host "起動済みです。ブラウザを開きます。"
        Open-MicAIBrowser
        exit 0
    }

    Write-Host "サーバーを起動しています。初回は数十秒かかることがあります。"
    New-Item -ItemType Directory -Force -Path $logDir | Out-Null
    Stop-MicAIProcesses

    $freed = $false
    for ($i = 0; $i -lt 30; $i++) {
        if (Test-PortFree) {
            $freed = $true
            break
        }
        Start-Sleep -Milliseconds 500
    }
    if (-not $freed) {
        Show-MicAIError "ポート $port を解放できませんでした。`nmicAI 以外のアプリが 7860 番を使っている可能性があります。"
        exit 1
    }

    if (-not (Wait-FileWritable $outLog) -or -not (Wait-FileWritable $errLog)) {
        Show-MicAIError "ログファイルを開けません。`n$errLog"
        exit 1
    }

    Set-Content -LiteralPath $outLog -Value "" -Encoding utf8
    Set-Content -LiteralPath $errLog -Value "" -Encoding utf8

    $proc = Start-Process -FilePath $python `
        -ArgumentList "app.py" `
        -WorkingDirectory $root `
        -WindowStyle Hidden `
        -RedirectStandardOutput $outLog `
        -RedirectStandardError $errLog `
        -PassThru

    $ready = $false
    $seenExit = $false
    $exitAt = 0
    for ($i = 0; $i -lt 180; $i++) {
        if (Test-MicAI) {
            $ready = $true
            break
        }
        if (-not $seenExit -and $proc.HasExited) {
            $seenExit = $true
            $exitAt = $i
        }
        # The venv launcher can exit after it spawns python.exe. Keep waiting
        # while something is still coming up on the port.
        if ($seenExit -and (($i - $exitAt) -ge 8) -and -not (Test-PortListening)) {
            break
        }
        if (($i % 5) -eq 0) {
            Write-Host ("起動中... {0}秒" -f $i)
        }
        Start-Sleep -Seconds 1
    }

    if (-not $ready) {
        $detail = ""
        if (Test-Path -LiteralPath $errLog) {
            $detail = Get-Content -LiteralPath $errLog -Raw -ErrorAction SilentlyContinue
            if ($detail -and $detail.Length -gt 700) {
                $detail = $detail.Substring($detail.Length - 700)
            }
        }
        $message = "micAI の起動に失敗しました。"
        if ($detail -and $detail.Trim().Length -gt 0) {
            $message += "`n`n" + $detail.Trim()
        } else {
            $message += "`n`nlogs\micai.err.log を確認してください。"
        }
        Show-MicAIError $message
        exit 1
    }

    Write-Host "ブラウザを開きます。"
    Open-MicAIBrowser
    exit 0
} catch {
    Show-MicAIError ("micAI の起動中にエラーが出ました。`n`n" + $_.Exception.Message)
    exit 1
}
