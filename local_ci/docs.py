"""Generate the developer runbook.

Gating changed the contract for every repo: checks that used to happen because
you pushed now happen because you ask for them. That is only an improvement if
people know what to ask for, so this renders - per repo - the local command to
run checks, and the exact ``gh workflow run`` line for each manual workflow,
including its required inputs.

Generated rather than hand-written, because a hand-written version of this goes
stale the first time someone adds a workflow. Regenerate with `ci-local docs`.
"""

from __future__ import annotations

from typing import Dict, List, Optional, Sequence

from .detect import RepoPlan
from .specs import REGISTRY_FILE, in_slot
from .verify import RepoAudit, RemoteWorkflow

# Workflows whose whole job is releasing. Called out separately because
# "how do I cut a release now?" is the question gating most changes the answer
# to, and burying it in a list of twenty test workflows helps nobody.
RELEASE_HINTS = ("release", "publish", "deploy", "pages", "tag")

HEADER = """\
# Running CI by hand

Automatic workflow triggers are gated: pushing no longer starts a GitHub-hosted
run. Checks run on local hardware, and the workflows that remain are started
deliberately.

This file is generated - run `ci-local docs` to refresh it. Do not hand-edit.

## The short version

```bash
# Run this repo's checks locally, the way CI used to
ci-local run --repo <REPO>

# Run everything that changed across the workspace
ci-local run --all

# Install the pre-push hook so you cannot forget (dry run, then apply)
ci-local hooks install
ci-local hooks install --apply
```

To start a gated workflow on GitHub you need the `gh` CLI and push access:

```bash
gh workflow run <file>.yml --repo companionintelligence/<REPO> --ref <branch>
```

`--ref` matters: the workflow file is read from that branch, so a workflow that
only exists on your feature branch must be dispatched against it.

Watch it with `gh run watch --repo companionintelligence/<REPO>`.

---
"""


def is_release(workflow: RemoteWorkflow) -> bool:
    name = workflow.name.lower()
    return any(hint in name for hint in RELEASE_HINTS)


#: What a release workflow must be dispatched on, in place of the default branch.
#:
#: A release workflow resolves its VERSION from the ref it ran on — CI-Server's
#: `publish.yml` does `tag="${GITHUB_REF#refs/tags/}"` — so dispatching one on a
#: branch yields `VERSION=refs/heads/main`, slashes and all, which is not a legal
#: image tag. CI-Server added a `Refuse to publish a non-release ref` guard to
#: every job in that workflow precisely because this document told people to do
#: it, and CI-Server's own `docs/CI.md` carries a hand-maintained warning saying
#: the generated block below it is wrong. Emitting a placeholder is what stops
#: that warning being needed.
RELEASE_REF_PLACEHOLDER = "<release-tag>"


def dispatch_command(repo_slug: str, workflow: RemoteWorkflow, ref: str) -> str:
    parts = [
        "gh workflow run", workflow.name,
        f"--repo companionintelligence/{repo_slug}", f"--ref {ref}",
    ]
    parts += [inp.flag for inp in workflow.inputs]
    return " ".join(parts)


def _local_section(plan: Optional[RepoPlan]) -> List[str]:
    if plan is None or not plan.checks:
        return ["_No local checks detected._", ""]
    lines = ["```bash", f"ci-local run --repo {plan.repo}", "```", ""]
    # Spec checks are listed in their own section, with their gate.
    detected = [c for c in plan.checks if not in_slot(c.name)]
    if not detected:
        return lines
    lines += ["Equivalent to:", "", "```bash"]
    if plan.install:
        lines.append(plan.install.display)
    for check in detected:
        suffix = "" if check.required else "   # optional"
        lines.append(f"{check.display}{suffix}")
    lines += ["```", ""]
    return lines


def _spec_section(plan: Optional[RepoPlan]) -> List[str]:
    """The repo's spec checks, which gate a push only when `required`."""
    specs = [c for c in plan.checks if in_slot(c.name)] if plan else []
    if not specs:
        return []
    lines = ["### Spec checks", "",
             f"From `{REGISTRY_FILE}`. Run only these with "
             f"`ci-local run --repo {plan.repo} --only spec`. A required check "
             "fails the run; an advisory one is reported as a warning.", ""]
    for check in specs:
        if check.error:
            lines.append(f"- `{check.name}` fails without running: {check.error}")
            continue
        gate = "advisory" if check.advisory else "required"
        where = check.runs_in(plan.checkout)
        place = f", in `{where}`" if where else ""
        lines.append(f"- `{check.name}` ({gate}{place}): `{check.display}`")
    return lines + [""]


