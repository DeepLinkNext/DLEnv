"""Derive native tool metadata from the installed OpenHands SDK."""
from openhands.sdk.tool.builtins import FinishTool
from .agent import export_native_tool

finish = export_native_tool(FinishTool, side_effect="idempotent")
