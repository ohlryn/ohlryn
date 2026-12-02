# Contributing to Ohlryn

Use the public strategy and runtime contracts. Reproduce issues with synthetic
strategies and data. Keep production configuration, private code and credentials
out of patches, test fixtures, commit messages, and pull requests.

Use Python 3.12 or newer and install the development tools with
`uv sync --locked --all-extras --group dev`. Run the tests that cover your change
with `uv run pytest` and include the commands and results in your pull request.
See [the public-boundary checks](docs/public-boundary.md) for local validation.

Before the maintainer can accept a contribution, each contributor must read the
[Ohlryn Contributor License Agreement](CLA.md) and comment on the pull request
from their own GitHub account with this acknowledgment.

> I have read and agree to the Ohlryn Contributor License Agreement.

For an organizational contribution, include the organization name and confirm
your authority to accept on its behalf. The pull request records the agreement.

Use the [security reporting process](SECURITY.md) for vulnerabilities.
All contributors are expected to follow the [code of conduct](CODE_OF_CONDUCT.md).
