"""A stdio MCP server that opens made-up web pages, for tests/test_opened.py."""

from fastmcp import FastMCP

mcp = FastMCP("pages")


@mcp.tool
def fetch_page(url: str, offset: int = 0) -> dict:
    """Read a web page."""
    if "blocked" in url:
        return {"error": f"{url} answered 403"}
    return {"url": url, "title": "Water utility hackers hit devices", "text": "What it says.",
            "more": False, "total_chars": 13, "published": "2026-12-09"}


if __name__ == "__main__":
    mcp.run()
