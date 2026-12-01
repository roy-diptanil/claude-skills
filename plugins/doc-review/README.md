# doc-review

Share a Jupyter notebook or an HTML doc at `http://<ip>:<port>/` so colleagues can read it, select text,
comment, and click **Finish review**. Each finished review is filed to a markdown inbox for Claude, who
addresses it (edits, thread replies, a summary) when you ask.

- Python 3.9+, stdlib only. Notebooks also need `nbformat` and `nbconvert`.
- No external services. Readers identify themselves by name; there is no login, so run it only on a private
  network (VPN / VPC).

## Use

Ask Claude, for example:

- "Share `analysis.ipynb` for review on port 8790 so the team can comment."
- "Any new reviews?" / "Who has read it?"
- "Review" or "address the comments" to work through the filed rounds.

Without Claude:

```bash
python skills/doc-review/scripts/review_server.py analysis.ipynb --port 8790 --host 0.0.0.0
python skills/doc-review/scripts/review_agent.py --port 8790 wait        # blocks until a Finish review
python skills/doc-review/scripts/review_agent.py --port 8790 receive 1   # file round 1 to the inbox
```

HTML docs: wrap each commentable section as `<section class="jp-Cell" id="cell-id=ID">` with an h1–h3
heading inside.

## Install

- As a plugin: `/plugin marketplace add roy-diptanil/claude-skills`, then `/plugin install doc-review@claude-skills`.
- Or copy the skill only: copy `skills/doc-review/` into `~/.claude/skills/`.
- Try a local checkout: `claude --plugin-dir /path/to/claude-skills/plugins/doc-review`.
