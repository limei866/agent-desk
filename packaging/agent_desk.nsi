; Agent Desk Windows per-user NSIS installer (MUI2)

Unicode True
SetCompressor /SOLID lzma

!include "MUI2.nsh"
!include "FileFunc.nsh"
!include "LogicLib.nsh"

!ifndef APP_NAME
  !define APP_NAME "Agent Desk"
!endif
!ifndef APP_PUBLISHER
  !define APP_PUBLISHER "Agent Desk"
!endif
!ifndef VERSION
  !define VERSION "0.2.0"
!endif
!ifndef STAGE_DIR
  !define STAGE_DIR "..\release\stage\AgentDesk"
!endif
!ifndef OUT_FILE
  !define OUT_FILE "..\release\AgentDesk-${VERSION}-Setup.exe"
!endif
!ifndef ICON_FILE
  !define ICON_FILE "..\web\src-tauri\icons\icon.ico"
!endif

!define UNINSTALL_REG_KEY "Software\Microsoft\Windows\CurrentVersion\Uninstall\AgentDesk"
!define START_MENU_DIR "$SMPROGRAMS\${APP_NAME}"
!define USER_DATA_DIR "$LOCALAPPDATA\AgentDesk"

Name "${APP_NAME} ${VERSION}"
OutFile "${OUT_FILE}"
InstallDir "$LOCALAPPDATA\Programs\AgentDesk"
InstallDirRegKey HKCU "${UNINSTALL_REG_KEY}" "InstallLocation"
RequestExecutionLevel user
BrandingText "${APP_NAME} ${VERSION}"

; Modern UI configuration
!define MUI_ABORTWARNING
!define MUI_ICON "${ICON_FILE}"
!define MUI_UNICON "${ICON_FILE}"

!define MUI_FINISHPAGE_RUN
!define MUI_FINISHPAGE_RUN_TEXT "Launch ${APP_NAME}"
!define MUI_FINISHPAGE_RUN_FUNCTION LaunchAgentDesk

; Installer pages
!insertmacro MUI_PAGE_WELCOME
!insertmacro MUI_PAGE_COMPONENTS
!insertmacro MUI_PAGE_DIRECTORY
!insertmacro MUI_PAGE_INSTFILES
!insertmacro MUI_PAGE_FINISH

; Uninstaller pages
!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES
!insertmacro MUI_UNPAGE_FINISH

; Languages
!insertmacro MUI_LANGUAGE "SimpChinese"
!insertmacro MUI_LANGUAGE "English"

; Localized descriptions
LangString DESC_SecCore ${LANG_ENGLISH} "Core Agent Desk runtime, React desktop shell, and DeepSeek Harness bridge plugin."
LangString DESC_SecCore ${LANG_SIMPCHINESE} "Agent Desk 核心程序、React 桌面界面及 DeepSeek Harness 桥接插件。"
LangString DESC_SecDesktop ${LANG_ENGLISH} "Create a shortcut on your Desktop."
LangString DESC_SecDesktop ${LANG_SIMPCHINESE} "在桌面创建快捷方式。"
LangString MSG_DataPreserved ${LANG_ENGLISH} "Agent Desk has been uninstalled.$\r$\n$\r$\nYour rooms, history, and settings were preserved in:$\r$\n${USER_DATA_DIR}$\r$\n$\r$\nDelete that folder manually if you want to remove all local data."
LangString MSG_DataPreserved ${LANG_SIMPCHINESE} "Agent Desk 已卸载完成。$\r$\n$\r$\n您的房间记录与本机设置已保留在：$\r$\n${USER_DATA_DIR}$\r$\n$\r$\n如需彻底清除全部本地数据，请手动删除该目录。"

Function ResolveLaunchTarget
  ; Returns $R0 = target path, $R1 = shortcut show command (SW_SHOWMINIMIZED or SW_SHOWNORMAL)
  ${If} ${FileExists} "$INSTDIR\python\python.exe"
    StrCpy $R0 "$INSTDIR\Start Agent Desk React.cmd"
    StrCpy $R1 "SW_SHOWMINIMIZED"
  ${ElseIf} ${FileExists} "$INSTDIR\web\AgentDesk.exe"
    StrCpy $R0 "$INSTDIR\web\AgentDesk.exe"
    StrCpy $R1 "SW_SHOWNORMAL"
  ${Else}
    StrCpy $R0 "$INSTDIR\Start Agent Desk React.cmd"
    StrCpy $R1 "SW_SHOWMINIMIZED"
  ${EndIf}
FunctionEnd

Function LaunchAgentDesk
  Call ResolveLaunchTarget
  SetOutPath "$INSTDIR"
  ${If} $R1 == "SW_SHOWMINIMIZED"
    ExecShell "" "$R0" "" SW_SHOWMINIMIZED
  ${Else}
    ExecShell "" "$R0"
  ${EndIf}
FunctionEnd

