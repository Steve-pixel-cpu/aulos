; NSIS post-install hook:
; On upgrade/reinstall, Tauri's default CreateOrUpdateDesktopShortcut sees the
; existing shortcut target ($INSTDIR\aulos.exe) unchanged and returns early,
; leaving Windows Explorer's iconcache_*.db pinned to the old icon bitmap.
; Re-creating existing shortcuts with an explicit version-synced .ico resource
; and notifying Shell32 forces immediate Desktop & Start Menu icon refresh.
!macro NSIS_HOOK_POSTINSTALL
  ${If} ${FileExists} "$DESKTOP\${PRODUCTNAME}.lnk"
    Delete "$DESKTOP\${PRODUCTNAME}.lnk"
    CreateShortcut "$DESKTOP\${PRODUCTNAME}.lnk" "$INSTDIR\${MAINBINARYNAME}.exe" "" "$INSTDIR\resources\app-icon.ico" 0
    !insertmacro SetLnkAppUserModelId "$DESKTOP\${PRODUCTNAME}.lnk"
  ${EndIf}
  ${If} ${FileExists} "$SMPROGRAMS\${PRODUCTNAME}.lnk"
    Delete "$SMPROGRAMS\${PRODUCTNAME}.lnk"
    CreateShortcut "$SMPROGRAMS\${PRODUCTNAME}.lnk" "$INSTDIR\${MAINBINARYNAME}.exe" "" "$INSTDIR\resources\app-icon.ico" 0
    !insertmacro SetLnkAppUserModelId "$SMPROGRAMS\${PRODUCTNAME}.lnk"
  ${EndIf}
  System::Call 'shell32::SHChangeNotify(i 0x08000000, i 0x0000, p 0, p 0)'
  ExecWait '"$SYSDIR\ie4uinit.exe" -show'
!macroend
