# Changelog

## Unreleased

## 1.9.1

### Fixed

- **Prevent conflicting edits across tabs.** ACE now keeps only one active coding or review tab per project at a time, so edits in two open tabs can no longer overwrite each other.
- **No more fading while saving.** The page stays clear and clickable while ACE saves your coding, instead of dimming and ignoring clicks after every action.
- **Text size and width controls.** The **Aa** menu keeps working after you edit the codebook.
- **Creating codes while the codebook loads.** Pressing Enter in the codebook search box before loading finishes now creates the code instead of being ignored.
- **Remove last import.** The button now works as soon as it appears.

## 1.9.0

### Added

- **Simpler project setup.** Pick a save location once when starting a project to go straight to importing sources. You can also jump back to the summary or start coding anytime.
- **Drag to open.** Drag an `.ace` file onto the home screen to open it.
- **Markers for coded sentences.** Coded sentences now show colour dot(s) in the left margin. Hover over a dot to highlight that sentence and see its code.
- **Not used agreement status.** Codes that nobody applied are now labelled **Not used** instead of **Reliable**, and each code shows how much text was actually coded.

### Changed

- **Cleaner look and colours.** Refreshed the home and import screens, muted the keyboard shortcut badges, and spread new code colours across distinct hues so highlights are easier to tell apart.
- **Tidier highlights.** Highlights share a consistent height with rounded corners, and coding neighbouring sentences with the same code joins them into one highlight.
- **Full folder structure in codebook exports.** Exporting and reimporting a codebook with nested folders now keeps the whole folder tree intact.
- **Much larger CSV imports.** Long transcripts and long code definitions now import without hitting the old size limit.
- **Faster across the app.** Importing large spreadsheets, coding, wording cues, reviewing coded text, exporting, and checking agreement all involve less waiting.

### Fixed

- **Agreement verdicts.** Stopped the overall result from claiming strong agreement when individual codes do not have enough coding behind them.
- **Excel imports.** Time, date, and duration columns now import properly instead of failing at the end.
- **Codebook CSV edge cases.** Duplicate column headings are caught before anything gets dropped, and very large codebooks export cleanly.
- **Editing and multi-window safety.** Stopped undo, redo, and simultaneous folder moves from creating broken links or loops when the same project is open in two windows. Audit edits typed while a save is still finishing are also kept.
- **Duplicate spreadsheet rows.** Identical CSV rows are skipped automatically instead of doubling up.

## 1.8.0

### Changes

- **Folder imports:** review the files and import outcomes before confirming a folder import.
- **Codebook CSV import:** optionally map a colour column to retain code colours, including when reimporting an exported codebook.
- **Source navigation:** move between coding sources in place without reloading the page or resending an unchanged source map on every move; reuse sentence boundaries when revisiting long sources.
- **Spreadsheet imports:** show rows scanned while preparing the preview and processed-row progress during import; allow cancelling either step before adding sources from that batch.
- **Audit review:** print the currently shown excerpts, including active source and text filters, without the editing controls.
- **Packaged checks:** smoke-test shipped macOS and Windows launchers, servers, and native file-picker dependencies before publishing builds; verify that servers from the previous and new Windows installers can run alongside each other.

### Fixes

