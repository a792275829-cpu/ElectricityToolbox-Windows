Unicode true
RequestExecutionLevel user
AutoCloseWindow true
!ifdef GPUI_FAST_COMPRESSION
SetCompressor zlib
!else
SetCompressor /SOLID lzma
!endif
ManifestDPIAware true
ManifestLongPathAware true

!include MUI2.nsh
!include FileFunc.nsh
!include LogicLib.nsh

!define PRODUCT "电力工具箱"
!define EXE "electricity-toolbox.exe"
!define PRODUCT_KEY "Software\electricity\${PRODUCT}"
!define UNINSTALL_KEY "Software\Microsoft\Windows\CurrentVersion\Uninstall\${PRODUCT}"
!define RELEASES "https://github.com/a792275829-cpu/ElectricityToolbox-Windows/releases"

Name "${PRODUCT}"
InstallDir "$LOCALAPPDATA\${PRODUCT}"
InstallDirRegKey HKCU "${PRODUCT_KEY}" ""
OutFile "${INSTALLER_OUTPUT}"
Icon "${INSTALLER_ICON}"
UninstallIcon "${INSTALLER_ICON}"
VIProductVersion "${VERSION}.0"
VIAddVersionKey /LANG=2052 "ProductName" "${PRODUCT}"
VIAddVersionKey /LANG=2052 "FileDescription" "${PRODUCT}安装程序"
VIAddVersionKey /LANG=2052 "FileVersion" "${VERSION}"
VIAddVersionKey /LANG=2052 "ProductVersion" "${VERSION}"
VIAddVersionKey /LANG=2052 "LegalCopyright" "ElectricityToolbox contributors"

!define MUI_ICON "${INSTALLER_ICON}"
!define MUI_UNICON "${INSTALLER_ICON}"
!define MUI_PAGE_CUSTOMFUNCTION_PRE SkipDirectoryOnUpdate
!insertmacro MUI_PAGE_DIRECTORY
!insertmacro MUI_PAGE_INSTFILES
!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES
!insertmacro MUI_LANGUAGE "SimpChinese"

Var Stage
Var WalkDelete
Var NoShortcuts
Var UpdateMode

; A single traversal is used for preflight and cleanup. Neither follows a
; reparse point, including one added between the two passes.
!macro WalkTree Prefix
Function ${Prefix}WalkTree
  Exch $0
  Push $1
  Push $2
  Push $3
  System::Call 'kernel32::GetFileAttributesW(w r0) i.r3 ?e'
  Pop $1
  IntCmp $3 -1 tree_missing
  IntOp $3 $3 & 0x410
  IntCmp $3 0 tree_file
  IntCmp $3 0x10 0 tree_error tree_error
  ClearErrors
  FindFirst $1 $2 "$0\*"
  IfErrors tree_error
tree_next:
  StrCmp $2 "." tree_advance
  StrCmp $2 ".." tree_advance
  Push "$0\$2"
  Call ${Prefix}WalkTree
  Pop $3
  ${If} $3 != "ok"
    FindClose $1
    Goto tree_error
  ${EndIf}
tree_advance:
  ClearErrors
  FindNext $1 $2
  IfErrors 0 tree_next
  FindClose $1
  ${If} $WalkDelete == 1
    ClearErrors
    RMDir "$0"
    IfErrors tree_error
  ${EndIf}
  Goto tree_ok
tree_file:
  ${If} $WalkDelete == 1
    ClearErrors
    Delete "$0"
    IfErrors tree_error
  ${EndIf}
  Goto tree_ok
tree_missing:
  IntCmp $1 2 tree_ok
  IntCmp $1 3 tree_ok
tree_error:
  StrCpy $0 "error"
  Goto tree_return
tree_ok:
  StrCpy $0 "ok"
tree_return:
  Pop $3
  Pop $2
  Pop $1
  Exch $0
FunctionEnd
!macroend
!insertmacro WalkTree ""
!insertmacro WalkTree "un."

!macro CheckManaged Prefix Name Mask
  System::Call 'kernel32::GetFileAttributesW(w "$INSTDIR\${Name}") i.r0 ?e'
  Pop $1
  ${If} $0 == -1
    ${If} $1 != 2
    ${AndIf} $1 != 3
      Goto invalid_target
    ${EndIf}
  ${Else}
    IntOp $0 $0 & 0x410
    ${If} $0 != ${Mask}
      Goto invalid_target
    ${EndIf}
    Push "$INSTDIR\${Name}"
    Call ${Prefix}WalkTree
    Pop $0
    StrCmp $0 "ok" 0 invalid_target
  ${EndIf}
!macroend

