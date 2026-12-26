---
description: Create file links for user review.
---

**Arguments:** $ARGUMENTS (files; infer them from the conversation when clear).

Run `~/.claude/scripts/lib/py ~/.claude/scripts/review_links/review_link.py <file>... [--new]` on the machine with the files. Report any error.

If you own one Working study, the tool sets Reporting on it. If you own several, add `--list-item L<n>` to select the study.

To show edited files, run it again on the same files. Give the same links. Tell the user to refresh the page. Use `--new` only to make separate links. Links expire seven days after the last update.

Before you give each link, fetch it on this machine with `curl -s -o /dev/null -w '%{http_code}' '<URL>'`. Give it only if the result is `200`. Write each link as the full URL in plain text. Never write a Markdown link or a wikilink; the user's terminal cannot open them. Use only the review-links service. Never give a link from a hand-run server.

Links need Tailscale. They use the Tailscale IPv4 address because on its own machine the host name resolves to a local address where the server does not listen. The path is short so the URL does not wrap in a terminal.

The page renders Markdown. It shows raw HTML, such as `<details>`, as text. GitHub renders that HTML. Keep a draft for GitHub in plain Markdown. Code blocks scroll sideways and do not wrap.