- **Project creation:** preserve the successful project when two attempts try to create the same file.
- **Import removal:** prevent an old “Remove last import” button from deleting data in another project or a newer import.
- **Audit codebook menu:** keep unsaved code details when viewing the current code, and ask before discarding them when opening another code.
- **Dependencies:** update AnyIO to 4.14.2 to address reported security vulnerabilities.
- **Source imports:** keep CSV labels and coding text exactly as supplied, reject duplicate column headings and extra values, and make sources from later imports immediately codable.
- **Large spreadsheet imports:** stream rows with bounded previews, keep preview loading responsive, and reject previews whose source file has changed.
- **Agreement files:** preserve source identity across project copies and open read-only project paths containing URI characters or Windows network shares correctly.
- **Multiple projects:** keep separate browser sessions for project runtimes opened on different local ports.
- **Desktop continuity:** keep Quick resume and layout settings across desktop runtimes on different local ports, with first-use migration from browser settings and safe handling of concurrent changes.
- **Source resume:** share the last viewed source for each project file and coder across desktop runtimes without mixing copied projects. Older browser positions keyed only by project ID reset once because they cannot be assigned safely to one file.
- **Local startup:** report an occupied port without stopping another process or ACE runtime, and retain a bounded launcher failure record with safe categories and limited dependency or disk-full details.
- **Windows packages:** extract each bundled server launch into a unique temporary directory so installed versions can run at the same time.
- **Template safety:** restore safe JSON escaping when inserting project data into HTML.
- **Codebook imports:** undo imported codes and folders without removing pre-existing folders, and show how many codes were actually added.
- **Codebook file picker:** keep one picker open at a time when Import is chosen repeatedly.
- **Audit codebook imports:** open the mapped CSV preview from the audit view and keep audit shortcuts from interfering with the import dialog.
- **Annotation exports:** preserve exact selected spans and memos, including every memo and the source whitespace in merged exports.
- **Coding text:** keep selections and highlights aligned with emoji-containing source text, and keep the source map usable in short windows.
- **Multi-line highlights:** fill the gaps between wrapped highlighted lines while keeping paragraph spacing clear.
- **Narrow coding windows:** provide a visible way to reach the codebook and applied codes while keeping an open source note in view.
- **Source notes:** retain unsaved drafts after failed or overlapping saves.
- **Codebook sidebar:** retain annotation counts, the cut marker, collapsed folders, and keyboard position when the tree redraws; keep focus on a visible folder when the focused code moves into a collapsed one. When an attempted code creation matches a code in a collapsed folder, expand that folder and focus the existing code.
- **Cut codes:** keep a code available to paste while its folder is collapsed; clear the cut only when a refreshed codebook confirms that the item was removed.
- **Codebook order:** restore the saved order after a failed drag or keyboard move instead of leaving a misleading unsaved arrangement; when a delayed keyboard move fails, keep the current focus and any inline rename draft.
- **Codebook editing:** warn when another ACE tab is open so edits in separate tabs do not silently overwrite one another; prevent renaming while source navigation is in progress.
- **Agreement results:** sort columns and expand guidance with the keyboard, with sort direction announced to assistive technology.
- **Audit review:** keep rapid code navigation on the latest selection and make shortcut help visible in the header.
- **Audit layout:** resize the codebook with the keyboard, using the same divider behaviour and saved width as the coding screen.
- **Coding controls:** keep source actions visible while scrolling, show flag and note state on the source map, and avoid redrawing every sentence after annotation-only actions or same-source annotation undo and redo.
- **Large coding projects:** update only affected source and code counts after annotation changes, and reuse project-wide navigation data until the project changes in this or another runtime.
- **Long highlights:** keep highlight painting responsive across sources with many text lines.
- **Codebook actions:** make context menus keyboard accessible, show the create-code shortcut, warn before turning a code into a folder, keep the codebook visible during chord shortcuts, and keep the colour picker within the window.
- **Code suggestions:** keep suggested code cues visible after an unrelated folder redraw and restore them when clearing the codebook filter.
- **Chord shortcuts:** keep matching key hints and their count accurate when folders redraw the codebook, and apply a code inside a collapsed folder by its two-key shortcut.
- **Codebook shortcuts:** keep single-key labels, accessible shortcut descriptions, and applied codes in sync after filtering or sidebar refresh; leave the existing folder alone if creating a nested folder fails.
- **Codebook navigation:** keep Ctrl+Home and Ctrl+Right from moving focus, preserve source focus after returning from the tree, and prevent Ctrl/Command+Enter from applying a code; ordinary tree keys still work.
- **Codebook keyboard moves:** apply modified-arrow moves to the row that received the shortcut, even if focus shifts during the keypress.
- **Codebook focus:** return focus to a code after changing its colour and start renaming a newly wrapped folder without an extra click.
- **Audit codebook focus:** keep keyboard focus on the viewed code when opening the audit view, and return to the focused code or folder after moving through its review panels.
- **Audit details:** keep a failed sidebar edit from showing an unrelated error in the code details editor while its save is waiting.
- **Queued codebook changes:** keep create and save indicators accurate while requests wait, and show newly created or imported codes in the live sidebar when those requests finish.
- **Codebook errors:** keep the coding screen and sidebar intact if another tab creates the same code or folder, show the saved name and an error when a rename fails, and give visible feedback when colour changes, deletions, moves, pastes, folder edits or imports fail.
- **Audit codebook:** confirm context-menu deletion of the currently viewed code or a folder.
- **Shortcut help:** explain two-letter code shortcuts, unify help dialogs, and clarify that applying a code stays on the current sentence.
- **Agreement results:** identify coder and file provenance and clarify pooled results and pairwise differences.
- **CSV exports:** stream large exports without blocking other requests.

