# FastDesktop

[По-русски](README.md)

**FastDesktop** is a local MCP plugin that connects any Model Context Protocol (stdio) chat client to your Windows desktop.

It works in two modes: **guide you on the live screen** with click-through highlights and callouts, or **act on your desktop directly**—fast, verified, and without wasting turns on blind screenshots. FastDesktop itself needs no account, cloud backend, API key, or subscription; you bring your own MCP client and model.

### Key capabilities

- **Windows UI Automation first.** In standard Windows apps, browsers, and editors, FastDesktop inspects the live accessibility tree by control name and properties instead of guessing coordinates from images.
- **Smart fallback for canvases, 3D tools, and games.** When an app does not expose UI controls (GPU/DirectX/OpenGL/canvas viewports), it automatically falls back to a marked screenshot with a coordinate grid, 1:1 region zoom, and local Windows OCR.
- **Interactive on-screen guidance.** Teaching mode draws a click-through ring around the target control and a callout bubble with a pointer that dodges your cursor and follows the window.
- **Atomic action batches with verification.** Combine typing, clicks, waits for window/UI state, `skip_if` guards, and post-action inspection in a single tool call.
- **Background window access.** Where an application supports it, FastDesktop can capture or click an inactive window without stealing focus or moving your physical mouse.
- **Reusable recipes.** Save a successful multi-step sequence under a name and replay it in seconds.
- **Safety and local control.** Physical `Esc` pauses input immediately, password fields are redacted before any screenshot is returned, and the helper listens only on `127.0.0.1` with token + HMAC verification.

### Architecture

FastDesktop runs as a thin stdio MCP server (`server.py`) backed by a local Windows helper daemon (`daemon.py` on `127.0.0.1:17984`) handling UI Automation, input, overlays, window capture, and local Windows OCR (`ScreenText.exe`, source in `ScreenText.cs`). No administrator privileges are required.

## Learn on the actual screen

> “Show me where to confirm this order. Let me click it myself.”

A ring marks the control, and a callout points at it. Click through the ring, or ask for one instruction at a time. Multiple hints are numbered. Close one with × or dismiss the guides with Esc. Ask for English or Russian and the chat can preserve the original button names in a different interface language.

![Two English callouts under the Confirm and Review buttons.](docs/guide-en.png)

## Let the chat act

- **Read a form.** Ask which controls are available. FastDesktop reads names and values that the app exposes through Windows UI Automation.
- **Enter and check text.** Ask to fill a named field and read it back. The plugin can combine input and verification in one tool call.
- **Work with a canvas.** Ask for a marked screenshot or a close-up of a small toolbar when an app does not expose useful control names.
- **Keep working in another window.** Some applications support background capture and clicks. Other applications require the foreground. Ask the chat to check the result before continuing.
- **Repeat a routine.** Save a successful sequence of actions under a name. Test it again when the interface changes.

## Install

1. Install 64-bit [Python for Windows](https://www.python.org/downloads/windows/) (3.13 or 3.14). Clone this repository (`git clone https://github.com/DonSmirelo/FastDesktop.git`) or download and extract the ZIP archive into a permanent folder under your user account.
2. Run `setup.cmd`. It downloads the Python dependencies into that folder and generates `mcp-settings.json` with paths specific to your machine.
3. Add the `fast-desktop` entry to your client's MCP settings. For the Codex CLI, use the `codex mcp add` command printed by setup. If this name is already in use, check which installation it points to first.
4. Reconnect MCP or start a fresh chat. Open a simple window and ask for a callout on a named button.

To select the default callout language in the client configuration, set `FASTDESKTOP_LANGUAGE` to `en` or `ru`. The chat can override it for one guide. Otherwise callouts follow their text, with the Windows UI language as a fallback. The repository includes DejaVu Sans as a fallback for Latin and Cyrillic. No fonts are installed into Windows.

The same setting selects the status panel labels and time unit. After changing it, disconnect the clients, run `stop.cmd` and reconnect. Text supplied by your chat keeps its original language.

## Stop and privacy

Press physical Esc during an active input sequence to interrupt it. The client is instructed to ask before resuming. Closing a guide or pausing input does not undo actions already completed in the app.

FastDesktop communicates with its helper on the local computer. Screenshots, window text and tool results go back to your MCP client and may be sent to its model provider. Optionally set `FASTDESKTOP_PROTECTED_TITLES` to a comma-separated list of window title or domain substrings to block capture and input on matching windows. A connected client can also use the clipboard, start programs and write files with your user permissions. Use a trusted client and one desktop operator at a time.

Disconnect active clients and run `stop.cmd` to stop the helper. To uninstall, remove the MCP registration and the plugin folder. Saved routines and local state live in `%LOCALAPPDATA%\FastDesktop\state`.

## License

Code is licensed under the [MIT License](LICENSE). Bundled DejaVu Sans fonts in `fonts/` are covered by [fonts/LICENSE_DEJAVU](fonts/LICENSE_DEJAVU).
