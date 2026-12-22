# gpu_fan_host.ps1 - feeds the NVIDIA GPU temperature to the ESP32 fan controller.
# Modeled on the Linux v100_fan_host.py (15 s moving average, gentle ramps, hot bypass).
# No Python needed: Windows PowerShell 5.1 + .NET System.IO.Ports.
# Every 2 s: read GPU temp with nvidia-smi, smooth it, send "T <n>" to the ESP32.
# If nvidia-smi fails, nothing is sent, so the ESP32 goes to 100% after 15 s.
# The ESP32 is found by probing COM ports with "S" and looking for "id=ESP32_FAN".
$ErrorActionPreference = 'Continue'
$Here      = Split-Path -Parent $MyInvocation.MyCommand.Path
$LogFile   = Join-Path $Here 'fan_host.log'
$CurveFile = Join-Path $Here 'curve.json'
$Interval  = 2.0
$Baud      = 115200
$AvgWindow = 15.0
$RampUpPerS   = 3.0
$RampDownPerS = 1.5
$HotBypass = 75
$THard = 80
$DMin = 20; $DMax = 100
$DefaultPoints = @(@(40,25), @(55,50), @(65,75), @(75,100))
$LogEvery = 10.0
# Optional: part of the GPU name to follow (e.g. 'V100' or '3060').
# Empty = the only GPU, or the hottest GPU if there are several.
$GpuName   = $env:FAN_GPU_NAME

# single instance
$mutex = New-Object System.Threading.Mutex($false, 'Global\ESP32FanHost')
if (-not $mutex.WaitOne(0)) { exit 0 }

function Write-Log([string]$msg) {
    try {
        if ((Test-Path $LogFile) -and ((Get-Item $LogFile).Length -gt 512KB)) {
            $old = "$LogFile.1"
            if (Test-Path $old) { Remove-Item $old -Force }
            Move-Item $LogFile $old -Force
        }
        Add-Content -Path $LogFile -Value ("{0} {1}" -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $msg)
    } catch {}
}

function Get-NvidiaSmi {
    $c = Get-Command nvidia-smi.exe -ErrorAction SilentlyContinue
    if ($c) { return $c.Source }
    foreach ($p in @("$env:ProgramFiles\NVIDIA Corporation\NVSMI\nvidia-smi.exe", "$env:windir\System32\nvidia-smi.exe")) {
        if (Test-Path $p) { return $p }
    }
    return 'nvidia-smi.exe'
}
$Nvsmi = Get-NvidiaSmi

function Read-GpuTemp {
    try {
        $out = & $Nvsmi --query-gpu=name,temperature.gpu --format=csv,noheader,nounits 2>$null
        if ($LASTEXITCODE -ne 0 -or -not $out) { return $null }
        $rows = @($out | Where-Object { $_ -match ',' })
        $best = $null
        foreach ($line in $rows) {
            $parts = $line -split ','
            $name = $parts[0].Trim(); $t = $parts[-1].Trim()
            $tv = 0.0
            if (-not [double]::TryParse($t, [ref]$tv)) { continue }
            if ($GpuName -and $name -like "*$GpuName*") { return [int][math]::Round($tv) }
            if (-not $GpuName -and $rows.Count -eq 1) { return [int][math]::Round($tv) }
            if ($best -eq $null -or [int][math]::Round($tv) -gt $best) { $best = [int][math]::Round($tv) }
        }
        return $best
    } catch { return $null }
}

