# claude-skills

Skills for coding agents. Each skill's instructions are a plain `SKILL.md` that any agent can follow;
they're also packaged as Claude Code plugins for one-command install.

| Plugin | What it does |
|---|---|
| [doc-review](plugins/doc-review/) | Share a Jupyter notebook or HTML doc at `http://<ip>:<port>/` so colleagues can select text, comment and click **Finish review**. Your coding agent (Claude Code, Codex, ...) files each review round to an inbox and works through it when you ask. |

## Install

Claude Code, as a plugin marketplace:

```
/plugin marketplace add roy-diptanil/claude-skills
/plugin install doc-review@claude-skills
```

Or copy a single skill: `cp -r plugins/doc-review/skills/doc-review ~/.claude/skills/`.

Other agents: clone the repo and point your agent at the skill's `SKILL.md` (for example from your
project's `AGENTS.md`); see each plugin's README.
