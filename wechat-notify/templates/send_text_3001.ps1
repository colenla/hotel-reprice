$ErrorActionPreference = 'Stop'
# ASCII-only source. Chinese body arrives as Base64 arg. Target JSON path has to_wxid.
$TargetPath = $args[0]
$ContentB64 = $args[1]
$OutPath = $args[2]
if (-not $TargetPath -or -not $ContentB64 -or -not $OutPath) { throw 'usage: script target.json content_b64 out.json' }

$Out = [ordered]@{ ok = $false }

function Send-WsJson($ws, $obj) {
  $json = ($obj | ConvertTo-Json -Compress -Depth 8)
  $bytes = [System.Text.Encoding]::UTF8.GetBytes($json)
  $seg = [ArraySegment[byte]]::new($bytes)
  $ct = [System.Threading.CancellationToken]::None
  $task = $ws.SendAsync($seg, [System.Net.WebSockets.WebSocketMessageType]::Text, $true, $ct)
  if (-not $task.Wait(15000)) { throw 'send timeout' }
  if ($task.IsFaulted) { throw $task.Exception }
}

function Recv-WsJson($ws, [int]$timeoutMs = 30000) {
  $buffer = [byte[]]::new(65536)
  $parts = New-Object System.Collections.Generic.List[byte]
  $deadline = [DateTime]::UtcNow.AddMilliseconds($timeoutMs)
  do {
    $remain = [int]($deadline - [DateTime]::UtcNow).TotalMilliseconds
    if ($remain -le 0) { throw 'receive timeout' }
    $cts = New-Object System.Threading.CancellationTokenSource $remain
    $seg = [ArraySegment[byte]]::new($buffer)
    $task = $ws.ReceiveAsync($seg, $cts.Token)
    if (-not $task.Wait($remain + 1000)) { throw 'receive timeout' }
    if ($task.IsFaulted) { throw $task.Exception }
    $res = $task.Result
    if ($res.MessageType -eq [System.Net.WebSockets.WebSocketMessageType]::Close) { throw 'websocket closed' }
    for ($i = 0; $i -lt $res.Count; $i++) { [void]$parts.Add($buffer[$i]) }
    $end = $res.EndOfMessage
  } while (-not $end)
  $text = [System.Text.Encoding]::UTF8.GetString($parts.ToArray())
  return $text | ConvertFrom-Json
}

function Redact($resp) {
  $keep = [ordered]@{}
  if ($null -eq $resp) { return $keep }
  foreach ($p in $resp.PSObject.Properties) {
    $n = $p.Name
    if ($n -match '^(type|code|status|msg|message|error|err_msg|error_code|ret|success|ok|result|msgid|msg_id|id)$') {
      if (($p.Value -isnot [pscustomobject]) -and -not (($p.Value -is [System.Collections.IEnumerable]) -and $p.Value -isnot [string])) {
        $keep[$n] = $p.Value
      } else {
        $keep[$n] = $p.Value.GetType().Name
      }
    }
  }
  return $keep
}

$ws = [System.Net.WebSockets.ClientWebSocket]::new()
try {
  $target = Get-Content -LiteralPath $TargetPath -Raw -Encoding UTF8 | ConvertFrom-Json
  $to = [string]$target.to_wxid
  if (-not $to) { throw 'missing_to_wxid' }
  $Content = [System.Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($ContentB64))

  $connect = $ws.ConnectAsync([Uri]'ws://127.0.0.1:8080/', [System.Threading.CancellationToken]::None)
  if (-not $connect.Wait(10000)) { throw 'connect timeout' }
  if ($connect.IsFaulted) { throw $connect.Exception }

  Send-WsJson $ws @{ type = 1000 }
  $init = Recv-WsJson $ws 20000
  $Out.init = Redact $init

  Send-WsJson $ws @{ type = 3001; to_wxid = $to; content = $Content }
  $send = Recv-WsJson $ws 30000
  $Out.send = Redact $send
  $Out.ok = $true
  $Out.content_len = $Content.Length
} catch {
  $Out.error = $_.Exception.Message
} finally {
  if ($ws.State -eq [System.Net.WebSockets.WebSocketState]::Open) {
    try { $ws.CloseAsync([System.Net.WebSockets.WebSocketCloseStatus]::NormalClosure, 'done', [System.Threading.CancellationToken]::None).Wait(3000) } catch {}
  }
  $ws.Dispose()
}

($Out | ConvertTo-Json -Compress -Depth 6) | Set-Content -LiteralPath $OutPath -Encoding UTF8
Write-Output ($Out | ConvertTo-Json -Compress -Depth 6)
