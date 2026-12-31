# Contributing to Juno

Start with the [architecture guide](docs/architecture.md) and the [development commands](README.md#develop-and-test). The standard tests use fake agents, so you can run them without signing in.

For a bug report, include your Linux distribution, browser, selected agent, speech model and the steps to reproduce the problem. Remove personal paths, prompts, transcripts and account identifiers from logs. Use fictional conversations for screenshots.

For a pull request, describe the behavior you changed and how you tested it. Add a regression test for fixes when possible. For UI changes, check the call screen and transcript at desktop and phone widths. Keep recordings, cloned voices, cached weights, credentials and local settings out of the patch.
