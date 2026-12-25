# Skills

<img src="plugins/rfc-first/assets/icon.png" alt="" width="96" align="right">

[![skills.sh](https://skills.sh/b/mcthulhu1/skills)](https://skills.sh/mcthulhu1/skills)

Agent skills for Claude Code, Codex, OpenCode, Copilot, Gemini CLI, Cursor and any other agent that supports the [Agent Skills](https://agentskills.io) format. The repository is a plugin marketplace named `mcthulhu1`: each skill is its own plugin under [`plugins/`](plugins), with its own README, version and changelog.

| Plugin | What it does |
|---|---|
| [`rfc-first`](plugins/rfc-first) | A strict RFC-first process: the requirements are saved verbatim, every fact has proof, the owner approves the decision before code, and the status says exactly what was verified |
| [`appsec-scan`](plugins/appsec-scan) | A local pre-PR security scan with opengrep and trivy: SAST, SCA and container images, which findings are new against your base branch, and where each vulnerable dependency comes from |
| [`supervised-delivery`](plugins/supervised-delivery) | Supervised coding and document delivery across Kimi, Codex and Pi: verified diffs/tests/logs, independent reviewers, owner gates, isolated CLI homes and recoverable state |

## Install

Each plugin's README lists its supported installation targets. In Claude Code, for example:

```bash
claude plugin install rfc-first --marketplace mcthulhu1/skills
```

Up to 1.1.5 `rfc-first` was installed as the plugin `mcthulhu1-skills`; see [upgrading](plugins/rfc-first#upgrading-from-mcthulhu1-skills).

## Development

```bash
claude plugin validate plugins/rfc-first --strict
claude plugin validate plugins/supervised-delivery --strict
python3 -m unittest discover -s tests/appsec-scan -p 'test_*.py'   # appsec-scan report tests
python3 -m unittest discover -s tests/supervised-delivery -p 'test_*.py' -v
bash tests/appsec-scan/run_integration.sh                          # appsec-scan fixtures (needs trivy, cosign)
```

`appsec-scan` and `supervised-delivery` are distributed only through this repository: they hold scripts, so they are not submitted to the Claude plugin directory. Their tests live in [`tests/`](tests), outside the plugin folders, so they are not installed. A plugin that goes to the Claude plugin directory may hold only Markdown, text, JSON, YAML and images, with no file starting with `#!`: the directory accepts scripts only from verified organizations. CI (`.github/workflows/ci.yml`) checks the file types of those plugins, the manifests and the changelog entries. When you change a plugin, bump `version` in its `.claude-plugin/plugin.json` (installed plugins update only when it changes) and add a section for it to the plugin's `CHANGELOG.md`; CI fails without one. Releases are tagged `<plugin>-vX.Y.Z`.

Security: [SECURITY.md](SECURITY.md). License: [MIT](LICENSE).
