' GBF Console - hidden launcher. Double-click this file.
' It runs the GBF console .bat next to this file with a hidden window; the bat starts pythonw.exe in the background.
Option Explicit

Dim fso, sh, here, bat
Set fso = CreateObject("Scripting.FileSystemObject")
Set sh = CreateObject("WScript.Shell")
here = fso.GetParentFolderName(WScript.ScriptFullName)
sh.CurrentDirectory = here
bat = fso.BuildPath(here, fso.GetBaseName(WScript.ScriptFullName) & ".bat")
sh.Run """" & bat & """", 0, False
