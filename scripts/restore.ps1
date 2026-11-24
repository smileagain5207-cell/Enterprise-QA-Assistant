<#
.SYNOPSIS
    从 backup.ps1 产出的目录恢复 PostgreSQL + 上传文件卷。

.DESCRIPTION
    危险操作：pg_restore --clean --if-exists 会先 DROP 现有对象再重建。
    因此必须显式给 -ConfirmRestore，且恢复前会自动再做一份「恢复前快照」。

    恢复顺序很重要：
      1) 先停 worker（避免恢复过程中往库里写 chunk）
      2) 恢复 DB
      3) 恢复 appdata 卷
      4) 起 worker

.PARAMETER BackupDir
    backup.ps1 产出的时间戳目录，例如 backups\20261124-110000

.PARAMETER ConfirmRestore
    必须显式指定，否则只做演练（打印将执行的命令）。

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File scripts\restore.ps1 -BackupDir backups\20261124-110000 -ConfirmRestore
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][string]$BackupDir,
    [switch]$ConfirmRestore
)

$ErrorActionPreference = "Stop"
$repo = Split-Path -Parent $PSScriptRoot
$compose = Join-Path $repo "docker-compose.yml"

if (-not (Test-Path $BackupDir)) {
    $alt = Join-Path $repo $BackupDir
    if (Test-Path $alt) { $BackupDir = $alt } else { throw "备份目录不存在：$BackupDir" }
}
$dbDump = Join-Path $BackupDir "db.dump"
$dataTar = Join-Path $BackupDir "appdata.tar.gz"
foreach ($f in @($dbDump, $dataTar)) {
    if (-not (Test-Path $f)) { throw "缺少备份文件：$f" }
}

Write-Host "=== 备份内容 ==="
Get-Content (Join-Path $BackupDir "manifest.txt") -ErrorAction SilentlyContinue | Write-Host

if (-not $ConfirmRestore) {
    Write-Host ""
    Write-Host "演练模式（未做任何改动）。将执行：" -ForegroundColor Yellow
    Write-Host "  1) docker compose stop worker"
    Write-Host "  2) pg_restore --clean --if-exists（会 DROP 现有表）"
    Write-Host "  3) 覆盖 appdata 卷内容"
    Write-Host "  4) docker compose start worker"
    Write-Host ""
    Write-Host "确认恢复请加 -ConfirmRestore" -ForegroundColor Yellow
    exit 0
}

Write-Host "[0/5] 恢复前快照（防止恢复本身出错）"
$pre = Join-Path $repo ("backups\pre-restore-" + (Get-Date -Format "yyyyMMdd-HHmmss"))
& (Join-Path $PSScriptRoot "backup.ps1") -OutDir (Split-Path $pre) | Out-Host

Write-Host "[1/5] 停止 worker（避免恢复期间写入）"
docker compose -f $compose stop worker | Out-Null

Write-Host "[2/5] 恢复数据库"
docker cp $dbDump "kb-db:/tmp/kb-restore.dump"
docker compose -f $compose exec -T db `
    sh -c 'pg_restore -U "$POSTGRES_USER" -d "$POSTGRES_DB" --clean --if-exists --no-owner /tmp/kb-restore.dump'
# pg_restore 对已存在对象的 warning 会返回非 0，这里只警告不中断
if ($LASTEXITCODE -ne 0) { Write-Warning "pg_restore 返回 $LASTEXITCODE（常见为已删除对象的 NOTICE，请核对下方校验）" }
docker compose -f $compose exec -T db rm -f /tmp/kb-restore.dump | Out-Null

Write-Host "[3/5] 恢复上传文件卷"
docker cp $dataTar "kb-api:/tmp/appdata-restore.tar.gz"
docker compose -f $compose exec -T api `
    sh -c 'rm -rf /data/* && tar xzf /tmp/appdata-restore.tar.gz -C /data && rm -f /tmp/appdata-restore.tar.gz'
if ($LASTEXITCODE -ne 0) { throw "appdata 恢复失败" }

Write-Host "[4/5] 启动 worker 并重启 api（清掉连接池里的旧状态）"
docker compose -f $compose start worker | Out-Null
docker compose -f $compose restart api | Out-Null

Write-Host "[5/5] 校验"
Start-Sleep -Seconds 8
docker compose -f $compose exec -T db psql -U rag -d rag -c "SELECT count(*) AS users FROM users;" -c "SELECT count(*) AS documents FROM documents;" -c "SELECT count(*) AS chunks FROM chunks;"
curl.exe -s -o NUL -w "api /health status=%{http_code}`n" --max-time 20 http://localhost:8000/health

Write-Host ""
Write-Host "恢复完成。若数据不符，可用恢复前快照回退：$pre" -ForegroundColor Green
