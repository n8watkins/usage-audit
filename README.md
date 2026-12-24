# usage-audit

A weekly report on where Claude Code and Codex tokens go. It is one Python script: no AI model, no packages to install.

It is made for Claude Code in WSL on Windows and needs Python 3.8 or newer.

It reads the transcripts on your own computer, saves the totals permanently, and writes one page a week: this week against last week, the three biggest costs, one suggestion, and whether last week's suggestion helped.

Dollar figures are token counts multiplied by public API prices. They are estimates, not what you paid on a plan.

## Set up on a new computer

Run this inside WSL.

```bash
git clone https://github.com/n8watkins/usage-audit ~/usage-audit
python3 ~/usage-audit/usage_audit.py snapshot
python3 ~/usage-audit/usage_audit.py schedule show
```

`schedule show` explains the weekly job in plain words. Turn it on with `schedule on --yes`, then prove that it works with `schedule test`.

## Connect a copy you already have

If the script is already in `~/usage-audit` but was not cloned from here, this brings in the newest version and leaves your totals and reports alone.

```bash
cd ~/usage-audit
git init -b main
git remote add origin https://github.com/n8watkins/usage-audit
git fetch origin
git checkout -f -B main --track origin/main
```

After that, `git -C ~/usage-audit pull` gets the newest version. The weekly job uses it from its next run.

## Commands

All of them start with `python3 ~/usage-audit/usage_audit.py`.

| Command | What it does |
| --- | --- |
| `snapshot` | Reads the transcripts and saves the totals |
| `weekly` | What the schedule runs: a snapshot, then the one-page report |
| `report --week 2026-W51` | Writes one week's report again |
| `audit --days 30` | The long audit: where tokens go, waste, results and changes |
| `outcomes --days 30` | Heavy sessions against merged pull requests and releases |
| `compare --days 7` | This count against ccusage and VibeLog, day by day |
| `doctor` | What was found, and what could not be read |
| `schedule show`, `on`, `test`, `status`, `off` | The weekly job in Windows Task Scheduler |

## What stays on your computer

Totals, reports, logs and settings are written to this same folder and are never committed: `.gitignore` lets in only the script, its tests and these two text files. The script never keeps prompts, replies, commands or tool output, and it never opens credential files.

It sends nothing, except asking GitHub for your merged pull requests and releases through your own `gh` sign-in. To turn that off, put `{"github": false}` in `~/usage-audit/config.json`.

Cloud sessions leave no transcript on your computer, so they are missing from every figure.

## Prices

The prices in the script were read on 24 December 2026. To change one or add a model, create `~/usage-audit/prices.json` in the format shown near the top of the script.

## Tests

```bash
cd ~/usage-audit && python3 -m unittest discover -s tests
```
