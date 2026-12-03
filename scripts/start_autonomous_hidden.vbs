' =============================================================================
'  BTC-Edge hidden launcher  (called by scripts\start_autonomous_bot.bat)
'
'  WHY VBS: the engine and the watchdog must start with NO console window and NO
'  dependency on the caller's window. ``WScript.Shell.Run`` with window style 0
'  creates a hidden process whose lifetime is completely independent of the
'  launching console, so closing the .bat window can never kill the bot.
'
'  The engine goes through scripts\launch_engine.py rather than being started
'  directly: run_engine.py writes its entire evidence trail to stdout, so a
'  console-less interpreter without redirection would lose every traceback.
'  launch_engine.py hands the child real file handles and APPENDS to
'  server_out.txt / server_err.txt (never truncating prior evidence).
'
'  The watchdog runs under pythonw.exe: health_checker.py detects that
'  sys.stdout is None and rebinds it to hc_out.txt, so it stays fully logged
'  while having no window at all.
'
'  Run manually with:  wscript.exe //B //Nologo scripts\start_autonomous_hidden.vbs
' =============================================================================
Option Explicit

Dim shell, fso, root, py, pyw, engineLauncher, checker, started, lane
Set shell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")

' Optional lane argument: "engine", "watchdog" or "both" (default).
' The .bat passes "engine" or "watchdog" so it never relaunches a lane that is
' already healthy (a 5-minute cycle must be idempotent, not a restart loop).
lane = "both"
If WScript.Arguments.Count > 0 Then
    lane = LCase(Trim(WScript.Arguments(0)))
End If

' ...\BTC\scripts\start_autonomous_hidden.vbs  ->  ...\BTC
root = fso.GetParentFolderName(fso.GetParentFolderName(WScript.ScriptFullName))
py = root & "\.venv\Scripts\python.exe"
pyw = root & "\.venv\Scripts\pythonw.exe"
engineLauncher = root & "\scripts\launch_engine.py"
checker = root & "\scripts\health_checker.py"
started = ""

If Not fso.FileExists(py) Then
    WScript.Quit 2
End If

' Both children run with the repo as their working directory so every relative
' path (data/, logs, .env) resolves exactly as it does from a terminal.
shell.CurrentDirectory = root

' 0 = hidden window, False = do NOT wait for the child to exit.
If (lane = "both" Or lane = "engine") And fso.FileExists(engineLauncher) Then
    shell.Run """" & py & """ """ & engineLauncher & """", 0, False
    started = started & "engine "
End If

' Prefer pythonw so the watchdog never owns a console; fall back to python.exe.
If (lane = "both" Or lane = "watchdog") And fso.FileExists(checker) Then
    If fso.FileExists(pyw) Then
        shell.Run """" & pyw & """ """ & checker & """", 0, False
    Else
        shell.Run """" & py & """ """ & checker & """", 0, False
    End If
    started = started & "watchdog"
End If

' ``//B`` suppresses every dialog, so Echo is a no-op there; it is kept so the
' script still reports when run interactively.
If Len(started) = 0 Then
    WScript.Echo "FAIL nothing to launch under " & root
    WScript.Quit 3
End If
WScript.Echo "launched: " & started
