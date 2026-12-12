; publikclip NSIS hooks (tauri.conf.json bundle.windows.nsis.installerHooks).
;
; The app keeps its speech models, its Python tools and the jobs in
; %USERPROFILE%\.publikclip (about 5 GB after the first run). Tauri's own
; "Delete the application data" box removed only %APPDATA% and %LOCALAPPDATA%
; folders, so 4.98 GB stayed behind with no word (blind test r2b, Windows).
; With the box ticked, remove that folder too. Never during an update.
!macro NSIS_HOOK_POSTUNINSTALL
  ${If} $DeleteAppDataCheckboxState = 1
  ${AndIf} $UpdateMode <> 1
    SetShellVarContext current
    DetailPrint "Removing $PROFILE\.publikclip (models, tools and jobs)"
    RMDir /r "$PROFILE\.publikclip"
  ${EndIf}
!macroend
