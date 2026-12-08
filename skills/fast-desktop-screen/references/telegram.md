# Telegram Desktop (API-free automation)

Prefer the dedicated `telegram` MCP tool (`op`: `status`, `open`, `inspect_account`, `search`, `read`, `download`, `draft`, `send`) over raw coordinate clicking.

## Key Technical Facts (Telegram Desktop 7.x on Windows)
- **Window title is a zero-ms chat verifier:** `<chat> – (N)` (may have leading `(M) ` unread count and Unicode LRM `\u200e`). Always verify `active_chat` / `expect_chat` before writing or sending.
- **UIA vs Canvas:** Left chat list (`ListItem` + `DataItem`) and chrome buttons (`Main menu`, `Search`, `Search messages`, `Info`, `Chat menu`, `Add attachment`, `Write a message...`) are exposed via UIA. The message timeline, header online status, and Info sidebar are Qt-rendered — `telegram` uses cropped Windows OCR (`screen_text`) plus context-menu copy (`Copy Text` / `Copy Message Link`) for exact text.
- **Deep links (`tg://`):** Safe allowlisted navigation (`tg://resolve?domain=...`, `tg://privatepost?channel=...&post=...`, `tg://openmessage`, `tg://msg_url`). Never use `tg://login`, `tg://proxy`, `tg://settings`, or `tg://join`.
- **Fast file attachment:** Use `clipboard(mode="set_files", paths=[...])` (Win32 `CF_HDROP`) + `Ctrl+V` (built into `telegram(op="draft"|"send", files=[...], caption="...")`) instead of navigating file-open dialogs.
- **Saved Messages shortcut:** `Ctrl+0` (`telegram(op="open", target="saved")`).

## Safety Rules (Mandatory)
- **Draft-first by default:** Use `telegram(op="draft", target=..., expect_chat=..., text=..., files=..., caption=...)` to prepare a message or file upload and show the screenshot. Never press Send automatically outside Saved Messages.
- **Explicit confirmation to send:** `telegram(op="send", expect_chat=..., confirm_send=True)` must ONLY be called after explicit user approval (or when targeting Saved Messages).
- **Rate-limit hygiene for `inspect_account`:** Telegram rate-limits `tg://resolve?domain=...` (FloodWait). Keep `delay_sec >= 3.0` (hard floor `1.5s` + random jitter), batch at most 50 targets per call, always pass `checkpoint_path` (`.json`) for resume, and stop immediately if `flood_wait=true` or user presses `Esc`. Strictly read-only (never message, join, or add contacts during account checks).

## Typical Workflows
1. **Batch account liveness audit:** `telegram(op="inspect_account", targets=["@user1", "@user2", ...], open_info=True, delay_sec=3.5, checkpoint_path="...\\tg_audit.json")`. Filter `is_alive == true` (real user, `online` / `today_yesterday` / `recently` / `within_week`), review `display_name`, `status_raw`, `bio`.
2. **Find & read a message:** `telegram(op="search", query="...", scope="global"|"chat")` → `telegram(op="read", target=...)` → for exact text/URLs, `telegram(op="read", snapshot_id=..., pixel=[u, v], copy_mode="text"|"link")`.
3. **Download an attachment:** `telegram(op="read", target=...)` to locate file on grid → `telegram(op="download", snapshot_id=..., pixel=[u, v])` — automatically waits for the finished file in `Downloads\Telegram Desktop` and returns its path.
4. **Post or send safely:** `telegram(op="draft", target=..., expect_chat=..., files=[...], caption="...")` → user confirms → `telegram(op="send", expect_chat=..., confirm_send=True)`.
