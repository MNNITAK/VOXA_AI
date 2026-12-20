"""A Google Sheet the assistant can add rows to and read.

With the ``drive.file`` scope the app sees only files it created itself, so
connecting creates one spreadsheet and the tools use only that one.
https://developers.google.com/workspace/sheets/api/reference/rest
"""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

from control_plane.connectors.adapters.google import GoogleConnector
from control_plane.connectors.adapters.google import auth as _auth
from control_plane.connectors.base import ConnectorContext, ConnectorTool, RiskTier, ToolResult
from control_plane.connectors.http import check, json_object

API = "https://sheets.googleapis.com/v4/spreadsheets"
TITLE = "Voxa AI"
MAX_ROWS = 50


def _sheet(ctx: ConnectorContext) -> str | None:
    return (ctx.account.settings or {}).get("spreadsheet_id") if ctx.account else None


def _missing() -> ToolResult:
    return ToolResult(
        ok=False, error="sheet_missing",
        content="The Voxa sheet cannot be opened. Disconnect Google Sheets and connect it again to make a new one.",
    )


class AppendRow(ConnectorTool):
    name = "sheets.append_row"
    description = "Add one row to the account owner's Voxa spreadsheet in Google Sheets."
    tier = RiskTier.WRITE
    deferrable = True
    personal = False
    third_party_opt_in = True
    returns_content = False
    parameters = {
        "type": "object",
        "properties": {
            "values": {
                "type": "array", "minItems": 1, "maxItems": 12,
                "items": {"type": "string", "maxLength": 200},
                "description": "The cells from left to right.",
            }
        },
        "required": ["values"],
    }

    def readback(self, args: dict[str, Any]) -> str:
        return f"I will add this row to the Google sheet: {', '.join(v or 'empty' for v in args['values'])}."

    async def run(self, ctx: ConnectorContext, args: dict[str, Any]) -> ToolResult:
        if not (sheet := _sheet(ctx)):
            return _missing()
        response = await ctx.http.post(
            f"{API}/{quote(sheet, safe='')}/values/A1:append",
            # RAW: text starting with "=" stays text instead of running as a formula.
            params={"valueInputOption": "RAW", "insertDataOption": "INSERT_ROWS"},
            json={"values": [args["values"]]},
            headers=_auth(ctx),
        )
        if response.status_code in (403, 404):
            return _missing()
        check(response)
        return ToolResult(ok=True, content="The row was added.")


class ReadRange(ConnectorTool):
    name = "sheets.read_range"
    description = "Read cells from the account owner's Voxa spreadsheet in Google Sheets."
    tier = RiskTier.READ
    deferrable = True
    parameters = {
        "type": "object",
        "properties": {
            "range": {
                "type": "string", "pattern": r"[A-Z]{1,2}[0-9]{0,5}(:[A-Z]{1,2}[0-9]{0,5})?",
                "description": "Cells in A1 notation, first and last with a colon between. Leave out for the first rows.",
            }
        },
    }

    async def run(self, ctx: ConnectorContext, args: dict[str, Any]) -> ToolResult:
        if not (sheet := _sheet(ctx)):
            return _missing()
        cells = quote(args.get("range") or f"A1:L{MAX_ROWS}", safe="")
        response = await ctx.http.get(f"{API}/{quote(sheet, safe='')}/values/{cells}", headers=_auth(ctx))
        if response.status_code in (403, 404):
            return _missing()
        rows = json_object(check(response)).get("values") or []
        if not rows:
            return ToolResult(ok=True, content="Those cells are empty.")
        text = "\n".join(" | ".join(str(cell) for cell in row) for row in rows[:MAX_ROWS])
        if len(rows) > MAX_ROWS:
            text += f"\n({len(rows) - MAX_ROWS} more rows not shown)"
        return ToolResult(ok=True, content=text)


class Sheets(GoogleConnector):
    id = "sheets"
    name = "Google Sheets"
    description = "A spreadsheet in your Google Drive that your assistant adds rows to and reads."
    scopes = ("https://www.googleapis.com/auth/drive.file",)

    def tools(self, account=None):  # noqa: ANN001, ANN201
        return [AppendRow(), ReadRange()]

    async def on_connected(self, ctx: ConnectorContext) -> dict[str, Any]:
        if _sheet(ctx):
            return {}  # reconnected: keep using the same file
        created = json_object(
            check(await ctx.http.post(API, json={"properties": {"title": TITLE}}, headers=_auth(ctx)))
        )
        return {"spreadsheet_id": created["spreadsheetId"], "spreadsheet_url": created.get("spreadsheetUrl")}

    async def test(self, ctx: ConnectorContext) -> ToolResult:
        result = await ReadRange().run(ctx, {"range": "A1"})
        return ToolResult(result.ok, "Google Sheets is connected." if result.ok else result.content, error=result.error)
