' Abre o FBT Meeter SEM nenhuma janela de console (duplo clique).
' Na primeira vez (faltam bibliotecas ou Python) chama o iniciar.bat, que instala e abre.
Set sh = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
here = fso.GetParentFolderName(WScript.ScriptFullName)
sh.CurrentDirectory = here
rt = here & "\runtime\python.exe"
If fso.FileExists(rt) Then
  rc = sh.Run("cmd /c """ & rt & """ -m fbtmeeter.check", 0, True)
  If rc = 0 Then
    sh.Run """" & here & "\runtime\pythonw.exe"" FBTMeeter.pyw", 0, False
  Else
    sh.Run "iniciar.bat", 1, False
  End If
Else
  rc = sh.Run("cmd /c py -3 -m fbtmeeter.check || python -m fbtmeeter.check", 0, True)
  If rc = 0 Then
    sh.Run "cmd /c (where pyw >nul 2>nul && pyw -3 FBTMeeter.pyw) || pythonw FBTMeeter.pyw", 0, False
  Else
    sh.Run "iniciar.bat", 1, False
  End If
End If
