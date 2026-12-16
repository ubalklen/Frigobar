# Local Git hooks

With `uv` on your `PATH` and Python 3.13 installed (`uv python install 3.13`), install the hooks once per clone from Bash or Git Bash. If you already use either hook, integrate the checks instead of overwriting it.

```bash
hooks_dir=$(git rev-parse --path-format=absolute --git-path hooks)
install -m 644 .github/check_lock.py "$hooks_dir/check_lock.py"
install -m 755 .githooks/pre-commit .githooks/pre-push "$hooks_dir/"
```

- `pre-commit` checks the staged `uv.lock`, not the working copy.
- `pre-push` checks every distinct `uv.lock` in the history of each branch or tag being pushed, even when the tip is clean. It skips refs being deleted.

Both checks run offline. They reject URLs other than HTTPS on `pypi.org` or `files.pythonhosted.org` without printing the rejected URL. If a push is blocked, remove the disallowed URL from the affected commits before pushing; a new commit that cleans only the tip is not enough.

The installed copies stay active when switching to older branches that do not contain these files. Run the installation commands again after changes to the hooks or validator.
