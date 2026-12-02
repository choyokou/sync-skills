---
name: sync-skills
description: Sync a GitHub skill catalog with local Agent Skills directories. Use when the user asks to install missing skills from a catalog, register official GitHub links, or publish selected local skill folders to their catalog.
license: MIT
---

# Sync skills

Use `scripts/sync_skills.py` with Python 3.9 or later and Git. Push also requires GitHub CLI authenticated with write access to the selected catalog. Run the helper with the full path if the working directory is outside this skill.

## Choose the direction and catalog

- Use `pull` to install missing skills from GitHub on the current machine.
- Use `push` to register links or publish selected local packages to GitHub.

Pass `--repo OWNER/REPO` with the GitHub catalog requested by the user. If either the direction or repository is unclear, confirm it before making changes. The repository needs a `README.md` on its default branch. Its catalog entries are Markdown bullets in the form `- [skill-name](URL)`.

## Pull

Run `python scripts/sync_skills.py pull --repo OWNER/REPO --agent codex`, or replace `codex` with `gemini-cli`, `opencode`, or `claude-code`. Codex, Gemini CLI, and OpenCode use `~/.agents/skills`. Claude Code uses its own user skills directory. For other clients, pass the documented directory with `--skills-dir`. Add `--existing-dir` for additional directories the client searches.

Use `--only NAME [NAME ...]` for a subset and `--dry-run` to preview the selected candidates without installing them. The helper preserves pinned GitHub refs, retains existing installations, copies complete local packages, and reports upstream collections separately. For an intentional difference between the catalog name and the upstream manifest, pass `--alias CATALOG_NAME=SOURCE_NAME`. Do not infer aliases from an unexpected mismatch.

Report installed, existing, collection, and failed entries. Check discovery if the relevant client is available. Individual skills can require their own tools or platform support when invoked.

## Push

For a published skill, identify the maintainer's GitHub repository and skill directory, then run `python scripts/sync_skills.py push --repo OWNER/REPO --link "NAME=GITHUB_URL"`. This registers its name and official link in `README.md`.

For an explicitly selected local package, run `python scripts/sync_skills.py push --repo OWNER/REPO --local "PATH_TO_SKILL_DIRECTORY"`. The package must contain `SKILL.md`. The helper copies it to `skills/` and adds a relative link. Use `--allow-public-local` when the user has requested publication of that complete package to a public catalog. Repeat `--link` or `--local` to register several selections. Use `--dry-run` to preview the names.

The helper skips existing names and follows the default branch. If a concurrent update causes a non-fast-forward rejection, retry the same requested operation against a fresh catalog. Report the commit and any skipped names.
