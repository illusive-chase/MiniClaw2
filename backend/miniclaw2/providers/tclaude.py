"""TClaude adapter using the shared native Claude Code protocol."""

from .claude import ClaudeProvider


class TClaudeProvider(ClaudeProvider):
    name = "tclaude"
