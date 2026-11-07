# agentcommit

agentcommit links Claude Code commits to the session transcripts that produced them by recording a `Session-Id` trailer on each commit, so you can later ask where a given line of code came from. Running `why <file>:<line>` shows the session behind that line, including the conversation and tool calls that led to it.

Usage example: `why src/agentcommit/cli.py:42`