## 1.7.0

### Changes

- **Imported column headings:** spreadsheet imports with several text columns now keep the imported column headings as section headings in the coding view, so each column's start stays visible and the heading text can be coded like other units.
- **Import mapping review:** kept your chosen source-label and text-column selections when the import preview updates, so changing one choice no longer resets the others.
- **Coding shortcuts:** docked the keyboard-shortcut legend at the foot of the coding view and added a matching shortcut strip under the codebook, so the main actions stay visible without covering the text.

### Fixes

- **Project safety:** rejected project files created by newer ACE schemas and made replacement-project failures preserve the original file.
- **Concurrent coding:** serialised overlapping annotation merges so two tabs cannot create conflicting active ranges.
- **Source imports:** committed spreadsheet and folder imports atomically, kept concurrent duplicate checks consistent, and rejected labelled content with a blank source name.
- **Existing spreadsheet imports:** recovered column headings for projects imported before this release when the row layout makes them unambiguous, leaving other projects unchanged.
- **Excel imports:** read each sheet's actual contents instead of trusting stale `.xlsx` dimension metadata, so rows hidden by producers such as Microsoft Forms are no longer skipped.
- **Server shutdown:** removed the false `KeyboardInterrupt` traceback after a successful Ctrl-C or packaged shutdown.
- **Dependencies:** refreshed locked runtime packages and release metadata after dependency security updates.
- **Project switching:** kept last-viewed source position separately for each project, so opening a new project now starts from its first source instead of inheriting another project's position.

## 1.6.1

### Fixes

- **Quick Resume:** dismissing the latest project now clears Quick Resume instead of revealing an older entry.
- **Launcher shutdown:** the launcher now shuts down its server gracefully so ACE can complete cleanup and remove SQLite sidecar files.

## 1.6.0

### Changes

- **Coded-text audit view:** made the review/edit switch more visible and documented how to update a code name, folder, or dictionary definition while reviewing excerpts.

### Fixes

- **Audit metadata saves:** serialised overlapping name, folder, and definition updates, kept rejected drafts editable with accessible error feedback, and made combined name-and-definition changes undo or redo as one atomic action.

## 1.5.0

### Changes

- **Wording cues:** added an optional local text-matching aid that can lightly mark codebook rows whose names or definitions overlap with the focused sentence. Cues use SQLite FTS5/BM25 ranking locally and do not apply codes or use an AI/cloud service.

## 1.4.3

### Fixes

