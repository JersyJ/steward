# Skills

A skill is a procedure an assistant follows for one kind of repeated work. Write one only after you
did the task once and know it repeats (see `workflows.md`); keep the set small, because every
skill's description is loaded in every session.

## Layout

```text
skills/<name>/
  SKILL.md        the procedure, with a front matter block
  <script>.py     optional: the deterministic parts, which the procedure runs
  <reference>.md  optional: detail the procedure opens only when it needs it
```

`SKILL.md` starts with:

```markdown
---
name: <name, the same as the folder>
description: <what it does and when to use it, in one or two sentences with the words people use when they ask for it>
---
```

The body says what the assistant does, step by step, with the commands to run and what needs your
approval. Facts the skill needs belong on a page, which the skill names; the skill holds the procedure.

## How the assistants find it

`steward setup` links each folder here into `~/.claude/skills` and `~/.copilot/skills`, so Claude Code
and Copilot CLI load the same copy. Run it again after you add a skill. Edit skills here, not
through the links.
