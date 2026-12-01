# doc-review

Share a Jupyter notebook or an HTML doc at `http://<ip>:<port>/` so colleagues can read it, select text,
comment, and click **Finish review**. Each finished review is filed to a markdown inbox for your coding agent
(Claude Code, Codex, or any other), which addresses it when you ask: edits the doc or the code behind it,
reruns it, replies on each thread and posts a summary.

- Python 3.9+, stdlib only. Notebooks also need `nbformat` and `nbconvert`.
- No external services. Readers identify themselves by name; there is no login, so run it only on a private
  network (VPN / VPC).
- Works with any coding agent. The two scripts are plain command-line tools, and the workflow the agent
  follows is written once, in [`skills/doc-review/SKILL.md`](skills/doc-review/SKILL.md).

## Use

Ask your agent, for example:

- "Share `analysis.ipynb` for review on port 8790 so the team can comment."
- "Any new reviews?" / "Who has read it?"
- "Review" or "address the comments" to work through the filed rounds.

By hand:

```bash
python skills/doc-review/scripts/review_server.py analysis.ipynb --port 8790 --host 0.0.0.0
python skills/doc-review/scripts/review_agent.py --port 8790 wait        # blocks until a Finish review
python skills/doc-review/scripts/review_agent.py --port 8790 receive 1   # file round 1 to the inbox
echo "Fixed, see the new table." | python skills/doc-review/scripts/review_agent.py --port 8790 --as me reply THREAD_ID -
```

HTML docs: wrap each commentable section as `<section class="jp-Cell" id="cell-id=ID">` with an h1–h3
heading inside.

## Install

**Claude Code:** `/plugin marketplace add roy-diptanil/claude-skills`, then
`/plugin install doc-review@claude-skills`. Or copy `skills/doc-review/` into `~/.claude/skills/`.

**Other agents (Codex, Cursor, ...):** clone this repo. If your agent loads `SKILL.md` skills, add the
`skills/doc-review/` folder wherever it looks for skills. Otherwise, add this to your project's `AGENTS.md` (or
your agent's equivalent instructions file):

```markdown
## Doc reviews
To share a notebook or HTML doc for review, or to check, file or address review comments, read and follow
/path/to/claude-skills/plugins/doc-review/skills/doc-review/SKILL.md. Reply with `--as <your name>`.
```

## When to use this vs Claude artifacts / ChatGPT canvas

Hosted artifacts have the slicker commenting UI. Use this when you want:

- **The doc in git.** The doc, its comments (`<doc>.review.json`) and the filed rounds are plain files next to
  your code. A hosted artifact lives on the vendor's side and can't be checked in.
- **No vendor lock-in.** Any coding agent, or a person, can run the loop. Switching agents doesn't lose the
  comments.
- **Data that stays on your network.** The page is served from your own machine over the VPN; nothing is
  uploaded anywhere.
- **The real thing, rendered as is.** Readers comment on your actual notebook or HTML output, and the agent
  acts on the comments where the code and data are: queries, reruns, new analyses, not just text edits.
