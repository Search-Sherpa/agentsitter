# Security policy

Agentsitter is alpha software. Read "What this does and does not enforce" in
`README.md` before relying on it: it lists what the tool does not protect
against.

## Supported versions

Only the latest release receives fixes.

## Reporting a vulnerability

Please report privately through GitHub: open the repository's **Security**
tab and choose **Report a vulnerability**. Do not open a public issue for a
problem that lets an agent get past a lane.

A useful report says:

- the version or commit you tested,
- your operating system, Python version and shell,
- the exact command or tool call that got through, and
- what you expected the tool to do instead.

## What counts

In scope:

- a command or edit that should be lane 2 or lane 3 and runs without the
  consult or approval it needs, while the documented enforcement points are
  installed;
- an approval that works twice, works after it expires, or works for an
  action other than the one that was signed;
- a way for the governed agent to sign or forge an approval;
- an advisor wrapper that lets the advisor CLI write files or run commands;
- in a repository listed in `git.autonomous_repositories`: a pull request merge that goes
  through without an approving review of that exact commit, a push that goes through with
  a scan finding, a merge into a protected branch, or a repository that is not listed
  being treated as listed.

Fixed in the development version, for every setting. Up to and including 0.2.1 these were
lane 1 and are now lane 3:

- an option between `gh pr` and `merge` (`gh pr -R o/r merge 1`), and the same in
  `gh release`, `gh workflow`, `gh secret` and `gh variable`;
- `gh release new`, which is another name for `gh release create`;
- a program with its Windows suffix behind a wrapper whose option takes a value
  (`timeout 30s gh.exe repo delete o/r`), and `gh.exe` in a string that a shell runs.

Known gaps, older than this version and still lane 1:

- `gh release delete-asset`;
- a program named by its path in a string that a shell runs
  (`bash -c "/usr/bin/gh pr merge 1"`).

Already documented and not a new report: the limits listed in that section of
`README.md`, such as commands the classifier does not recognise, and an agent
that runs without the harness hook. Agentsitter does not check CI before a pull request
merge. Require the checks with branch protection on the server.
