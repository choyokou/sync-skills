# Sync Skills

Sync Skills keeps a GitHub catalog of Agent Skills and installs missing entries into local agents. Use it as a standard Agent Skills package or a command-line tool. The same workflow works with public and private catalogs.

## Install

The command-line helper needs Git and Python 3.9 or later. For a private catalog, sign in to GitHub CLI with `gh auth login` or configure Git HTTPS credentials. GitHub CLI with write access is required for pushes.

To install the agent package, copy `SKILL.md` and `scripts/` into a `sync-skills` folder inside the skills directory that your client reads. You can also run the script directly from a clone of this repository.

```sh
git clone https://github.com/choyokou/sync-skills.git
cd sync-skills
```

## Set up a catalog

Create a GitHub repository with a `README.md` on its default branch. A heading such as `# Skill Catalog` is enough for an empty catalog. Use one Markdown bullet per skill. An upstream entry links to a GitHub repository or skill directory. For a local package, the relative link points to its folder within the catalog repository.

```markdown
- [example-skill](https://github.com/OWNER/SOURCE/tree/main/skills/example-skill)
- [custom-skill](./skills/custom-skill/)
```

## Pull missing skills

```sh
python scripts/sync_skills.py pull --repo OWNER/CATALOG --agent codex
```

`--agent` accepts `codex`, `gemini-cli`, `opencode`, `claude-code`, or `shared`. The shared directory is `~/.agents/skills`. Claude Code uses its own user skills directory. Use `--skills-dir` for a custom destination and repeat `--existing-dir` to check additional locations for duplicates. Under WSL, `~` resolves to the WSL user's home.

Use `--only NAME [NAME ...]` to install a subset and `--dry-run` to preview candidates without changing the destination. Existing skills keep their installed versions. Links pinned to a commit install that snapshot. Collections are reported separately when their linked directory contains nested skills. If a catalog deliberately renames an upstream skill, pass `--alias CATALOG_NAME=SOURCE_NAME` when registering and installing it.

## Push entries or packages

```sh
python scripts/sync_skills.py push --repo OWNER/CATALOG --link "example-skill=https://github.com/OWNER/SOURCE/tree/main/skills/example-skill"
python scripts/sync_skills.py push --repo OWNER/CATALOG --local "path/to/custom-skill"
```

`--link` adds an upstream link to the README. `--local` copies the complete selected skill and adds a relative link. Publishing local packages into a public catalog requires `--allow-public-local`. Both modes skip names already listed. The helper uses the configured Git author when available, or the signed-in GitHub account's no-reply identity. Use `--dry-run` to preview the selected names.

## License

MIT. See [LICENSE](LICENSE).