!macro Preflight Prefix
  ; The main process and service both have to be closed before moving files.
  StrCpy $WalkDelete 0
  !insertmacro CheckManaged "${Prefix}" "${EXE}" 0
  !insertmacro CheckManaged "${Prefix}" "uninstall.exe" 0
  !insertmacro CheckManaged "${Prefix}" "WebView2Loader.dll" 0
  !insertmacro CheckManaged "${Prefix}" "payload" 16
  Push "$INSTDIR\${EXE}"
  Call ${Prefix}CheckInUse
  Pop $0
  StrCmp $0 0 0 invalid_target
  Push "$INSTDIR\payload\app\core\bin\toolbox-service.exe"
  Call ${Prefix}CheckInUse
  Pop $0
  StrCmp $0 0 0 invalid_target
  Push "$INSTDIR\payload\app\电力工具箱\bin\toolbox-service.exe"
  Call ${Prefix}CheckInUse
  Pop $0
  StrCmp $0 0 0 invalid_target
!macroend

!macro CheckInUse Prefix
Function ${Prefix}CheckInUse
  Exch $0
  Push $1
  Push $2
  IfFileExists "$0" 0 in_use_done
  System::Call 'Rstrtmgr::RmStartSession(*i.r1, i0, w)i.r2'
  IntCmp $2 0 0 in_use_error in_use_error
  System::Call 'Rstrtmgr::RmRegisterResources(i r1, i1, *w r0, i0, p0, i0, p0)i.r2'
  ${If} $2 == 0
    ; With zero capacity, ERROR_MORE_DATA means the path has active users.
    System::Call 'Rstrtmgr::RmGetList(i r1, *i0, *i0, p0, *i0)i.r2'
  ${EndIf}
  System::Call 'Rstrtmgr::RmEndSession(i r1)'
  IntCmp $2 0 in_use_done
in_use_error:
  StrCpy $0 1
  Goto in_use_return
in_use_done:
  StrCpy $0 0
in_use_return:
  Pop $2
  Pop $1
  Exch $0
FunctionEnd
!macroend
!insertmacro CheckInUse ""
!insertmacro CheckInUse "un."

!macro Init Prefix
  SetShellVarContext current
  ; Match the old Unicode x86 NSIS stub's registry view.
  SetRegView 32
  ${${Prefix}GetParameters} $0
  ${GetOptions} $0 "/NS" $1
  ${IfNot} ${Errors}
    StrCpy $NoShortcuts 1
  ${EndIf}
  ${GetOptions} $0 "/UPDATE" $1
  ${IfNot} ${Errors}
    StrCpy $UpdateMode 1
  ${EndIf}
  System::Call 'kernel32::CreateMutexW(p0, i0, w "Local\ElectricityToolbox.NsisInstall") p.r0 ?e'
  Pop $1
  ${If} $0 == 0
  ${OrIf} $1 == 183
    MessageBox MB_ICONSTOP "电力工具箱安装程序正在运行，请稍后重试。" /SD IDOK
    SetErrorLevel 1
    Quit
  ${EndIf}
!macroend

Function .onInit
  !insertmacro Init ""
FunctionEnd

Function un.onInit
  !insertmacro Init "un."
FunctionEnd

Function SkipDirectoryOnUpdate
  ${If} $UpdateMode == 1
    Abort
  ${EndIf}
FunctionEnd

!macro Backup Name
  IfFileExists "$INSTDIR\${Name}" 0 +3
  Rename "$INSTDIR\${Name}" "$Stage\old\${Name}"
  IfErrors restore_old
!macroend

!macro UndoPublish Name
  ; A missing staged file indicates it was already moved into place.
  IfFileExists "$Stage\new\${Name}" +3 0
  Rename "$INSTDIR\${Name}" "$Stage\new\${Name}"
  IfErrors recovery_needed
!macroend

!macro Restore Name
  IfFileExists "$Stage\old\${Name}" 0 +3
  Rename "$Stage\old\${Name}" "$INSTDIR\${Name}"
  IfErrors recovery_needed
!macroend