- **Coding shortcuts:** made the inline legend show the core keyboard actions for applying codes, deleting, opening notes, viewing coded text, and help.
- **Codebook search:** removed the remaining internal slash-command wording so `/folder` stays ordinary search/create text while `Shift+Enter` remains the folder shortcut.
- **Source notes:** added brief saved feedback after note autosave and labelled the note drawer with the current source.
- **Sentence delete:** made `X` report when there is no code on the focused sentence instead of refreshing silently.
- **Source navigation:** made `Shift` + arrow navigation say when you are already at the first or last source.
- **Sidebar resizing:** made the main codebook splitter reachable and adjustable from the keyboard.
- **Imports:** made codebook CSV import handle common spreadsheet encodings and replaced raw import errors with clearer guidance.
- **Agreement exports:** replaced expired CSV export errors with a recovery screen that points back to agreement setup.

## 1.4.1

### Fixes

- **New project setup:** cleared the selected folder after a project-name conflict when choosing another folder, so the stale conflicting path cannot be submitted again.
- **Agreement results:** made insufficient-data verdicts show the actual number of coded positions and the 50-position threshold.

## 1.4.0

### Changes

- **Codebook import:** redesigned the import review so the column choices are easier to check before bringing a codebook into a project. ACE still guesses the code, folder/group, and definition columns, but the screen now makes it clearer that these are columns from your file.
- **Keyboard setup flows:** made the agreement file picker and new-project screen usable from the keyboard. You can move through the setup controls with arrow keys, choose files from the agreement page, remove selected files, and compute agreement without reaching for the mouse.
- **Website guide:** tightened the first steps in the guide so new users are pointed to the install page before the quick-start workflow.

### Fixes

- **Landing page navigation:** restored the User guide link to the front-page arrow-key cycle.
- **Agreement file review:** made Delete and Backspace ignore file rows without a valid row index instead of treating them as the first selected file.

## 1.3.0

### Changes

- **Applied codes sidebar:** made the right-side applied-codes panel collapsible. When it is closed, a compact rail still shows the applied codes and stays current as codes are added or removed.
- **Coding shortcuts:** added keyboard support for opening and closing the applied-codes sidebar without disrupting the existing source, codebook, and applied-code shortcuts.
- **Undo navigation:** source navigation through ACE controls, including the source grid, now sits in the undo/redo sequence, so coding and source jumps can be walked back in order.

### Fixes

- **Browser history:** kept browser Back/Forward separate from ACE undo, while making source-history entries point at explicit source indexes.

## 1.2.0

### Changes

- **Codebook sidebar:** unified the coding and coded-text audit sidebars around the same Headless Tree codebook, with mode-specific keyboard behaviour for applying, browsing, renaming, and editing codes.
- **Keyboard coding workflow:** simplified source/codebook navigation and made no-match codebook search states expose direct create-code and create-folder actions that are reachable by keyboard.
- **Coded-text audit view:** added audit-safe codebook editing, undo/redo handling, current-code fallback after delete, and faster in-place switching between viewed codes.
- **Project setup:** moved new-project creation to a minimal focused screen and kept recent-project resume, open-project, and tools actions clearer on the front page.
- **Agreement workflow:** added a review step for selected files and preserved browser back/forward behaviour around review, compute, stale results, and errors.
- **Codebook drag and drop:** restored native drag previews and clearer insertion/folder drop affordances for code and folder moves.

### Fixes

- **Exports:** corrected ACE export handling so exported annotation spans and source notes better match the saved project data.
- **Slash search:** removed the old `/folder` command behaviour so slash-prefixed text is treated as normal code search/create input.

## 1.1.3

### Changes

- **Codebook import:** added a compact column-mapping dialog so CSV codebooks can use flexible column names, include optional folders, and import read-only dictionary definitions.
- **Code definitions:** imported dictionary definitions now appear as hover and focus help in the codebook without making the definitions editable.
- **Project setup:** made the new-project flow a focused screen with a back control instead of leaving the front-page project links active.

### Fixes

- **First-code prompt:** clarified that slash commands such as `/code` are needed when creating a code from the empty codebook prompt.

## 1.1.2

### Changes

- **Codebook maintenance:** removed the old headless-tree spike harness now that the production codebook tree is covered by app-level tests.
- **Brand assets:** refreshed the packaged brand assets.

### Fixes

