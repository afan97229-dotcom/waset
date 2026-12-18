$ErrorActionPreference = 'Stop'
$installDir = Join-Path $env:LOCALAPPDATA 'Programs\HasebAccounting'
$startMenuDir = Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs\HASEB'
$desktopShortcut = Join-Path ([Environment]::GetFolderPath('Desktop')) 'حاسب.lnk'
Remove-Item -Force -ErrorAction SilentlyContinue $desktopShortcut
Remove-Item -Recurse -Force -ErrorAction SilentlyContinue $startMenuDir
Remove-Item -Recurse -Force -ErrorAction SilentlyContinue $installDir
Write-Host 'أزيل التطبيق واختصاراته. بقيت قاعدة البيانات في مجلد المستخدم للحفاظ على السجلات.' -ForegroundColor Green
