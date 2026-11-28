# Install TOS in the ChatGPT desktop app (best-effort build — UNTESTED-live)

Matrix row: chatgpt.desktop_workcodex_personal (shared/platforms/platform-matrix.json).
The tools server is local, so this plugin is **Desktop only** (Work mode or Codex). Its skills
also work in ChatGPT web/mobile once installed, where your plan allows plugins.

**One step (recommended):** in Codex CLI run
`codex plugin marketplace add flywifi/educator-tools-k12-public`, or add that repository as a
marketplace in the ChatGPT desktop app, then install **Teacher Operating System**.

**From this download instead:**

1. Copy this whole folder to `~/.codex/plugins/teacher-operating-system`.
2. Create or edit `~/.agents/plugins/marketplace.json`:

```json
{"name": "tos-local", "plugins": [{"name": "teacher-operating-system",
  "source": {"path": "~/.codex/plugins/teacher-operating-system"}}]}
```

3. Fully restart the ChatGPT desktop app, open the Plugins Directory, choose **tos-local**,
   install, then test: *"Use the tos-tools verify_standard_codes tool to check MA.3.NSO.1.1 and
   MA.3.NSO.9.99."* (PASS = first resolves, second flagged as not a real code.)

Needs Python 3.10+ on this computer. **Windows:** `python3` is usually not a command — if the
tools don't start, add the server by hand instead: Settings -> **MCP servers** -> Add server ->
STDIO -> command `python` (or full path to python.exe), argument = the full path to
`tools/mcp_server.py` inside this folder.

Privacy: personal ChatGPT plans may train on conversations by default — Settings -> Data
controls -> turn off "Improve the model for everyone".
