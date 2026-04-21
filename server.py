import asyncio
import json
from contextlib import asynccontextmanager

from dotenv import load_dotenv
from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import TextContent, Tool

import db

load_dotenv()

app = Server("document-management")


# ---------------------------------------------------------------------------
# Tool definitions
# ---------------------------------------------------------------------------

TOOLS: list[Tool] = [
    Tool(
        name="create_document",
        description="Create a new document with a title, content, and optional tags.",
        inputSchema={
            "type": "object",
            "required": ["title", "content"],
            "properties": {
                "title":   {"type": "string"},
                "content": {"type": "string"},
                "tags":    {"type": "array", "items": {"type": "string"}, "default": []},
            },
        },
    ),
    Tool(
        name="get_document",
        description="Retrieve a single document by its ID.",
        inputSchema={
            "type": "object",
            "required": ["id"],
            "properties": {
                "id": {"type": "string", "format": "uuid"},
            },
        },
    ),
    Tool(
        name="update_document",
        description="Update the title, content, and/or tags of an existing document.",
        inputSchema={
            "type": "object",
            "required": ["id"],
            "properties": {
                "id":      {"type": "string", "format": "uuid"},
                "title":   {"type": "string"},
                "content": {"type": "string"},
                "tags":    {"type": "array", "items": {"type": "string"}},
            },
        },
    ),
    Tool(
        name="delete_document",
        description="Permanently delete a document by its ID.",
        inputSchema={
            "type": "object",
            "required": ["id"],
            "properties": {
                "id": {"type": "string", "format": "uuid"},
            },
        },
    ),
    Tool(
        name="list_documents",
        description="List documents, optionally filtered by tags.",
        inputSchema={
            "type": "object",
            "properties": {
                "tags":   {"type": "array", "items": {"type": "string"},
                           "description": "Return only documents that have ALL of these tags."},
                "limit":  {"type": "integer", "default": 20, "minimum": 1, "maximum": 100},
                "offset": {"type": "integer", "default": 0, "minimum": 0},
            },
        },
    ),
    Tool(
        name="search_documents",
        description=(
            "Full-text search across document titles and content. "
            "Titles are weighted higher than content. "
            "Returns results ranked by relevance."
        ),
        inputSchema={
            "type": "object",
            "required": ["query"],
            "properties": {
                "query":  {"type": "string", "description": "Plain-language search query."},
                "limit":  {"type": "integer", "default": 20, "minimum": 1, "maximum": 100},
                "offset": {"type": "integer", "default": 0, "minimum": 0},
            },
        },
    ),
]


# ---------------------------------------------------------------------------
# Handlers
# ---------------------------------------------------------------------------

@app.list_tools()
async def list_tools() -> list[Tool]:
    return TOOLS


@app.call_tool()
async def call_tool(name: str, arguments: dict) -> list[TextContent]:
    result = await _dispatch(name, arguments)
    return [TextContent(type="text", text=json.dumps(result, default=str, indent=2))]


async def _dispatch(name: str, args: dict) -> object:
    match name:
        case "create_document":
            return await _create_document(args)
        case "get_document":
            return await _get_document(args)
        case "update_document":
            return await _update_document(args)
        case "delete_document":
            return await _delete_document(args)
        case "list_documents":
            return await _list_documents(args)
        case "search_documents":
            return await _search_documents(args)
        case _:
            raise ValueError(f"Unknown tool: {name}")


# ---------------------------------------------------------------------------
# Tool implementations
# ---------------------------------------------------------------------------

def _row(record) -> dict:
    return dict(record)


async def _create_document(args: dict) -> dict:
    row = await db.fetchrow(
        """
        INSERT INTO documents (title, content, tags)
        VALUES ($1, $2, $3)
        RETURNING id, title, content, tags, created_at, updated_at
        """,
        args["title"],
        args["content"],
        args.get("tags", []),
    )
    return _row(row)


async def _get_document(args: dict) -> dict:
    row = await db.fetchrow(
        "SELECT id, title, content, tags, created_at, updated_at FROM documents WHERE id = $1",
        args["id"],
    )
    if row is None:
        raise ValueError(f"Document {args['id']} not found")
    return _row(row)


async def _update_document(args: dict) -> dict:
    doc_id = args["id"]
    sets, params = [], [doc_id]

    for field in ("title", "content", "tags"):
        if field in args:
            params.append(args[field])
            sets.append(f"{field} = ${len(params)}")

    if not sets:
        raise ValueError("Provide at least one field to update (title, content, or tags)")

    row = await db.fetchrow(
        f"""
        UPDATE documents SET {', '.join(sets)}
        WHERE id = $1
        RETURNING id, title, content, tags, created_at, updated_at
        """,
        *params,
    )
    if row is None:
        raise ValueError(f"Document {doc_id} not found")
    return _row(row)


async def _delete_document(args: dict) -> dict:
    result = await db.execute("DELETE FROM documents WHERE id = $1", args["id"])
    deleted = result.split()[-1] != "0"
    return {"deleted": deleted, "id": args["id"]}


async def _list_documents(args: dict) -> dict:
    tags   = args.get("tags")
    limit  = args.get("limit", 20)
    offset = args.get("offset", 0)

    if tags:
        rows = await db.fetch(
            """
            SELECT id, title, tags, created_at, updated_at
            FROM documents
            WHERE tags @> $1
            ORDER BY created_at DESC
            LIMIT $2 OFFSET $3
            """,
            tags, limit, offset,
        )
    else:
        rows = await db.fetch(
            """
            SELECT id, title, tags, created_at, updated_at
            FROM documents
            ORDER BY created_at DESC
            LIMIT $1 OFFSET $2
            """,
            limit, offset,
        )

    return {"documents": [_row(r) for r in rows], "count": len(rows)}


async def _search_documents(args: dict) -> dict:
    query  = args["query"]
    limit  = args.get("limit", 20)
    offset = args.get("offset", 0)

    rows = await db.fetch(
        """
        SELECT
            id, title, tags, created_at, updated_at,
            ts_rank(search_vec, websearch_to_tsquery('english', $1)) AS rank,
            ts_headline('english', content,
                        websearch_to_tsquery('english', $1),
                        'MaxWords=35, MinWords=15, StartSel=«, StopSel=»') AS excerpt
        FROM documents
        WHERE search_vec @@ websearch_to_tsquery('english', $1)
        ORDER BY rank DESC
        LIMIT $2 OFFSET $3
        """,
        query, limit, offset,
    )

    return {"documents": [_row(r) for r in rows], "count": len(rows)}


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

@asynccontextmanager
async def lifespan(_):
    yield
    await db.close_pool()


async def main() -> None:
    async with stdio_server() as (read_stream, write_stream):
        await app.run(read_stream, write_stream, app.create_initialization_options())


if __name__ == "__main__":
    asyncio.run(main())
