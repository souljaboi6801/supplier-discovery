# MCP server (P9): use the agent from Claude Desktop

Read-only tools over MCP (stdio). Nothing can be approved, accepted, exported or ordered through them.

| Tool | What it returns | Data |
|---|---|---|
| `search_offers(mpn, qty, deadline?, manufacturer?)` | Live offers ranked by code (price at qty in INR, stock, MOQ, lead time, arrival, price basis, reasons). **No order links**: those need approval in the app. | Mouser, Digi-Key, element14 APIs (cached) |
| `part_specs(mpn)` | Stored spec sheet: each value with page and verbatim quote; values not found or refused by code | `part_specs` |
| `compare_parts(target, candidate)` | Code verdict (drop_in / similar / not_compatible), every check, differences, not checked | stored specs |
| `checked_alternatives(mpn, k=3)` | Top k stored parts that are not ruled out, with verdicts (no new downloads) | stored specs |
| `search_datasheet(query, mpn?, k=5)` | Datasheet excerpts with page numbers (vector + keyword) | `datasheet_chunks` |

## Claude Desktop (Windows)

Edit `%APPDATA%\Claude\claude_desktop_config.json` (Claude Desktop → Settings → Developer → Edit Config) and add:

```json
{
  "mcpServers": {
    "supplier-discovery": {
      "command": "uv",
      "args": ["--directory", "D:\\Projects\\Supply-Discover\\supplier-discovery", "run", "python", "-m", "supplier_agent.mcp_server"]
    }
  }
}
```

Restart Claude Desktop. Ask e.g. "Find 500 NE555P by 2027-02-28" or "Is GD32F103C8T6 a drop-in for STM32F103C8T6?".

## Notes
- The server reads `.env` like the CLI scripts (provider keys; the Supabase service key for the stored datasheet
  tables). It is a local stdio process: never run it with an HTTP transport or deploy it.
- stdout carries the protocol; logs go to stderr.
- Test without Claude Desktop: `uv run mcp dev` is not needed; the offline tests call the tools directly
  (`tests/test_mcp_server.py`).
