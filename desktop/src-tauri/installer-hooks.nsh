; Delete only ordinary directories. NSIS RMDir /r can traverse junctions.
Function RemoveManagedPayload
  Exch $0
  Push $1
  Push $2
  Push $3
  System::Call 'kernel32::GetFileAttributesW(w r0) i.r3'
  IntCmp $3 -1 remove_failed
  IntOp $3 $3 & 0x400
  IntCmp $3 0 0 remove_failed remove_failed

  ClearErrors
  FindFirst $1 $2 "$0\*"
  IfErrors remove_failed
remove_next:
  StrCmp $2 "." remove_advance
  StrCmp $2 ".." remove_advance
  Push $0
  StrCpy $0 "$0\$2"
  System::Call 'kernel32::GetFileAttributesW(w r0) i.r3'
  IntCmp $3 -1 remove_child_failed
  IntOp $3 $3 & 0x410
  IntCmp $3 0 remove_file
  IntCmp $3 0x10 remove_directory remove_child_failed remove_child_failed
remove_directory:
  Push $0
  Call RemoveManagedPayload
  Pop $3
  StrCmp $3 "ok" remove_child_done remove_child_failed
remove_file:
  ClearErrors
  Delete "$0"
  IfErrors remove_child_failed
remove_child_done:
  Pop $0
remove_advance:
  ClearErrors
  FindNext $1 $2
  IfErrors remove_end remove_next
remove_end:
  FindClose $1
  ClearErrors
  RMDir "$0"
  IfErrors remove_failed
  StrCpy $0 "ok"
  Goto remove_return
remove_child_failed:
  Pop $0
  FindClose $1
remove_failed:
  StrCpy $0 "error"
remove_return:
  Pop $3
  Pop $2
  Pop $1
  Exch $0
FunctionEnd

!macro NSIS_HOOK_PREINSTALL
  ; Tauri normally checks after this hook. Close the old application first.
  !ifmacrodef CheckIfAppIsRunning
    !insertmacro CheckIfAppIsRunning "$INSTDIR\${MAINBINARYNAME}.exe" "${PRODUCTNAME}"
  !endif
  ; The payload is owned by the installer. User data lives under AppData\Roaming.
  IfFileExists "$INSTDIR\payload" 0 payload_cleanup_done
  Push "$INSTDIR\payload"
  Call RemoveManagedPayload
  Pop $0
  StrCmp $0 "ok" payload_cleanup_done
  DetailPrint "Cannot remove the previous managed payload. Close ElectricityToolbox and retry."
  SetErrorLevel 1
  Quit
payload_cleanup_done:
!macroend
