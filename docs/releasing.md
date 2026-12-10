# Releasing to PyPI

`.github/workflows/release.yml` publishes a release when a version tag is pushed. It builds
the sdist and the wheel, checks them with `twine check --strict`, installs the wheel in an
empty virtual environment and runs its commands, then uploads both files to PyPI. PyPI
trusts the workflow through
[trusted publishing](https://docs.pypi.org/trusted-publishers/): GitHub gives the run a
short-lived identity token, and PyPI accepts uploads only from this repository, this
workflow and this environment. No API token is stored in the repository or its secrets.

## Once, before the first release

1. Sign in to pypi.org, open **Your account, Publishing**, and add a pending publisher
   under **GitHub**:

   | Field | Value |
   |---|---|
   | PyPI project name | `agentfuse` |
   | Owner | `mohamadtarabulsi` |
   | Repository name | `agentfuse` |
   | Workflow name | `release.yml` |
   | Environment name | `pypi` |

   A pending publisher does not reserve the name: until the first upload, someone else can
   still register a project called `agentfuse`. Release soon after adding it.
2. Optional: in the repository's **Settings, Environments**, create `pypi` and add yourself
   as a required reviewer, so that each release waits for your approval before it uploads.
   GitHub creates the environment without reviewers on the first run otherwise.

## Each release

1. Set `version` in `pyproject.toml` (PyPI never accepts the same version twice) and merge
   that change to `main` with CI green.
2. Tag the commit and push the tag:

   ```bash
   git tag -a v0.1.0 -m "agentfuse 0.1.0"
   git push origin v0.1.0
   ```

   The workflow stops before building if the tag does not name the version in
   `pyproject.toml`.
3. Watch the run under **Actions, release**. Once it is green, `pip install agentfuse`
   installs the release.

After the first release, the install instructions that say agentfuse is not on PyPI need
updating: the paragraph after the install commands in `README.md`, the end of the Install
section in `docs/ci-gates.md`, and the comments that cite it in
`src/agentfuse/tools/mutation_gate.py` and `tests/tools/test_mutation_gate.py`.
