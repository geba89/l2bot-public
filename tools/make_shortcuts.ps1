# Desktop shortcuts for the bot launchers (called by INSTALL.bat with the bot folder).
# GetFolderPath('Desktop') rather than %USERPROFILE%\Desktop: OneDrive often moves the Desktop.
param([Parameter(Mandatory)][string]$Root)
$desk = [Environment]::GetFolderPath('Desktop')
$sh = New-Object -ComObject WScript.Shell
$links = [ordered]@{
  'L2 Bot - main'              = 'Project Helper.bat'
  'L2 Bot - second character'  = 'Project Helper 2.bat'
  'L2 Bot - all clients'       = 'start_all.bat'
  'L2 Bot - change game folder'= 'Change game folder.bat'
}
foreach ($name in $links.Keys) {
  $target = Join-Path $Root $links[$name]
  if (-not (Test-Path -LiteralPath $target)) { continue }
  $lnk = $sh.CreateShortcut((Join-Path $desk "$name.lnk"))
  $lnk.TargetPath = $target
  $lnk.WorkingDirectory = $Root          # the launchers cd to their own folder, but be explicit
  $lnk.Save()
  Write-Output "  shortcut: $name"
}
