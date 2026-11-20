<#
.SYNOPSIS
  Jarvis mode - how Lumi answers the driver, through the bridge's private API (loopback only).
.EXAMPLE
  post-result.ps1 result -Task 7 -Speech "Your next meeting is at three, with the design team." -DetailsFile .\t7.md
  post-result.ps1 result -Task 8 -Speech "I can't open that repository, you may need access." -Failed
  post-result.ps1 progress -Task 9 -Note "Going through the last forty runs" -Eta 180
#>
param(
    [Parameter(Mandatory = $true, Position = 0)]
    [ValidateSet('result', 'progress')]
    [string]$Cmd,
    [Parameter(Mandatory = $true)][int]$Task,
    [string]$Speech,
    [string]$Details,
    [string]$DetailsFile,
    [switch]$Failed,
    [string]$Note,
    [int]$Eta = -1,
    [string]$Api = 'http://127.0.0.1:8766/lumi'
)

$ErrorActionPreference = 'Stop'
try { [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false) } catch { }
Add-Type -AssemblyName System.Net.Http

function Fail([string]$Message) {
    Write-Output "ERROR: $Message"
    exit 1
}

function Send-ToBridge([string]$Path, [hashtable]$Body) {
    $client = [System.Net.Http.HttpClient]::new()
    $client.Timeout = [TimeSpan]::FromSeconds(30)
    try {
        $json = $Body | ConvertTo-Json -Depth 4 -Compress
        $content = [System.Net.Http.StringContent]::new($json, [Text.Encoding]::UTF8, 'application/json')
        $resp = $client.PostAsync("$Api/$Path", $content).GetAwaiter().GetResult()
        $text = [Text.Encoding]::UTF8.GetString($resp.Content.ReadAsByteArrayAsync().GetAwaiter().GetResult())
    }
    catch {
        Fail "bridge unreachable ($Api): $($_.Exception.GetBaseException().Message)"
    }
    finally {
        $client.Dispose()
    }
    if (-not $resp.IsSuccessStatusCode) { Fail "HTTP $([int]$resp.StatusCode): $text" }
    Write-Output $text
}

if ($Cmd -eq 'result') {
    # The bridge enforces the spoken contract: at most 45 words and no links (aim for 30).
    if ([string]::IsNullOrWhiteSpace($Speech)) { Fail '-Speech is required: the sentence read to the driver.' }
    if ($DetailsFile) {
        if (-not (Test-Path -LiteralPath $DetailsFile -PathType Leaf)) { Fail "details file not found: $DetailsFile" }
        $Details = [IO.File]::ReadAllText((Resolve-Path -LiteralPath $DetailsFile).ProviderPath, [Text.Encoding]::UTF8)
    }
    $body = @{ task = $Task; speech = $Speech; details = $Details }
    if ($Failed) { $body.status = 'failed' }
    Send-ToBridge 'result' $body
}
else {
    $body = @{ task = $Task; note = $Note }
    if ($Eta -ge 0) { $body.eta_s = $Eta }
    Send-ToBridge 'progress' $body
}