- **Internal cleanup:** removed stale audit and import paths that were no longer used by the app.

## 1.1.1

### Changes

- **Coding text width:** added presets for adjusting the coding text column width.
- **Codebook sidebar:** made the headless-tree sidebar the only codebook sidebar path, removing the old fallback implementation.
- **Coding and review polish:** improved codebook navigation, shortcut feedback, undo stability, agreement summaries, and setup keyboard handling.

## 1.1.0

### Changes

- **Applied codes display:** removed applied-code labels from the coding text itself so the reading surface stays cleaner.

### Fixes

- **Codebook rename:** kept inline codebook renaming editable instead of dropping focus during rename.

## 1.0.0

### Changes

- **Desktop app:** replaced the embedded Tauri webview shell with a browser-launcher desktop app backed by a local ACE server.
- **Codebook folders:** added nested folders, code-to-folder conversion, clearer folder labels, and the headless-tree sidebar foundation.
- **Desktop coding controls:** improved packaged-app coding controls and macOS picker flows.
- **Release packaging:** added install documentation, licensing, and a more reliable desktop release workflow.

### Fixes

- **Recent project link:** dismissed recent-project links now stay hidden on the landing page.

## 0.15.0

### Changes

- **Coding text size:** added a subtle `Aa` control for changing only the main coding text size.
- **Coding scrollbar:** moved long-text scrolling to the coding text panel so the scrollbar sits before the applied-codes column.

### Fixes

- **Mac folder imports:** the desktop app now uses Tauri's native folder picker for folder imports instead of routing the picker through the Python sidecar.
- **Mac project pickers:** New project and Open existing now use Tauri's native pickers instead of the Python sidecar picker path.
- **Mac folder import completion:** folder imports now accept Tauri file URIs and reliably advance to the imported-files review screen.
- **Mac app quit:** the desktop sidecar now shuts down if the Tauri wrapper exits, preventing orphaned ACE servers on port 18080.
- **Recent project link:** dismissing the last-opened project on the front page now hides the resume link immediately.

## 0.14.7

### Fixes

- **Project setup:** existing-project warnings now open as a centred overwrite dialog instead of appearing below the page.
- **Import flow:** matched the import choice and completion screens to the approved redesign mockup.
- **Folder import preview:** kept the random sample browser as the main review surface after importing text files.

## 0.14.6

### Changes

- **Data import workflow:** simplified import choice screens so spreadsheet and folder imports start from direct native pickers.
- **Spreadsheet mapping:** replaced the old ID/Text role buttons with a three-column source label, text-to-code, and source preview layout.
- **Multi-column text imports:** selected text columns now combine into one labelled source per row instead of creating separate suffixed sources.
- **Folder import preview:** refreshed the imported-file preview browser and clearer random-sample refresh control.

### Fixes

- Native spreadsheet imports no longer delete the original file after import.

## 0.14.5

### Changes

- **Applied codes timeline:** moved applied codes into a persistent right-side timeline panel with compact rows, colour markers, and text-preview highlighting.
- **Notes drawer overlay:** the source note drawer now opens over the applied-codes panel so the right column keeps a stable footprint.
- **Coded-text selection polish:** the coded-text view now uses the same selected-code styling as the coding sidebar.

## 0.10.0

### Features

- **Keyboard-centric sidebar:** ARIA treeview with roving tabindex, arrow key navigation, Tab zone cycling (text → header → search → tree), Enter to apply codes, F2 to rename, Alt+arrows to indent/reorder, drag-and-drop for codes and groups
- **Top bar redesign:** ACE wordmark with subtitle over sidebar column, source name centred over text panel, clickable flag toggle with toast feedback, ? help button
- **Agreement overhaul:** streamlined flow (choose files → auto-compute → results), pooled overall computation, expanded pairwise metrics, minimalist tables with interpretation labels, bib-backed references, raw data CSV export for R/Python reproducibility
- **Codebook CSV import:** "Codebook ▾" sidebar menu with Import/Export, native file picker, sidebar-style preview dialog with new/exists badges, empty state link
- **Apply codes from sidebar:** click a code row or Enter on first search match to apply to focused sentence, with filter auto-clear and focus return

