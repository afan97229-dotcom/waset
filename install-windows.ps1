$ErrorActionPreference = 'Stop'
$sourceDir = Join-Path $PSScriptRoot 'accounting-app'
$installDir = Join-Path $env:LOCALAPPDATA 'Programs\HasebAccounting'
$startMenuDir = Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs\HASEB'
$desktopShortcut = Join-Path ([Environment]::GetFolderPath('Desktop')) 'حاسب.lnk'

if (-not (Test-Path (Join-Path $sourceDir 'server.py'))) {
    Write-Error 'لم أجد مجلد accounting-app بجانب ملف التثبيت. فك ضغط الحزمة كاملة ثم أعد التشغيل.'
}
if (-not (Get-Command py.exe -ErrorAction SilentlyContinue)) {
    Write-Error 'يلزم تثبيت Python 3 على Windows قبل التثبيت. ثبّت Python مع تفعيل Python Launcher ثم أعد المحاولة.'
}

New-Item -ItemType Directory -Force -Path $installDir, $startMenuDir | Out-Null
Copy-Item -Path (Join-Path $sourceDir '*') -Destination $installDir -Recurse -Force

$shell = New-Object -ComObject WScript.Shell
foreach ($shortcutPath in @($desktopShortcut, (Join-Path $startMenuDir 'حاسب.lnk'))) {
    $shortcut = $shell.CreateShortcut($shortcutPath)
    $shortcut.TargetPath = Join-Path $installDir 'start-windows.bat'
    $shortcut.WorkingDirectory = $installDir
    $shortcut.Description = 'تشغيل نظام حاسب المحاسبي المحلي'
    $shortcut.Save()
}

Write-Host 'تم تثبيت حاسب وإنشاء اختصار على سطح المكتب وقائمة ابدأ.' -ForegroundColor Green
Write-Host "مجلد التطبيق: $installDir"
Write-Host 'قاعدة البيانات تبقى في مجلد .daftar-accounting داخل مجلد المستخدم حتى بعد إزالة التطبيق. (المجلد القديم محفوظ للتوافق مع البيانات السابقة)'
Read-Host 'اضغط Enter للإنهاء'
