"""Optional LSP client integration for Forge."""

from forge.lsp.client import (
    LSPClient,
    encode_lsp_message,
    get_symbols_with_fallback,
    read_lsp_message,
)

__all__ = ["LSPClient", "encode_lsp_message", "get_symbols_with_fallback", "read_lsp_message"]
