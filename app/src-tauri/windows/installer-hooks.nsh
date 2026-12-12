; publikclip NSIS hooks (tauri.conf.json bundle.windows.nsis.installerHooks).
;
; The app keeps its speech models, its Python tools and the jobs in
; %USERPROFILE%\.publikclip (about 5 GB after the first run). Tauri's own
; "Delete the application data" box removed only %APPDATA% and %LOCALAPPDATA%
; folders, so 4.98 GB stayed behind with no word (blind test r2b, Windows).
; With the box ticked, remove that folder too. Never during an update.
;
; 0.2.11 and older also wrote into the install folder while they ran (Python
; bytecode, and a 727 MB speech-emotion model under resources\pipeline).
; Those files are not in the uninstaller's list, so remove that folder on
; every real uninstall. It holds only app files, never the person's work.
!macro NSIS_HOOK_POSTUNINSTALL
  ${If} $UpdateMode <> 1
    RMDir /r "$INSTDIR\resources\pipeline"
    RMDir "$INSTDIR\resources"
    RMDir "$INSTDIR"
  ${EndIf}
  ${If} $DeleteAppDataCheckboxState = 1
  ${AndIf} $UpdateMode <> 1
    SetShellVarContext current
    DetailPrint "Removing $PROFILE\.publikclip (models, tools and jobs)"
    RMDir /r "$PROFILE\.publikclip"
  ${EndIf}
!macroend