Section "Agent Desk" SecCore
  SectionIn RO

  ; Clean previous runtime directories on in-place upgrade while leaving user data untouched
  RMDir /r "$INSTDIR\web"
  RMDir /r "$INSTDIR\dsh-bridge"
  RMDir /r "$INSTDIR\python"
  Delete "$INSTDIR\*.py"
  Delete "$INSTDIR\*.pyw"
  Delete "$INSTDIR\*.pyc"
  Delete "$INSTDIR\Start Agent Desk React.cmd"
  Delete "$INSTDIR\Start Agent Desk.cmd"
  Delete "$INSTDIR\install_dsh_bridge.ps1"

  SetOutPath "$INSTDIR"
  File /r "${STAGE_DIR}\*.*"
  File "/oname=$INSTDIR\icon.ico" "${ICON_FILE}"

  ; Start Menu shortcuts
  CreateDirectory "${START_MENU_DIR}"
  Call ResolveLaunchTarget
  SetOutPath "$INSTDIR"
  ${If} $R1 == "SW_SHOWMINIMIZED"
    CreateShortcut "${START_MENU_DIR}\${APP_NAME}.lnk" "$R0" "" "$INSTDIR\icon.ico" 0 SW_SHOWMINIMIZED
  ${Else}
    CreateShortcut "${START_MENU_DIR}\${APP_NAME}.lnk" "$R0" "" "$INSTDIR\icon.ico" 0
  ${EndIf}
  CreateShortcut "${START_MENU_DIR}\Uninstall ${APP_NAME}.lnk" "$INSTDIR\Uninstall.exe" "" "$INSTDIR\icon.ico" 0

  ; Write uninstaller and Add/Remove Programs metadata (per-user HKCU)
  WriteUninstaller "$INSTDIR\Uninstall.exe"

  ${GetSize} "$INSTDIR" "/S=0K" $0 $1 $2
  IntFmt $0 "0x%08X" $0

  WriteRegStr HKCU "${UNINSTALL_REG_KEY}" "DisplayName" "${APP_NAME}"
  WriteRegStr HKCU "${UNINSTALL_REG_KEY}" "DisplayVersion" "${VERSION}"
  WriteRegStr HKCU "${UNINSTALL_REG_KEY}" "Publisher" "${APP_PUBLISHER}"
  WriteRegStr HKCU "${UNINSTALL_REG_KEY}" "InstallLocation" "$INSTDIR"
  WriteRegStr HKCU "${UNINSTALL_REG_KEY}" "DisplayIcon" "$INSTDIR\icon.ico"
  WriteRegStr HKCU "${UNINSTALL_REG_KEY}" "UninstallString" '"$INSTDIR\Uninstall.exe"'
  WriteRegStr HKCU "${UNINSTALL_REG_KEY}" "QuietUninstallString" '"$INSTDIR\Uninstall.exe" /S'
  WriteRegDWORD HKCU "${UNINSTALL_REG_KEY}" "NoModify" 1
  WriteRegDWORD HKCU "${UNINSTALL_REG_KEY}" "NoRepair" 1
  WriteRegDWORD HKCU "${UNINSTALL_REG_KEY}" "EstimatedSize" "$0"
SectionEnd

Section "Desktop Shortcut" SecDesktop
  Call ResolveLaunchTarget
  SetOutPath "$INSTDIR"
  ${If} $R1 == "SW_SHOWMINIMIZED"
    CreateShortcut "$DESKTOP\${APP_NAME}.lnk" "$R0" "" "$INSTDIR\icon.ico" 0 SW_SHOWMINIMIZED
  ${Else}
    CreateShortcut "$DESKTOP\${APP_NAME}.lnk" "$R0" "" "$INSTDIR\icon.ico" 0
  ${EndIf}
SectionEnd

!insertmacro MUI_FUNCTION_DESCRIPTION_BEGIN
  !insertmacro MUI_DESCRIPTION_TEXT ${SecCore} $(DESC_SecCore)
  !insertmacro MUI_DESCRIPTION_TEXT ${SecDesktop} $(DESC_SecDesktop)
!insertmacro MUI_FUNCTION_DESCRIPTION_END

Section "Uninstall"
  ; Remove shortcuts
  Delete "${START_MENU_DIR}\${APP_NAME}.lnk"
  Delete "${START_MENU_DIR}\Uninstall ${APP_NAME}.lnk"
  RMDir "${START_MENU_DIR}"
  Delete "$DESKTOP\${APP_NAME}.lnk"

  ; Remove installed runtime files (preserve user data in %LOCALAPPDATA%\AgentDesk)
  RMDir /r "$INSTDIR\web"
  RMDir /r "$INSTDIR\dsh-bridge"
  RMDir /r "$INSTDIR\python"
  Delete "$INSTDIR\*.py"
  Delete "$INSTDIR\*.pyw"
  Delete "$INSTDIR\*.pyc"
  Delete "$INSTDIR\Start Agent Desk React.cmd"
  Delete "$INSTDIR\Start Agent Desk.cmd"
  Delete "$INSTDIR\install_dsh_bridge.ps1"
  Delete "$INSTDIR\icon.ico"
  Delete "$INSTDIR\Uninstall.exe"
  RMDir "$INSTDIR"

  ; Remove Add/Remove Programs registration
  DeleteRegKey HKCU "${UNINSTALL_REG_KEY}"

  ; Inform user that local data is preserved
  IfSilent skip_note
  ${If} ${FileExists} "${USER_DATA_DIR}\*.*"
    MessageBox MB_OK|MB_ICONINFORMATION "$(MSG_DataPreserved)"
  ${EndIf}
  skip_note:
SectionEnd
