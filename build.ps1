# Testa e compila no Docker. O resultado é o ps5-shotd.elf nesta pasta e o servidor MCP em dist\.
#   .\build.ps1                       compila e roda os testes
#   .\build.ps1 -Ps5Host 192.168.0.10 também envia para o ELF loader do PS5
#   .\build.ps1 -AtualizarSdk         gera de novo a cópia do SDK
param(
    [string]$Ps5Host,
    [int]$Port = 9021,
    [string]$SdkRepo = (Join-Path $PSScriptRoot '..\ps5debug-NG'),
    [switch]$AtualizarSdk
)
$ErrorActionPreference = 'Stop'
$sdk = Join-Path $PSScriptRoot '.cache\sdk.tar'
if ($AtualizarSdk -or -not (Test-Path $sdk)) {
    New-Item -ItemType Directory -Force (Split-Path $sdk) | Out-Null
    $ref = (Get-Content (Join-Path $PSScriptRoot 'docker\sdk.ref')).Trim()   # mesmo commit usado no GitHub
    git -C $SdkRepo -c core.autocrlf=false archive --format=tar -o $sdk "${ref}:ps5-payload-sdk"
    if ($LASTEXITCODE -ne 0) { throw "Não foi possível copiar o SDK de $SdkRepo." }
}
docker build --target out --output "type=local,dest=$PSScriptRoot" -f "$PSScriptRoot\docker\Dockerfile" $PSScriptRoot
if ($LASTEXITCODE -ne 0) { throw 'A compilação ou os testes falharam. Veja o log acima.' }
$elf = Join-Path $PSScriptRoot 'ps5-shotd.elf'
Write-Host "Pronto: $elf ($((Get-Item $elf).Length) bytes)" -ForegroundColor Green
Write-Host "MCP:    $((Get-ChildItem (Join-Path $PSScriptRoot 'dist\*.whl')).FullName)" -ForegroundColor Green

if ($Ps5Host) {
    $bytes = [IO.File]::ReadAllBytes($elf)
    $tcp = New-Object Net.Sockets.TcpClient
    try {
        $tcp.Connect($Ps5Host, $Port)
        $stream = $tcp.GetStream()
        $stream.Write($bytes, 0, $bytes.Length)
        $tcp.Client.Shutdown([Net.Sockets.SocketShutdown]::Send)
        Start-Sleep -Seconds 2
    } finally { $tcp.Close() }
    Write-Host "Enviado para ${Ps5Host}:$Port. O endereço e o PIN aparecem na notificação do PS5." -ForegroundColor Green
}
