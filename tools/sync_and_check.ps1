# 发布前同步：源码树 -> 发布树 + 本机路径检查（幂等；提交/推送另走 git）
#   powershell -ExecutionPolicy Bypass -File tools/sync_and_check.ps1 [-Src <源码目录>]
# 布局约定：<仓库的上级目录>/src/hoi4_advisor 是源码树；发布树就是本仓库根。
param([string]$Src = "")
$ErrorActionPreference = "Stop"
$pub = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
if (-not $Src) {
    $up = Split-Path -Parent (Split-Path -Parent $pub)
    $Src = Join-Path -Path $up -ChildPath "src\hoi4_advisor"
}
$ver = (Select-String -Path (Join-Path $Src "plugin.toml") -Pattern '^version\s*=\s*"([^"]+)"').Matches.Groups[1].Value
Write-Host "版本 $ver  源码 $Src  发布树 $pub"

# 1. 同步：顶层 *.py / plugin.toml / prov_px.json / assets / static(4 个) / dll(固定名)
$files = Get-ChildItem $Src -File | Where-Object { $_.Extension -in ".py", ".toml" -or $_.Name -eq "prov_px.json" }
foreach ($f in $files) { Copy-Item $f.FullName -Destination (Join-Path $pub $f.Name) -Force }
foreach ($f in @("assets\adjacency.json.gz", "assets\coastal.json.gz", "assets\live_symbols.json",
                 "static\app.js", "static\index.html", "static\index.tpl.html", "static\style.css",
                 "dll\neko_hoi4_agent.c", "dll\neko_hoi4_agent.dll", "dll\neko_hoi4_bridge.c",
                 "dll\neko_hoi4_bridge.dll", "dll\README.md")) {
    Copy-Item (Join-Path $Src $f) -Destination (Join-Path $pub $f) -Force
}
Write-Host "同步 $($files.Count) 个顶层文件 + assets/static/dll"

# 2. 发布树无本机路径（盘符绝对路径 / 用户目录 / 本地仓库名），说明文档除外。
#    特征按字符拼出来，脚本自身不出现任何真实路径。
$q = [string][char]81 + ':[\\/]+'
$pat = $q + '|C:[\\/]+Users|neko' + [string][char]0x5F00 + [string][char]0x53D1
$hits = Get-ChildItem $pub -Recurse -File -Include *.py, *.toml, *.json, *.html, *.js, *.css, *.c |
    Where-Object { $_.FullName -notmatch '\\\.git\\|\\dist\\|\\docs\\' } |
    Select-String -Pattern $pat
if ($hits) { $hits | ForEach-Object { "本机路径残留: $($_.Filename):$($_.LineNumber)" }; throw "发布树有本机路径" }
Write-Host "本机路径检查：通过"

# 3. git status
Set-Location $pub
& git status --short | Out-Host
