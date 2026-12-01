# claude-skills

Claude Code skills, packaged as plugins.

| Plugin | What it does |
|---|---|
| [doc-review](plugins/doc-review/) | Share a Jupyter notebook or HTML doc at `http://<ip>:<port>/` so colleagues can select text, comment and click **Finish review**. Claude files each review round to an inbox and works through it when you ask. |

## Install

As a plugin marketplace, inside Claude Code:

```
/plugin marketplace add roy-diptanil/claude-skills
/plugin install doc-review@claude-skills
```

Or copy a single skill: `cp -r plugins/doc-review/skills/doc-review ~/.claude/skills/`.
