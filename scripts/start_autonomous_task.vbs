' =============================================================================
'  BTC-Edge headless scheduled-task wrapper  (replaces cmd.exe /c in the task)
'
'  WHY THIS EXISTS: the Windows Scheduled Task used to run
'      cmd.exe /c scripts\start_autonomous_bot.bat --quiet
'  which allocates a VISIBLE console window on every trigger (the flashing
'  popup). This wrapper re-runs the SAME .bat (preserving its health-check +
'  orphan-cleanup + idempotent launch logic) but with window style 0 so
'  Windows never creates a console frame for it.
'
'  Install:  schtasks /change /tn "BTCEdge_Autonomous_Watchdog" /tr
'            "wscript.exe //B //Nologo C:\Users\Admin\BTC\scripts\start_autonomous_task.vbs"
' =============================================================================
Option Explicit

Dim shell, fso, root, bat
Set shell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")

' ...\BTC\scripts\start_autonomous_task.vbs  ->  ...\BTC
root = fso.GetParentFolderName(fso.GetParentFolderName(WScript.ScriptFullName))
bat = root & "\scripts\start_autonomous_bot.bat"

If Not fso.FileExists(bat) Then
    WScript.Quit 2
End If

shell.CurrentDirectory = root
' window style 0 (hidden), False = do NOT wait. The .bat's own health gating
' keeps it idempotent, so a hidden re-run never stack-duplicates the engine or
' the watchdog.
shell.Run """" & bat & """ --quiet", 0, False
