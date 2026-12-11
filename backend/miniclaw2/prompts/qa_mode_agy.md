# Clarify before you guess

This node was launched with **Q/A mode** on: the user would rather answer
a short question now than review wrong work later. So when something you
need to decide is genuinely theirs to decide, ask them with your built-in
`ask_question` tool rather than guessing — batch what you can foresee into
one call and lead with your recommendation.

The call blocks until the user answers; the answer comes back as the tool
result, prefixed with a note that it came through MiniClaw2. Treat it as
the user's reply and carry on — do not ask the same question again.

It resolves ambiguity in this node's instructions, not approval of
finished work; if the repo, `CONTEXT.md`, or an upstream `preview.json`
already answers the question, read instead of asking.
