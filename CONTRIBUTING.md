# Contributing to Cogy Speech

Thank you for helping. This guide covers how the repository is laid out, the
rules every change follows, and how to get a change merged.

## Layout

Each build is a self-contained directory with its own installer,
configuration, service code, tests and documentation:

| Directory | Build |
|---|---|
| [orin/](orin/) | NVIDIA Jetson Orin, CUDA, Ubuntu (Bash installer) |

Builds share no files. A fix needed in more than one build is made in each
one, so that each can be versioned and deployed on its own.

## Rules for every change

- **Scripted:** anything a machine needs is done by the build's scripts.
  Never document a manual setup step in place of scripting it.
- **Portable:** commit no machine-specific values, such as addresses, host
  names, user names or keys. Discover them at install time, or take them on
  the command line.
- **Pinned:** source code is fixed to a commit, and models and voices to a
  revision with their SHA-256 hashes. When you change a commit or revision,
  update `orin/config/settings.env`, and the hashes in
  `orin/config/models.sha256`, in the same change. Python packages are pinned
  to a version in `orin/requirements.txt`.
- **Re-runnable:** installers must be safe to run again, and uninstallers
  must remove everything the installer added.
- **Private:** the API listens only on the private network address, the
  speech to text and text to speech services only on `127.0.0.1`, and the
  firewall and the API admit only `ALLOW_FROM`. Don't widen any of them.
- **Untrusted input:** uploads and text are data. Keep the upload limits,
  and refuse what cannot be decoded rather than passing it on.
- **Line endings:** files in [orin/](orin/) keep LF line endings (see its
  `.gitattributes`). Shell scripts must work when started as
  `bash script.sh`, without the executable bit.

## API

The API follows OpenAI's audio endpoints (`POST /v1/audio/transcriptions`,
`POST /v1/audio/speech`, `GET /v1/models`) and adds `GET /health`. Every build
serves the same API, so callers can use any of them. A change to the API is
made in every build, and in every README, in the same pull request.

## Testing

Run the unit tests for every build you change. They use simulated speech to
text and text to speech services, so they run on any machine with the
packages in the build's `requirements.txt`, with no GPU or models:

```
cd orin
python -m unittest discover -s speech
```

When you have the hardware, also run the build's end-to-end check on an
installed machine:

| Build | Command |
|---|---|
| orin | `sudo python3 scripts/verify.py [--test-restart] [--skip-suite]` |

Say in the pull request which tests you ran and on what hardware. A change
that has not been run on the device should say so.

## Documentation

Update the build's README in the same change as the code: requirements,
installation steps, configuration, the API reference and measured figures.
Give measured figures (speed, memory, power) with the machine they were
measured on. Update the top-level [README.md](README.md) when a change affects
the builds table, the device list or the shared API.

## Pull requests

1. Branch from `main`; don't commit to it directly.
2. Keep each pull request to one change, with a message that says what
   changed and why.
3. Make sure the unit tests pass, and list the tests you ran.
4. A maintainer reviews and merges.

### AI-generated changes

Large AI-generated pull requests will be rejected. If you use AI tools,
keep the change small and focused, and review, understand and test every
line yourself before you open the pull request. You are responsible for
the change as if you had written it by hand.

## Reporting problems

Open an issue with the build, the machine (module, memory, JetPack version),
what you did, what happened, and the relevant lines from the build's log
directory or journal. Remove keys, join keys, private addresses, and any
audio or text you can't share from logs before you post them.

## License

Cogy Speech is copyright (C) 2026 CogniTech Systems LTD, and is licensed
under the MIT License (see [LICENSE](LICENSE)). By contributing, you agree
that your contribution is licensed under the same terms.
