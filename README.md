# michael-denyer/tap

Homebrew formulae for michael-denyer projects.

```shell
brew install michael-denyer/tap/open-pstack
open-pstack
```

`open-pstack` installs [pstack](https://github.com/michael-denyer/pstack-claude) into the agent harnesses it finds on your `PATH`.

```shell
brew install michael-denyer/tap/gorilla-alloy
gorilla-alloy --version
```

`gorilla-alloy` is a bare-metal Metal 4 inference engine for [Qwen4-35B-A3B on Apple Silicon](https://github.com/michael-denyer/gorilla-alloy).

## Formula updates

Every six hours the updater checks the latest stable upstream release. It verifies the tag's commit is on upstream main, checks CI for that commit, and pins the formula to the commit archive and its SHA-256. A private GitHub App opens the formula PR. The updater checks the PR's author, repository, branch and commit, waits for the required checks, and asks GitHub to squash-merge that exact commit. A later run can resume an open PR after a timeout. A failed check or a changed PR head stops the merge.

### Updater identity

Install a dedicated private GitHub App on this tap only, with **Contents** and **Pull requests** set to **Read and write**. Disable webhooks. In the `formula-updater` environment, allow deployments only from the branch `main`, set the variable `UPDATER_CLIENT_ID`, and store the App's PEM key as the secret `UPDATER_PRIVATE_KEY`. Rotate the key in the same environment when needed.

Add the App to the **Maintainer merges formula changes** ruleset with **For pull requests only**. The independent **Require a pull request** and **Require release safety checks** rulesets apply to the App. Keep the Homebrew formula, Gitleaks and workflow static-analysis checks bound to GitHub Actions. The updater also waits for additional required check runs and leaves the PR open if it cannot verify one.

A manual run also verifies the App can mint a token scoped to this tap when the formula is current. Scheduled runs skip token creation when there is no update.

The App token expires within an hour and the token action revokes it when the job ends. The publishing job runs the workflow revision from main. Formula PR code runs in separate read-only CI jobs. The repository-wide setting that allows Actions to create and approve PRs can stay disabled.
