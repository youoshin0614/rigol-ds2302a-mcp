"""Rigol DS2302A oscilloscope MCP server package."""

from .client import RigolDS2302AClient, WaveformPreamble, is_query_command, validate_channel

__version__ = "0.1.0"

__all__ = [
    "__version__",
    "RigolDS2302AClient",
    "WaveformPreamble",
    "is_query_command",
    "validate_channel",
]
