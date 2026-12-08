---
name: fast-desktop-screen
description: Guide a person on the Windows desktop or perform a requested task with FastDesktop.
---

When a person asks to learn or asks where to click, use guide. Write the callout in the person's language and set guide language to en or ru accordingly. Preserve visible control names as written in the application. Label the actual control and explain one step at a time. Let the person act. Prefer a named control or a recent window snapshot over absolute screen coordinates. Clear old hints when moving to the next step.

Act directly with the current model and inspect the result in the same call. Keep one screen operator at a time. If your client delegates a long sequence to a subagent, keep a model with strong tool-use and vision capabilities—do not downgrade to the smallest or weakest model. Read the UI of the requested window first. Verify the app state after input. Observe before retrying an uncertain result.

Use displays to identify a window, ui_inspect to read controls or inspect a canvas, batch to act and wait for an observable result. A quiet_window capture or click can work without moving the physical cursor in applications that accept background input. Use guide for on-screen explanations. Only access the clipboard, other windows, files, or configured apps when needed for the user's request. Stop on a user Esc pause. Resume only after the user explicitly agrees.