Section Install InstallFiles
  System::Call 'kernel32::GetFileAttributesW(w "$INSTDIR") i.r0'
  ${If} $0 != -1
    IntOp $0 $0 & 0x410
    StrCmp $0 16 0 invalid_target
  ${EndIf}
  !insertmacro Preflight ""
  ClearErrors
  CreateDirectory "$INSTDIR"
  GetTempFileName $Stage "$INSTDIR"
  IfErrors invalid_target
  Delete "$Stage"
  CreateDirectory "$Stage\old"
  IfErrors invalid_target
  SetOutPath "$Stage\new\payload"
  IfErrors discard_stage
  File /r "${PAYLOAD_DIR}\*.*"
  IfErrors discard_stage
  SetOutPath "$Stage\new"
  IfErrors discard_stage
  File /oname=${EXE} "${GPUI_EXE}"
  WriteUninstaller "$Stage\new\uninstall.exe"
  IfErrors discard_stage
  SetOutPath "$INSTDIR"

  !insertmacro Preflight ""
  ClearErrors
  !insertmacro Backup "${EXE}"
  !insertmacro Backup "uninstall.exe"
  !insertmacro Backup "WebView2Loader.dll"
  !insertmacro Backup "payload"
  Rename "$Stage\new\payload" "$INSTDIR\payload"
  IfErrors undo_publish
  Rename "$Stage\new\uninstall.exe" "$INSTDIR\uninstall.exe"
  IfErrors undo_publish
  Rename "$Stage\new\${EXE}" "$INSTDIR\${EXE}"
  IfErrors undo_publish

  WriteRegStr HKCU "${PRODUCT_KEY}" "" "$INSTDIR"
  WriteRegStr HKCU "${UNINSTALL_KEY}" "MainBinaryName" "${EXE}"
  WriteRegStr HKCU "${UNINSTALL_KEY}" "DisplayName" "${PRODUCT}"
  WriteRegStr HKCU "${UNINSTALL_KEY}" "DisplayIcon" '$\"$INSTDIR\uninstall.exe$\",0'
  WriteRegStr HKCU "${UNINSTALL_KEY}" "DisplayVersion" "${VERSION}"
  WriteRegStr HKCU "${UNINSTALL_KEY}" "Publisher" "electricity"
  WriteRegStr HKCU "${UNINSTALL_KEY}" "InstallLocation" '$\"$INSTDIR$\"'
  WriteRegStr HKCU "${UNINSTALL_KEY}" "UninstallString" '$\"$INSTDIR\uninstall.exe$\"'
  WriteRegStr HKCU "${UNINSTALL_KEY}" "QuietUninstallString" '$\"$INSTDIR\uninstall.exe$\" /S'
  WriteRegStr HKCU "${UNINSTALL_KEY}" "URLInfoAbout" "${RELEASES}"
  WriteRegDWORD HKCU "${UNINSTALL_KEY}" "NoModify" 1
  WriteRegDWORD HKCU "${UNINSTALL_KEY}" "NoRepair" 1
  SectionGetSize ${InstallFiles} $0
  WriteRegDWORD HKCU "${UNINSTALL_KEY}" "EstimatedSize" $0
  ${If} $NoShortcuts != 1
  ${AndIf} $UpdateMode != 1
    CreateShortCut "$SMPROGRAMS\${PRODUCT}.lnk" "$INSTDIR\${EXE}" "" "$INSTDIR\uninstall.exe" 0
    CreateShortCut "$DESKTOP\${PRODUCT}.lnk" "$INSTDIR\${EXE}" "" "$INSTDIR\uninstall.exe" 0
  ${EndIf}
  StrCpy $WalkDelete 1
  Push $Stage
  Call WalkTree
  Pop $0
  ${If} $0 != "ok"
    DetailPrint "旧文件暂存目录待清理：$Stage"
  ${EndIf}
  Goto install_done

undo_publish:
  ClearErrors
  !insertmacro UndoPublish "${EXE}"
  !insertmacro UndoPublish "uninstall.exe"
  !insertmacro UndoPublish "payload"
restore_old:
  ClearErrors
  !insertmacro Restore "payload"
  !insertmacro Restore "WebView2Loader.dll"
  !insertmacro Restore "uninstall.exe"
  !insertmacro Restore "${EXE}"
discard_stage:
  SetOutPath "$INSTDIR"
  StrCpy $WalkDelete 1
  Push $Stage
  Call WalkTree
  Pop $0
  Goto invalid_target
recovery_needed:
  MessageBox MB_ICONSTOP "无法还原旧文件，已保留备份：$Stage" /SD IDOK
  SetErrorLevel 2
  Quit
invalid_target:
  ${If} $Stage != ""
  ${AndIf} $WalkDelete == 0
    SetOutPath "$INSTDIR"
    StrCpy $WalkDelete 1
    Push $Stage
    Call WalkTree
    Pop $0
  ${EndIf}
  MessageBox MB_ICONSTOP "无法安装。请关闭电力工具箱，并检查安装目录、空间和权限。" /SD IDOK
  SetErrorLevel 1
  Quit
install_done:
SectionEnd

Section Uninstall
  System::Call 'kernel32::GetFileAttributesW(w "$INSTDIR") i.r0'
  IntOp $0 $0 & 0x410
  StrCmp $0 16 0 invalid_target
  !insertmacro Preflight "un."
  StrCpy $WalkDelete 1
  Push "$INSTDIR\payload"
  Call un.WalkTree
  Pop $0
  StrCmp $0 "ok" 0 invalid_target
  ClearErrors
  Delete "$INSTDIR\WebView2Loader.dll"
  Delete "$INSTDIR\${EXE}"
  Delete "$INSTDIR\uninstall.exe"
  IfErrors invalid_target
  RMDir "$INSTDIR"
  ReadRegStr $0 HKCU "${PRODUCT_KEY}" ""
  ${If} $0 == $INSTDIR
    ${If} $UpdateMode != 1
    ${AndIf} $NoShortcuts != 1
      Delete "$DESKTOP\${PRODUCT}.lnk"
      Delete "$SMPROGRAMS\${PRODUCT}.lnk"
    ${EndIf}
    DeleteRegKey HKCU "${PRODUCT_KEY}"
    DeleteRegKey HKCU "${UNINSTALL_KEY}"
  ${EndIf}
  Goto uninstall_done
invalid_target:
  MessageBox MB_ICONSTOP "无法卸载。请关闭电力工具箱，并检查安装目录和权限。" /SD IDOK
  SetErrorLevel 1
  Quit
uninstall_done:
SectionEnd
