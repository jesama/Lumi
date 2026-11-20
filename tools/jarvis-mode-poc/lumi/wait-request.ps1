<#
.SYNOPSIS
  Jarvis mode - script of the Lumi script job that listens for the driver.
  Long-polls the bridge's private API, prints the new requests, then exits: Lumi then wakes the
  dispatcher chat with this output. It never exits without a request.
#>
param(
    [string]$Api = 'http://127.0.0.1:8766/lumi',
    [int]$Timeout = 300,
    [switch]$Ascii  # escape non-ASCII characters (\uXXXX) if the job output is not decoded as UTF-8
)

$ErrorActionPreference = 'Stop'
try { [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false) } catch { }
Add-Type -AssemblyName System.Net.Http

$client = [System.Net.Http.HttpClient]::new()
$client.Timeout = [TimeSpan]::FromSeconds($Timeout + 30)
$fails = 0

while ($true) {
    try {
        $resp = $client.GetAsync("$Api/wait?timeout=$Timeout").GetAwaiter().GetResult()
        $text = [Text.Encoding]::UTF8.GetString($resp.Content.ReadAsByteArrayAsync().GetAwaiter().GetResult())
        if (-not $resp.IsSuccessStatusCode) { throw "HTTP $([int]$resp.StatusCode): $text" }
        $fails = 0
        $requests = @(($text | ConvertFrom-Json).requests)
        if ($requests.Count -gt 0) {
            $ids = ($requests | ForEach-Object { "T$($_.task)" }) -join ', '
            $out = "CAR REQUESTS ($ids):`n$text"
            if ($Ascii) {
                $out = [regex]::Replace($out, '[^\x00-\x7F]', { param($m) '\u{0:x4}' -f [int][char]$m.Value })
            }
            Write-Output $out
            exit 0
        }
    }
    catch {
        $fails++
        Start-Sleep -Seconds ([Math]::Min(60, 5 * $fails))  # bridge down or restarting: retry quietly
    }
}
