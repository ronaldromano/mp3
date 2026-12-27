' Abre el Organizador de MP3 sin mostrar la ventana negra de consola.
Option Explicit

Dim sh, fso, folder, command
Set sh = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
folder = fso.GetParentFolderName(WScript.ScriptFullName)
sh.CurrentDirectory = folder

command = "pyw -3 " & Chr(34) & folder & "\abrir_gui.pyw" & Chr(34)
sh.Run command, 0, False