function Load-Curve {
    try {
        $j = Get-Content $CurveFile -Raw | ConvertFrom-Json
        $pts = @()
        foreach ($p in $j.points) {
            $t = [int][math]::Round([double]$p[0]); $d = [int][math]::Round([double]$p[1])
            if ($d -lt $DMin) { $d = $DMin }; if ($d -gt $DMax) { $d = $DMax }
            if ($t -ge $THard) { $d = $DMax }
            $pts += ,@($t, $d)
        }
        if ($pts.Count -eq 0) { throw 'empty' }
        $pts = @($pts | Sort-Object { $_[0] })
        $uniq = [ordered]@{}
        foreach ($p in $pts) { $uniq[[string]$p[0]] = $p[1] }
        $res = @(); foreach ($k in $uniq.Keys) { $res += ,@([int]$k, [int]$uniq[$k]) }
        $hasHard = $false; foreach ($p in $res) { if ($p[0] -ge $THard) { $hasHard = $true } }
        if (-not $hasHard) { $res += ,@($THard, $DMax) }
        return ,$res
    } catch {
        $res = @(); foreach ($p in $DefaultPoints) { $res += ,@($p[0], $p[1]) }
        return ,$res
    }
}
function Curve-Line($pts) { 'C ' + (($pts | ForEach-Object { "$($_[0]):$($_[1])" }) -join ',') }
function Curve-Duty($pts, [double]$t) {
    if ($t -ge $THard) { return $DMax }
    if ($t -le $pts[0][0]) { return [int]$pts[0][1] }
    if ($t -ge $pts[-1][0]) { return [int]$pts[-1][1] }
    for ($i = 1; $i -lt $pts.Count; $i++) {
        $t0 = $pts[$i-1][0]; $d0 = $pts[$i-1][1]; $t1 = $pts[$i][0]; $d1 = $pts[$i][1]
        if ($t -le $t1) { return [int][math]::Floor($d0 + ($t - $t0) * ($d1 - $d0) / ($t1 - $t0) + 0.5) }
    }
    return [int]$pts[-1][1]
}
function Temp-ForDuty($pts, [double]$duty, [double]$near) {
    $best = $null; $ba = 0; $bb = 0
    for ($t = 0; $t -le $THard; $t++) {
        $a = [math]::Abs((Curve-Duty $pts $t) - $duty); $b = [math]::Abs($t - $near)
        if ($best -eq $null -or $a -lt $ba -or ($a -eq $ba -and $b -lt $bb)) { $best = $t; $ba = $a; $bb = $b }
    }
    return $best
}

# smoothing state
$script:hist = New-Object System.Collections.ArrayList
$script:sduty = $null
$script:slast = $null
function Reset-Smooth {
    # Board goes to 100% on fail-safe; come back from there and ramp down.
    $script:hist.Clear(); $script:sduty = [double]$DMax; $script:slast = $null
}
function Step-Smooth($pts, [int]$raw, [double]$now) {
    for ($i = $script:hist.Count - 1; $i -ge 0; $i--) { if ($script:hist[$i].T -le ($now - $AvgWindow)) { $script:hist.RemoveAt($i) } }
    [void]$script:hist.Add([pscustomobject]@{ T = $now; V = $raw })
    $avg = ($script:hist | Measure-Object -Property V -Average).Average
    $dt = 2.0; if ($script:slast -ne $null) { $dt = [math]::Max(0.1, [math]::Min(5.0, $now - $script:slast)) }
    $script:slast = $now
    if ($raw -ge $HotBypass) {
        $want = Curve-Duty $pts $raw
        $script:sduty = [double]$want
        return @{ send = $raw; avg = $avg; want = $want }
    }
    $want = Curve-Duty $pts ([int][math]::Round($avg))
    if ($script:sduty -eq $null) { $script:sduty = [double]$want }
    elseif ($want -gt $script:sduty) { $script:sduty = [math]::Min([double]$want, $script:sduty + $RampUpPerS * $dt) }
    else { $script:sduty = [math]::Max([double]$want, $script:sduty - $RampDownPerS * $dt) }
    $send = Temp-ForDuty $pts $script:sduty $avg
    return @{ send = $send; avg = $avg; want = $want }
}

function Get-CandidatePorts {
    $ports = @([System.IO.Ports.SerialPort]::GetPortNames() | Where-Object { $_ -ne 'COM1' })
    $usb = @(); $other = @()
    $pnp = @()
    try { $pnp = @(Get-CimInstance Win32_PnPEntity -Filter "Name LIKE '%(COM%'" -ErrorAction SilentlyContinue) } catch {}
    foreach ($p in $ports) {
        $dev = $pnp | Where-Object { $_.Name -match "\($p\)" } | Select-Object -First 1
        if ($dev -and $dev.PNPDeviceID -match 'VID_1A86|VID_10C4|VID_0403') { $usb += $p } else { $other += $p }
    }
    return @($usb + $other)
}

