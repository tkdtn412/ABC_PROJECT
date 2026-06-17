param(
  [string]$TargetHost = '',
  [int]$ListenPort = 9511,
  [int]$TargetPort = 9510
)

$ErrorActionPreference = 'Stop'

if (-not $TargetHost) {
  $TargetHost = (wsl.exe hostname -I 2>$null).Trim().Split(' ')[0]
}
if (-not $TargetHost) { throw 'WSL IP를 확인하지 못했습니다. WSL 서버가 켜져 있는지 확인하세요.' }

# If an older proxy is already using the port, stop it.
try {
  $old = Get-NetTCPConnection -LocalPort $ListenPort -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1
  if ($old -and $old.OwningProcess) {
    Write-Host "기존 $ListenPort 프록시 프로세스 종료: PID $($old.OwningProcess)"
    Stop-Process -Id $old.OwningProcess -Force -ErrorAction SilentlyContinue
    Start-Sleep -Seconds 1
  }
} catch {}

$source = @'
using System;
using System.IO;
using System.Net;
using System.Net.Sockets;
using System.Threading;
using System.Threading.Tasks;

public static class AbcTcpProxy {
  public static void Run(string targetHost, int targetPort, int listenPort) {
    var listener = new TcpListener(IPAddress.Any, listenPort);
    listener.Start();
    Console.WriteLine("ABC Windows external proxy");
    Console.WriteLine("- 다른 기기 접속: http://<Windows-WiFi-IP>:" + listenPort + "/project");
    Console.WriteLine("- forwarding: 0.0.0.0:" + listenPort + " -> " + targetHost + ":" + targetPort);
    Console.WriteLine("- 종료: 이 창에서 Ctrl+C");
    while (true) {
      var client = listener.AcceptTcpClient();
      ThreadPool.QueueUserWorkItem(_ => Handle(client, targetHost, targetPort));
    }
  }

  private static void Handle(TcpClient client, string targetHost, int targetPort) {
    TcpClient target = null;
    try {
      client.NoDelay = true;
      target = new TcpClient();
      target.NoDelay = true;
      target.Connect(targetHost, targetPort);
      using (client)
      using (target) {
        var clientStream = client.GetStream();
        var targetStream = target.GetStream();
        var a = Pump(clientStream, targetStream);
        var b = Pump(targetStream, clientStream);
        Task.WaitAny(a, b);
      }
    } catch {
      try { if (target != null) target.Close(); } catch {}
      try { if (client != null) client.Close(); } catch {}
    }
  }

  private static async Task Pump(Stream src, Stream dst) {
    var buffer = new byte[65536];
    try {
      while (true) {
        int n = await src.ReadAsync(buffer, 0, buffer.Length).ConfigureAwait(false);
        if (n <= 0) break;
        await dst.WriteAsync(buffer, 0, n).ConfigureAwait(false);
        await dst.FlushAsync().ConfigureAwait(false);
      }
    } catch {}
  }
}
'@

Add-Type -TypeDefinition $source -Language CSharp
[AbcTcpProxy]::Run($TargetHost, $TargetPort, $ListenPort)
