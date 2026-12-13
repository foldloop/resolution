#!/usr/bin/env python3
"""Resolution MCP Server 根目录薄入口。"""

from adapters.mcp_server import serve_stdio

if __name__ == "__main__":
    serve_stdio()
