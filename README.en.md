# FastDesktop

[По-русски](README.md)

**FastDesktop** is a fast, local **Computer Use** replacement for Windows that works **with any AI model or chat client** supporting MCP (stdio)—cloud or local, whichever model and app you prefer. The plugin itself needs no account, subscription, API key, or cloud backend.

Instead of relying on slow, provider-locked screenshot loops, FastDesktop reads native Windows UI controls first, batches multi-step actions into a single call, can **guide you with on-screen callouts over live apps**, or **act directly** and verify the result.

### What it can do

- **Guide you on the live screen.** Draws a click-through highlight ring around the right button or field plus a callout with a pointer that dodges your cursor and follows the window.
- **Act in apps and verify results.** Finds buttons and inputs, types text, clicks, waits for window or UI changes, and checks that the action actually succeeded—all in a single step instead of dozens of slow screenshots.
- **Handle both standard apps and 3D / canvases / games.** In normal Windows apps and browsers, it reads native UI Automation controls directly for speed and accuracy. For canvas, GPU/DirectX/OpenGL tools, and games, it automatically switches to a grid-marked screenshot, 1:1 region zoom, and local Windows OCR.
- **Work in the background without stealing your mouse.** Where an app supports it, FastDesktop can inspect or click another window without switching focus or moving your physical cursor.
- **Save routines as reusable recipes.** Turn a successful sequence of steps into a named recipe and replay it in seconds with zero extra model turns.
- **Stay strictly under your control.** Pressing physical `Esc` pauses input immediately, password fields in `ui_inspect` and `quiet_window` are redacted before the image leaves the helper, windows matching `FASTDESKTOP_PROTECTED_TITLES` are blocked across all captures and actions, and everything runs locally on `127.0.0.1`.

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
