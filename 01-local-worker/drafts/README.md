# Hand-written drafts

`content` prefers these drafts over the configured LLM. Each file is named after
the item id (`sha256(source_url + "\0" + title)[:16]`), so the same lead maps to
the same draft on any machine.

```json
{
  "title": "Sentence-case headline, max 65 characters",
  "summary": "120-155 characters, no site name",
  "body_markdown": "# Title\n\n## The Issue\n\n...\n"
}
```

Run `python -m local_worker.pipeline.run brief` to get the full prompt, affiliate
token allowlist, and target path for each pending lead. Drafts go through the
same checks as LLM output (English only, 200+ words, allowlisted tokens, closed
Hugo shortcodes) and still need `review approve` before publishing.