def render_repo(
    audit: RepoAudit, plan: Optional[RepoPlan], slug: str
) -> List[str]:
    lines = [f"## {audit.repo}", "", f"Default branch: `{audit.base}`", ""]

    if audit.error:
        # Spec checks come from the checkout, not from the workflows, so they
        # are listed even when the workflows could not be read.
        return (lines + [f"_Could not read workflows: {audit.error}_", ""]
                + _spec_section(plan))

    lines += ["### Test locally", ""] + _local_section(plan) + _spec_section(plan)

    manual = [w for w in audit.workflows if w.status in ("gated", "manual")]
    releases = [w for w in manual if is_release(w)]
    checks = [w for w in manual if not is_release(w)]

    if checks:
        lines += ["### Run a check workflow on GitHub", ""]
        for wf in sorted(checks, key=lambda w: w.name):
            lines += [f"**{wf.title}** — `{wf.name}`", "", "```bash",
                      dispatch_command(slug, wf, audit.base), "```", ""]
            required = [i for i in wf.inputs if i.required]
            if required:
                lines += ["Required inputs: "
                          + ", ".join(f"`{i.name}`"
                                      + (f" ({i.description})" if i.description else "")
                                      for i in required), ""]

    if releases:
        lines += [
            "### Cut a release", "",
            f"Dispatch these on a **release tag**, never on `{audit.base}`: the "
            "workflow resolves its version from the ref it ran on, so a branch "
            "ref produces a version like `refs/heads/" + audit.base + "` rather "
            "than a number. Tag the commit first, then dispatch on the tag:", "",
            "```bash", f"git tag v2026.1.1 origin/{audit.base} && "
            "git push origin v2026.1.1", "```", "",
            "(Naming the commit rather than checking it out keeps this working "
            "from a git worktree, where the default branch may already be "
            "checked out elsewhere.)", "",
        ]
        for wf in sorted(releases, key=lambda w: w.name):
            lines += [f"**{wf.title}** — `{wf.name}`", "", "```bash",
                      dispatch_command(slug, wf, RELEASE_REF_PLACEHOLDER), "```", ""]
            required = [i for i in wf.inputs if i.required]
            if required:
                lines += ["Required inputs: "
                          + ", ".join(f"`{i.name}`"
                                      + (f" ({i.description})" if i.description else "")
                                      for i in required), ""]

    automatic = [w for w in audit.workflows
                 if w.status not in ("gated", "manual")]
    if automatic:
        lines += ["### Still automatic", "",
                  "These run without being asked - no action needed:", ""]
        for wf in sorted(automatic, key=lambda w: w.name):
            trig = ", ".join(wf.billable) or "-"
            lines.append(f"- `{wf.name}` on {trig}")
        lines.append("")

    if not manual and not automatic:
        lines += ["_No workflows._", ""]
    return lines


def render(
    audits: Sequence[RepoAudit],
    plans: Dict[str, RepoPlan],
    slugs: Dict[str, str],
) -> str:
    body: List[str] = [HEADER]
    usable = [a for a in audits if a.workflows or a.error]
    for audit in sorted(usable, key=lambda a: a.repo.lower()):
        body += render_repo(audit, plans.get(audit.repo),
                            slugs.get(audit.repo, audit.repo))
        body.append("---")
        body.append("")
    return "\n".join(body).rstrip() + "\n"


REPO_DOC_HEADER = """\
# Running CI for this repo

Automatic workflow triggers in this repository are **gated**: pushing does not
start a GitHub-hosted run any more. Checks run on local hardware, and the
workflows that remain are started deliberately.

Why: GitHub Actions was costing the org $563/month, almost all of it hosted
compute for checks that run just as well on hardware we already own.

Starting a gated workflow needs the [`gh` CLI](https://cli.github.com) and push
access. `--ref` matters - the workflow file is read from that branch, so a
workflow that only exists on your feature branch must be dispatched against it.

Full cross-repo runbook: `CI-Local-CICD/RUNBOOK.md` (regenerate with
`ci-local docs`). This file is generated - do not hand-edit. Notes of your own go
between the rule below and the `Default branch` line: a regeneration keeps them
there, and nowhere else.

---

"""


def kept_by_hand(doc: str) -> str:
    """The block people keep in a `docs/CI.md`, up to the generated body.

    It sits between the rule that ends the header and the `Default branch:`
    line, where the generator itself writes nothing.
    """
    after_header = doc.partition("\n---\n")[2]
    return after_header.rpartition("\nDefault branch: `")[0].strip("\n")


def render_repo_doc(audit, plan, slug: str, kept: str = "") -> str:
    """A standalone `docs/CI.md` for one repo, around the block ``kept``.

    Self-contained rather than a link to the central runbook: the runbook lives
    in a different private repo, and a pointer a dev cannot open is not
    documentation.
    """
    body = render_repo(audit, plan, slug)
    # Drop the duplicated `## <repo>` heading - the file is already about it.
    while body and (body[0].startswith("## ") or not body[0].strip()):
        body.pop(0)
    if kept:
        body = [kept, ""] + body
    return REPO_DOC_HEADER + "\n".join(body).rstrip() + "\n"
