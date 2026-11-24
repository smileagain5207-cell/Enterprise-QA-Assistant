<#
.SYNOPSIS
    企业知识库（F:\ai-demo）全量备份：PostgreSQL + 上传文件卷。

.DESCRIPTION
    产出目录 backups\<yyyyMMdd-HHmmss>\ 下：
      db.dump        PostgreSQL 自定义格式备份（pg_dump -Fc，可用 pg_restore 选择性恢复）
      appdata.tar.gz 上传原文卷（/data）
      manifest.txt   commit / 镜像 ID / 文件大小与 sha256（用于校验备份是否完整）

    为什么用「容器内生成 → docker cp 取出」而不是 PowerShell 重定向：
    Windows PowerShell 5.1 的 `>` 会按 UTF-16 转码，把二进制 dump 直接写坏
    （表现为 pg_restore 报 "input file appears to be a text format dump"）。

.PARAMETER OutDir
    备份根目录，默认 <仓库>\backups

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File scripts\backup.ps1
#>
[CmdletBinding()]
param(
    [string]$OutDir = ""
)

$ErrorActionPreference = "Stop"
$repo = Split-Path -Parent $PSScriptRoot
if (-not $OutDir) { $OutDir = Join-Path $repo "backups" }

$stamp = Get-Date -Format "yyyyMMdd-HHmmss"
$dest = Join-Path $OutDir $stamp
New-Item -ItemType Directory -Path $dest -Force | Out-Null

Write-Host "[1/4] 备份数据库 -> db.dump"
docker compose -f (Join-Path $repo "docker-compose.yml") exec -T db `
    sh -c 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc -f /tmp/kb.dump'
if ($LASTEXITCODE -ne 0) { throw "pg_dump 失败" }
docker cp "kb-db:/tmp/kb.dump" (Join-Path $dest "db.dump")
docker compose -f (Join-Path $repo "docker-compose.yml") exec -T db rm -f /tmp/kb.dump | Out-Null

Write-Host "[2/4] 备份上传文件卷 -> appdata.tar.gz"
docker compose -f (Join-Path $repo "docker-compose.yml") exec -T api `
    sh -c 'tar czf /tmp/appdata.tar.gz -C /data .'
if ($LASTEXITCODE -ne 0) { throw "打包 appdata 失败" }
docker cp "kb-api:/tmp/appdata.tar.gz" (Join-Path $dest "appdata.tar.gz")
docker compose -f (Join-Path $repo "docker-compose.yml") exec -T api rm -f /tmp/appdata.tar.gz | Out-Null

Write-Host "[3/4] 记录版本信息 -> manifest.txt"
Push-Location $repo
$commit = (git rev-parse HEAD)
$branch = (git rev-parse --abbrev-ref HEAD)
$dirty = if ((git status --porcelain)) { "yes" } else { "no" }
Pop-Location

$dbSize = (Get-Item (Join-Path $dest "db.dump")).Length
$dataSize = (Get-Item (Join-Path $dest "appdata.tar.gz")).Length
$dbSha = (Get-FileHash (Join-Path $dest "db.dump") -Algorithm SHA256).Hash
$dataSha = (Get-FileHash (Join-Path $dest "appdata.tar.gz") -Algorithm SHA256).Hash

$images = docker compose -f (Join-Path $repo "docker-compose.yml") ps --format "{{.Service}}|{{.Image}}|{{.Status}}" 2>$null

@"
time      : $stamp
commit    : $commit
branch    : $branch
dirty     : $dirty
db.dump   : $dbSize bytes  sha256=$dbSha
appdata   : $dataSize bytes  sha256=$dataSha
images    :
$images
"@ | Set-Content -Path (Join-Path $dest "manifest.txt") -Encoding UTF8

Write-Host "[4/4] 完成"
Write-Host "备份目录：$dest"
Get-ChildItem $dest | Select-Object Name, Length | Format-Table -AutoSize
