# Install ACE from source

These instructions assume you are comfortable using the command line. You need two tools: Git and `uv`, a Python package manager. The first two steps check whether you have them already and show you how to install them if you do not.

## 1. Check Git

On macOS, Linux, or Windows, run:

```bash
git --version
```

If that prints a version number, Git is already installed.

### macOS

If Git is missing, install Apple's command line tools:

```bash
xcode-select --install
```

Follow the prompt, then open a new Terminal window and run `git --version` again.

### Windows

If Git is missing and you have `winget`, run this in PowerShell:

```powershell
winget install --id Git.Git -e --source winget
```

If `winget` is unavailable, install Git for Windows from <https://git-scm.com/download/win>, then open a new PowerShell window and run `git --version` again.

## 2. Check uv

Run:

```bash
uv --version
```

If that prints a version number, `uv` is already installed.

### macOS or Linux

If `uv` is missing, run:

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
```

Then either open a new Terminal window or run:

```bash
source "$HOME/.local/bin/env"
```

Check it worked with:

```bash
uv --version
```

### Windows

If `uv` is missing, run this in PowerShell:

```powershell
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
```

Then open a new PowerShell window and run `uv --version` again.

## 3. Run ACE

Once both `git --version` and `uv --version` work, run:

```bash
git clone https://github.com/usyd-soles-edu/annotation-coding-environment.git
cd annotation-coding-environment
uv run ace
```

ACE will open in your web browser.

From then on, start ACE from the project folder with:

```bash
uv run ace
```

### Optional: run `ace` from any folder

If you would rather start ACE from any folder, install your checkout as an editable tool:

```bash
uv tool install --editable .
```

This puts an `ace` command on your PATH that runs the checked-out source directly. Because it points at your checkout, code changes take effect the next time you start ACE. From any folder, run:

```bash
ace
```

If the project's dependencies change, return to the project folder first, then refresh the tool with:

```bash
uv tool install --editable . --reinstall
```

Prefer to stay project-local? `uv run ace` inside the project folder still works exactly as before.
