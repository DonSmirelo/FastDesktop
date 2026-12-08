---
name: fast-desktop-screen
description: Guide a person on the Windows desktop or perform a requested task with FastDesktop.
---

When a person asks to learn or asks where to click, use guide. Write the callout in the person's language and set guide language to en or ru accordingly. Preserve visible control names as written in the application. Label the actual control and explain one step at a time. Let the person act. Prefer a named control or a recent window snapshot over absolute screen coordinates. Clear old hints when moving to the next step.

For an action on a ready screen, the current capable operator can act directly and inspect the result in that call. Delegate a longer sequence once when the client supports it and this helps. Keep one screen operator at a time. Read the UI of the requested window first. Verify the app state after input. Observe before retrying an uncertain result.

Use displays to identify a window, ui_inspect to read controls or inspect a canvas, batch to act and wait for an observable result. A quiet_window capture or click can work without moving the physical cursor in applications that accept background input. Use guide for on-screen explanations. Only access the clipboard, other windows, files, or configured apps when needed for the user's request. Stop on a user Esc pause. Resume only after the user explicitly agrees.
