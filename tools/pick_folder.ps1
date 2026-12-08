# Windows folder picker for the installer / "Change game folder.bat".
# Prints the chosen folder (nothing when cancelled). A PowerShell dialog rather than tkinter because
# the portable Python bundled in the install zip has no tkinter.
Add-Type -AssemblyName System.Windows.Forms
$d = New-Object System.Windows.Forms.FolderBrowserDialog
$d.Description = 'Pick your Lineage II folder (the one that contains  system\L2.exe)'
$d.ShowNewFolderButton = $false
# The dialog needs an owner window that stays on top, or it can open hidden behind the console.
$owner = New-Object System.Windows.Forms.Form -Property @{ TopMost = $true }
if ($d.ShowDialog($owner) -eq [System.Windows.Forms.DialogResult]::OK) { $d.SelectedPath }
