This is an addendum to the primary AGENTS.md located in the MeerK40t project root and is specific to the ruida_pa driver.

**IMPORTANT:** You are running inside a Docker container. These instructions conform to those in `/home/opencode/.config/opencode/AGENTS.md`.

## Python Virtual Environment
```bash
cd /workspace

# 1. Create the venv — `python3`, not `python` (no alias in this container)
python3 -m venv .ocd-venv

# 2. Refresh pip inside the venv (the ensurepip bootstrap can be stale)
.ocd-venv/bin/pip install --upgrade pip

# 3. Install dependencies — pick one:
#    a) Minimal gate set (headless — sufficient for test_drivers_ruida_pa + flake8):
.ocd-venv/bin/pip install -r requirements-nogui.txt flake8
#    b) Full 3.13 line (project's intended dev file; includes wxPython/opencv):
.ocd-venv/bin/pip install -r requirements_313.txt

# 4. Only if the full unittest gate should run in-container (wheel must be copied in first):
.ocd-venv/bin/pip install meerk40t/ruida_pa/dist/ruida_pa-0.25.0-py3-none-any.whl

# 5. Gate
.ocd-venv/bin/python -m unittest test.test_drivers_ruida_pa -v
.ocd-venv/bin/python -m flake8 --max-line-length=88 --max-complexity=10 test/test_drivers_ruida_pa.py
```

## Ruida PA Driver (ruida_pa) Development
- The focus is development of the ruida_pa driver. Because of this it is not necessary to run a complete test suite. Only the tests directly related to the ruida_pa driver are needed.
- The ruida_pa driver depends upon the `ruida-pa` package (upstream). Do not modify upstream `ruida-pa` sources — file changes as prompts for upstream maintainers instead.
- The ruida-pa package integration and other guides are available at: https://github.com/StevenIsaacs/ruida-pa/tree/restructure/docs/guides
- The Ruida driver in `/workspace/meerk40t/ruida` is a prototype and is for reference only. Never modify files there.
- The Ruida driver (ruida_pa) in development is in driver directory located at `meerk40t/ruida_pa`. In the following all files and other directories are relative to the driver directory unless specified differently.
- All edits must be confined to the driver directory and its subdirectories with the exceptions of ruida_pa specific tests in `test/test_drivers_ruida_pa.py` and the `dev` directory (described below). All additional ruida_pa unit tests are in `test`.
- Temporary files should be created in `tmp`. The files contained in this directory will be purged regularly.
- The `dev` directory is used for development artifacts that live outside version control. It may be a symlink or a regular directory depending on the environment. Permission is granted to write to this directory and its subdirectories as needed.
- If changes outside ruida_pa are needed, write a prompt which can be passed to the upstream maintainers for either MeerK40t or the ruida-pa package. Save the prompt in `dev/prompts` using a simple but descriptive file name.
- These files are needed for development and revision control using git:
    - `commit.txt`: To be written to `dev/commit.txt` only when the user requests it (e.g. "Write a new commit.txt"). Changes since the last commit are documented as summary lines in this file. Multiple summary lines are used when more than one issue (i.e. new feature or problem fix) has been resolved in a single commit. NOTE: Each issue should have only one line. Change details are to be written to the testing log (below). Each summary line should be prefixed a word indicating the nature of the change. These are:
        - `feature:` A new feature has been added.
        - `enhancement:` An existing feature has been improved.
        - `fix:` A problem has been fixed.
    - `PR.md`: To be written to `dev/PR.md` only when the user requests it. This file contains a description of changes in a PR to be submitted to the upstream MeerK40t project.
    - `iteration.txt`: This file contains the development iteration number (`<iteration>`) and is maintained as `dev/iteration.txt`. This file contains the current development iteration number. If this file does not exist initialize it to "1". The iteration number is incremented AFTER writing a new `PR.md` (e.g. "1" is incremented to "2").
    - Development plans are maintained in  `dev/plans` and are named as needed to help identify which problem or feature the plan has been written to address.
    - Development logs are maintained in `dev/logs` and have names formatted as `ruida_pa-dev-<iteration>.md`. A new development log is started when the iteration number is incremented. Each issue is documented within a different section named for the issue being described and contains the following subsections:
        - **Problem**: Describes the issue being documented. This can be a problem needing a fix or a new feature.
        - **Solution**: Describes the solution(s) needed to resolve the problem.
        - **Verification**: Actions taken to verify the solution resolves the problem.
    Individual details within each section should be documented using bullet lists to improve readability. The development log for the current iteration is to be updated when `commit.txt` is written.

After reading this document emit a message to the console to inform the user that it has been read.