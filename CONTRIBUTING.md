# Contributing to CommsPlan

CommsPlan helps radio operators turn station capability into practical communications plans for themselves, their families, and their communities. Contributions that make it more useful, dependable, and easier to operate are welcome.

You can contribute by reporting a problem, testing a release, improving documentation, explaining an operator workflow, or submitting code. Private repository access is not required to propose a contribution.

## Discuss an idea

Use the public [issue forms](https://github.com/N1MAG/CommsPlan/issues/new/choose) to report a problem or suggest an improvement. For a new integration, substantial feature, database change, or broad refactor, discuss the operator need and proposed approach before starting a large change. Agreeing on a scope helps avoid rework and keeps improvements aligned with the project.

For a bug report, include the CommsPlan version, operating system, steps to reproduce, expected result, and actual result. Include relevant logs or screenshots with personal station information removed.

## Prepare a change

Fork [N1MAG/CommsPlan](https://github.com/N1MAG/CommsPlan), clone your fork, and create a branch for one focused change:

```sh
git clone https://github.com/YOUR-USERNAME/CommsPlan.git
cd CommsPlan
git switch -c fix/brief-description
```

Python 3.11 is the tested release interpreter; the project currently accepts Python 3.10 through 3.13. Use a separate virtual environment and follow the [installation guide](docs/Installation.md) for platform dependencies and source setup. Mac contributors should also follow the [macOS Qt runtime notes](docs/macos-qt-runtime.md) for the supported Qt runtime.

Use a separate, disposable CommsPlan profile when checking changes. Select its configuration root with `FREQINOUT_CONFIG_DIR` before importing or starting the application. Use fictional station data and simulated companion applications for ordinary checks. Coordinate any verification that needs real radio hardware with the maintainer.

## Submit a pull request

Open a pull request against `main` in the public CommsPlan repository. Forking to prepare that pull request is part of contributing to CommsPlan.

Please include:

- The operator problem or improvement, with a linked issue when available.
- What changes and why; keep unrelated cleanup separate.
- How you checked it, including platform, commands or manual steps, and results.
- A reproduction or regression case, including failures or checks you could not run.
- Screenshots for visible changes, using fictional station information.

Maintainers review scope, correctness, compatibility, data preservation, and usability, and coordinate integration and release testing. Release publication remains with the maintainers.

## Testing today

The public repository does not yet include the maintainer's automated test suite or private release-preflight tools. A public-clone command such as `python -m pytest tests` is therefore not currently available.

For now, document a focused reproduction and the verification you can perform. Maintainers coordinate the additional automated and platform checks needed for integration. A portable public test suite and its reproducible setup are being prepared; its test dependencies and exact commands will be published with it.

When checking behavior, use temporary profiles and synthetic inputs. Keep original station databases, settings, drafts, and received files intact. Routine automated checks should use simulated endpoints and avoid live radio transmission.

## Code and AI-assisted contributions

AI-assisted contributions are welcome. Review and understand the code you submit, explain the behavior it changes, and verify the result. The same expectations apply to all contributions.

Follow the existing components and naming, keep the interface responsive, avoid unnecessary database writes, and make errors understandable to operators. Discuss dependency additions and compatibility changes in the pull request.

Do not include credentials, personal station databases, private messages, or unsanitized operator logs in a contribution. Use small synthetic examples when demonstrating a problem.

Contributions follow the existing [project license](LICENSE.md).
