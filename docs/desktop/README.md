# ThinkTUI Planning Studio for Linux

```bash
uv run --extra desktop thinktui-desktop
```

On Linux x86-64, you can also download `thinktui-desktop-*-linux-x86_64.tar.gz` from [GitHub Releases](https://github.com/jrodarte/pairwise_comparison_ranking/releases), extract it, and run `./thinktui-desktop/thinktui-desktop`. The standalone bundle includes Python and Qt but still uses your Linux graphics and system libraries.

The optional Qt dependency is not required by the terminal app. For an installed copy, run `uv tool install '.[desktop]'` from the repository and use `thinktui-desktop`. If the executable is already on the graphical session's `PATH`, copy [`thinktui.desktop`](thinktui.desktop) to `~/.local/share/applications/` to add it to your app launcher. If Qt cannot load the X11 backend, install your distribution's XCB runtime libraries (on Debian/Ubuntu, check `libxcb-cursor0`).

The desktop and terminal clients use the same SQLite workspace. No conversion or import is needed. Use `thinktui-desktop --database /path/to/sandbox.db` to open an isolated workspace. Avoid editing the same worksheet in two windows simultaneously; an outdated editor cannot overwrite a newer save.

![Project canvas with the route preview and docked AI co-planner](planning-studio.png)

## From question to decision

1. **Frame.** Write the decision or question first. The project name is optional if you give a question. The question autosaves and pre-fills new analyses. **Refine with AI** offers editable text without replacing your question unless you approve it.
2. **Explore.** Choose what you need to do and preview the suggested route. Start the route, pick one recommendation, or search the full library. The route creates only one draft. On return, **Next action** resumes an open draft first. If none are open, it offers a pending handoff before revisiting a completed analysis.
3. **Review.** Validate guided steps or fill a worksheet, then review the locally calculated results. Mark the analysis reviewed when ready. You can challenge it, preview or export a brief, or approve the next handoff after seeing exactly what is copied. Linked analyses are snapshots of inputs, not live dependencies.

## Where to find features

| Capability | Desktop location |
| --- | --- |
| Resume, rename, duplicate, move, delete; append-only field history | Overview, project canvas, **Manage analyses**, **History** |
| Full 40-method catalog, eight rule-based goals and linked routes, planning coverage checklist | **Method library**, project canvas, **Recommended follow-ups** |
| Weighted Matrix, AHP, ACH, Forecast Journal and Scenario Planning | Guided worksheet steps; the Matrix has editable rows, bulk paste and a score grid. Changes to judged labels go through a mapping dialog. ACH, Scenario Planning, and Forecast Journal can discard an unfinished step after confirmation and return to review without losing saved records. ACH can also review still-valid evidence after hypothesis remapping. |
| Pairwise Ranking and Issue Tree | Native comparison controls with skip/undo; expandable branch tree with add root/child/sibling, rename and confirmed subtree removal. |
| Key Assumptions Check and Premortem | A risk-ranked worksheet navigator lets you jump to or remove a selected entry and expand its full wrapped text. It ranks rated entries locally and keeps unrated drafts visible below them without reordering the saved rows. |
| Decision Journal and other catalog methods | Schema forms with collapsible sections, repeatable rows, field help, reference choices and review. Use **Refresh linked labels** after editing names that feed another field. The journal lists due reviews; it does not send external notifications. |
| Example inputs, change-of-mind tests, direct data editing | **See example** opens an isolated editable practice worksheet. Carried-over practice inputs cannot count as reviewed work, start a handoff, or appear in a Markdown decision brief. Replace the example observations, source claims, and judgments, or use **Discard practice inputs** to clear the worksheet while keeping its framing, notes, and links. JSON exports preserve the practice marker. **Details** holds the change-of-mind test and private notes; **Advanced JSON** is available for raw input. |
| Reuse labels from earlier analyses, compare matrix sensitivity, approve next step | Context actions in the relevant worksheets and **Review**. Each sensitivity analysis copies the chosen pair and current weights/scores. |
| Markdown briefs, analysis JSON, portable project JSON | **Review → Preview decision brief** or **Export…**; **File → Import/Export project snapshot**. Exports never overwrite an existing file. |
| Themes, all provider presets, model discovery, connection tests, supported thinking levels, official CLI auth | **Settings**. API keys go to the OS keyring or stay in memory. For subscriptions, finish the vendor's login in the terminal/browser, then test the connection. |

The desktop uses native scrolling, keyboard focus, clipboard and file dialogs rather than reproducing terminal pane shortcuts and Vim bindings. The co-planner and analysis AI tools share one resizable dock. Complex worksheets still use schema-based forms; there is not a bespoke visual editor or chart for every method. The original PairRank CLI is separate and unchanged.

## AI and privacy

Use the dock to co-plan, challenge a worksheet, or explain local results. **Explain results** also teaches what inputs are missing when there is no result yet. If a local calculation is still running, wait for it to finish and press **Ask** again. Use **Draft** beside a supported text field or **Suggest rows** to generate editable text. Only **Apply text draft** writes it into the worksheet. AI never writes numeric ratings, evidence, or decisions. Coach chat is scoped to the current project on desktop; optional approved memory is shared across projects. Requests have a visible sharing notice, destination and stop button. Private notes, audit events, keys, other projects' chats and unaccepted drafts are not sent. Read the [provider and subscription CLI caveats](../../README.md#terminal-interface) before using a hosted service.

**Auto** uses only local Ollama. Hosted providers require explicit consent for the configured destination. Model discovery and connection tests use only configuration and credentials, not your worksheet. All methods and project actions work with AI off.

| Shortcut | Action |
| --- | --- |
| `Ctrl+N` / `Ctrl+O` / `Ctrl+P` | New project / overview / method library |
| `Ctrl+S` / `Ctrl+E` | Save / export |
| `F6` / `F7` / `F8` | Advanced JSON / previous guided step / validate and advance |
| `F9` / `F10` / `F1` / `Ctrl+K` / `Ctrl+G` | Explain results or missing inputs / co-planner / settings / challenge / stop AI |

## Development

From a checkout, `./scripts/build-desktop.sh` builds the standalone Linux bundle in `dist/`. `uv build` builds a wheel and source distribution.

`uv run --extra desktop pytest tests/test_desktop.py` runs the native UI tests using Qt offscreen and fake AI. The desktop client lives in `src/thinktui/desktop_*.py`; it reuses the existing registry, guided workflow, calculations, storage, providers and reports. No schema migration is needed.
