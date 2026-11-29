# Skills

Agent skills (instructions for MCP clients/models that use this gateway's tools). They are
documentation artifacts, **not part of the server**: nothing in `src/` imports them, the
wheel only packages `src/gateway`, the `Dockerfile` copies only the paths it names (never
`skills/`), and `.dockerignore` excludes `skills/` as a second guard. Do not add a `COPY skills`
line or load these files at runtime.

## Layout

```
skills/
  README.md
  _template/            copy this to start a new skill (ignored by tooling, not a skill)
    SKILL.md
    CHANGELOG.md
  <skill-name>/         kebab-case; one directory per skill
    SKILL.md            frontmatter (name, description, version) + instructions
    CHANGELOG.md        one entry per released version, newest first
    references/         optional supporting files the skill links to
```

## Versioning

- Each skill carries its own [semver](https://semver.org) `version` in `SKILL.md` frontmatter.
  Patch = wording fixes, minor = new guidance or tools covered, major = behavior or tool names
  changed incompatibly.
- Bump `version` and add a `CHANGELOG.md` entry in the same commit as the change.
- Git is the history. Tag releases as `skill/<skill-name>/v<version>`
  (e.g. `skill/calendar/v1.2.0`) so a given version can be checked out or exported.
- When a tool is renamed or removed in the gateway, update the skills that mention it and
  bump their version in the same commit.

## Adding a skill

```bash
cp -r skills/_template skills/<skill-name>
```

Edit `SKILL.md` and `CHANGELOG.md`, then commit with `feat(skills): add <skill-name>`.