### Fixes

- CapsLock keyboard shortcut compatibility
- Focus restoration across HTMX sidebar swaps
- Search bar events bubble correctly for document-level listeners
- Flag toggle preserves header focus state across OOB swaps
- Agreement Overall metric now pooled (was misleading macro-average)

## 0.9.0

### Features

- **Codebook CSV import:** sidebar menu, native file picker, preview dialog
- **Apply codes from sidebar:** click code row, Enter on first search match, filtered ↓ navigation fix

## 0.8.0

### Features

- **Inter-coder agreement overhaul:** streamlined choose-files → auto-compute → results flow, pooled overall, expanded pairwise metrics, minimalist tables with interpretation labels, raw data CSV export, bib-backed references

## 0.7.0

### Features

- **Top bar redesign:** ACE wordmark with subtitle, source name centred, clickable flag toggle, ? help button

## 0.6.0

### Features

- **Keyboard-centric sidebar:** ARIA treeview with roving tabindex, arrow key navigation, Tab zone cycling, keyboard tree operations
- **Focus underline:** simple underline for focused sentence (no outline box)
- **Text panel:** 72ch max-width, centred

## 0.5.0

### Features

- **Bottom code bar:** sticky bar showing applied codes as coloured text chips with flash-highlight on click
- **Simplified sidebar:** single collapsible tree view, removed tabs
- **Source nav:** moved into text panel as breadcrumb line
- **Font size bump:** 10px→11px, 11px→12px for accessibility
- **Sidebar width:** saved and restored before CSS loads (no layout glitch)

## 0.4.0

### Features

- **CSS Custom Highlight API:** seamless cross-sentence annotation highlights
- **Margin panel:** positioned annotation cards with overlap grouping and click-flash
- **Centred navigation:** nav cluster centred in header bar

## 0.3.0

### Features

- **Highlighter-pen backgrounds:** seamless merged highlights replacing underlines
- **Resume last source:** coding page reopens to last viewed source

## 0.2.0

### Features

- **Direct manipulation:** inline rename (double-click), click-dot colour picker, drag-and-drop reorder via SortableJS
- **Delete confirmation:** double-press Delete, Move Up/Down, Move to Group
- **Removed management mode:** all code operations are now inline (no gear button/menus)

## 0.1.2

### Features

- **Search/create input:** filter codes by typing, Enter to create new code
- **Group management:** inline "New group" action, ungrouped codes section
- **Source navigation:** arrow left/right to navigate sources (Shift = jump 5)
- **Auto-merge:** adjacent sentences coded with same code merge automatically

### Fixes

- Sentence focus restoration after HTMX swaps
- Borderless search input until focused

## 0.1.1

### Changes

- Removed code tooltip, annotation click popup, and metadata tags

## 0.1.0

First release of ACE (Annotation Coding Environment).

### Features

- **Project management:** create, open, and resume `.ace` projects from the landing page
- **Source import:** import text sources from CSV files with column mapping
- **Annotation coding:** select text and apply codes with click or keyboard shortcuts (1–9, 0, a–z)
- **Codebook management:** create, rename, recolour, delete, and reorder codes via drag-and-drop
- **Grouped codes:** organise codes into collapsible groups; manage via "Move to Group" menu or CSV import
- **Code import/export:** import codes from CSV (`name,group` columns) with preview dialog; export codebook to CSV
- **Inter-coder agreement:** compute Krippendorff's alpha, Cohen's/Fleiss' kappa across multiple `.ace` files
- **Source navigation:** visual grid overview of all sources with density indicators and keyboard navigation (Alt+←/→)
- **Undo/redo:** undo and redo annotation actions
- **Header bar:** CSV export of all annotations, coder name management
- **Resizable code bar:** adjustable splitter between code list and source panel