function Open-Board {
    foreach ($p in (Get-CandidatePorts)) {
        $sp = $null
        try {
            $sp = New-Object System.IO.Ports.SerialPort $p, $Baud, 'None', 8, 'One'
            $sp.DtrEnable = $false; $sp.RtsEnable = $false
            $sp.ReadTimeout = 300; $sp.WriteTimeout = 1000
            $sp.Open()
            # Opening pulses the auto-reset circuit; give MicroPython time to boot main.py
            Start-Sleep -Milliseconds 3000
            $sp.DiscardInBuffer()
            $sp.Write("S`n")
            $deadline = (Get-Date).AddSeconds(2.5)
            $rx = ''
            while ((Get-Date) -lt $deadline) {
                try { $rx += $sp.ReadExisting() } catch {}
                if ($rx -match 'id=ESP32_FAN') { break }
                Start-Sleep -Milliseconds 100
            }
            if ($rx -match 'id=ESP32_FAN') { return $sp }
            $sp.Close()
        } catch {
            if ($sp) { try { $sp.Close() } catch {} }
        }
    }
    return $null
}

Write-Log "host start (pid $PID) nvidia-smi=$Nvsmi interval=${Interval}s avg=${AvgWindow}s up=${RampUpPerS}%/s down=${RampDownPerS}%/s bypass>=${HotBypass}C"
$ser = $null
$rxbuf = ''
$lastCurveMtime = $null
$sentCurve = $null
$curPts = Load-Curve
$lastWaitLog = [datetime]::MinValue
$lastHLog = -1000.0
$sw = [System.Diagnostics.Stopwatch]::StartNew()
$nextTick = 0.0
$wasFail = $false

while ($true) {
    if ($ser -eq $null) {
        $ser = Open-Board
        if ($ser -eq $null) {
            if (((Get-Date) - $lastWaitLog).TotalMinutes -ge 10) {
                Write-Log "ESP32 fan controller not found on any COM port; waiting"
                $lastWaitLog = Get-Date
            }
            Start-Sleep -Seconds 3
            continue
        }
        Write-Log "connected ESP32 fan controller on $($ser.PortName)"
        $rxbuf = ''; $lastCurveMtime = $null; $sentCurve = $null
        Reset-Smooth
    }
    try {
        $mt = $null
        if (Test-Path $CurveFile) { $mt = (Get-Item $CurveFile).LastWriteTimeUtc.Ticks }
        if ($sentCurve -eq $null -or $mt -ne $lastCurveMtime) {
            $pts = Load-Curve
            $line = Curve-Line $pts
            if ($line -ne $sentCurve) {
                $ser.Write("$line`n")
                Write-Log "sent curve $line"
            }
            $sentCurve = $line; $lastCurveMtime = $mt; $curPts = $pts
        }

        $now = $sw.Elapsed.TotalSeconds
        if ($now -ge $nextTick) {
            $nextTick = $now + $Interval
            $t = Read-GpuTemp
            if ($t -eq $null) {
                if (-not $wasFail) { Write-Log "nvidia-smi read failed; sending nothing (board will fail-safe to 100%)" }
                $wasFail = $true
                Reset-Smooth
            } else {
                if ($wasFail) { Write-Log "nvidia-smi reading again" }
                $wasFail = $false
                $r = Step-Smooth $curPts $t $now
                $ser.Write("T $($r.send)`n")
                if ($now - $lastHLog -ge $LogEvery) {
                    $lastHLog = $now
                    Write-Log ("H raw={0} avg={1:N1} want={2} duty={3:N1} sent={4}" -f $t, $r.avg, $r.want, $script:sduty, $r.send)
                }
            }
        }

        $chunk = $ser.ReadExisting()
        if ($chunk) {
            $rxbuf += $chunk
            while ($rxbuf.Contains("`n")) {
                $i = $rxbuf.IndexOf("`n")
                $line = $rxbuf.Substring(0, $i).Trim(); $rxbuf = $rxbuf.Substring($i + 1)
                if ($line -match '^(S |C )') { Write-Log $line }
            }
            if ($rxbuf.Length -gt 4096) { $rxbuf = '' }
        }
        if (-not $ser.IsOpen) { throw 'port closed' }
        if (-not ([System.IO.Ports.SerialPort]::GetPortNames() -contains $ser.PortName)) { throw 'port unplugged' }
        Start-Sleep -Milliseconds 100
    } catch {
        Write-Log "serial error ($($_.Exception.Message)); reconnecting"
        try { $ser.Close() } catch {}
        $ser = $null
        Start-Sleep -Seconds 2
    }
}
