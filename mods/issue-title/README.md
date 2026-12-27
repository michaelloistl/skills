# issue-title

A Claude Code mod. When the session's name holds an issue number, the issue's title shows under the prompt, on its own line above the status line: `#904 Door Schedule`. Cmd+click it to open the issue in the browser, in a terminal that opens links.

- **GitHub:** `904`, `#904`, `spec-904`, `904-export`. Read with `gh issue view` in the session's folder, so the number is that repo's. In a name Claude Code generated, only `#904` counts.
- **Linear:** a key in capitals, `FOL-2505`. Read through the session's Linear MCP server: the Linear plugin, one named `linear`, or the claude.ai connector. `fol-2505` reads as GitHub issue 2505.
- A version such as `0.15.0` is no issue. An issue that can't be read shows nothing.
- It follows `/rename` within 3 seconds, and rereads the title every 10 minutes.

Load it by adding this folder to `CLAUDE_CODE_PLUGIN_DIRS` in the `env` of `settings.json`.

```sh
claude plugin validate mods/issue-title
claude plugin test mods/issue-title
```
