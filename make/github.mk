# GitHub workflow adapters.
#
# Workflows are triggers, not build systems: every executable step is a pinned
# action or one make target, and the logic behind these targets is tested,
# standard-library-only Python under .github/scripts/. Each adapter reads
# GitHub's own values (repository, commit, event, job token in GITHUB_TOKEN,
# step-output file) from the Actions environment, never from make variables,
# and refuses any repository other than kogeler/remote-ssh-mcp-server.
# Provider-neutral steps (check, package, standalone, audit, docs) stay
# ordinary targets so they run the same way locally.

GITHUB_SCRIPTS := .github/scripts
GITHUB_WORKFLOWS := $(GITHUB_SCRIPTS)/github_workflows.py
# The verified files of the GitHub release that PyPI does not have yet.
PYPI_STAGE := dist/pypi

.PHONY: github-version-check github-ci-result github-release-state \
	github-release-publish github-pypi-distributions github-pr-body \
	github-mcp-registry-publish

# BASE_REF: the exact base commit, empty for a manual run.
github-version-check:
	@$(SYSTEM_PYTHON) $(GITHUB_WORKFLOWS) version-gate

# CI_NEEDS: toJSON(needs) of the always-reporting CI result job.
github-ci-result:
	@$(SYSTEM_PYTHON) $(GITHUB_WORKFLOWS) ci-result

github-release-state:
	@$(SYSTEM_PYTHON) $(GITHUB_WORKFLOWS) release-state

# dist/ holds exactly the downloaded CI artifacts; the checksum file and the
# release notes are generated and verified here before any write.
github-release-publish: checksums release-notes
	@$(SYSTEM_PYTHON) $(GITHUB_WORKFLOWS) release-publish \
		--dist dist --notes '$(RELEASE_NOTES)'

github-pypi-distributions:
	@if [[ -e '$(PYPI_STAGE)' ]]; then find '$(PYPI_STAGE)' -depth -delete; fi
	@$(SYSTEM_PYTHON) $(GITHUB_WORKFLOWS) pypi-distributions \
		--output '$(PYPI_STAGE)'

github-pr-body:
	@$(SYSTEM_PYTHON) $(GITHUB_SCRIPTS)/pr_body.py sync --changelog CHANGELOG.md

github-mcp-registry-publish: mcp-server-json
	@$(SYSTEM_PYTHON) $(MCP_REGISTRY) publish \
		--server-json '$(MCP_SERVER_JSON)' --directory '$(MCP_TOOLS)' \
		--login github-oidc
