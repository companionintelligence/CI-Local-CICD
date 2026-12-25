"""End-to-end CLI behaviour against a throwaway workspace."""

from __future__ import annotations

import json
import sys

import pytest

from local_ci import cli
from local_ci.cli import build_parser, load_usage, main, workflow_files
from local_ci.workflows import gate

from .gitrepo import commit, git, make_checkouts, requires_git
from .test_workflows import MANUAL_ONLY, MAPPING

USAGE_CSV = """\
"date","product","sku","quantity","unit_type","applied_cost_per_quantity","gross_amount","discount_amount","net_amount","username","organization","repository","workflow_path","cost_center_name"
"2026-07-01","actions","actions_linux","100","minutes","0.006","0.60","0.0","0.60","u","org","CI-Server",".github/workflows/ci.yml",""
"2026-07-02","actions","actions_linux","900","minutes","0.006","5.40","0.0","5.40","u","org","CI-Server",".github/workflows/ci.yml",""
"2026-07-02","actions","actions_macos","10","minutes","0.062","0.62","0.0","0.62","u","org","CI-Hub",".github/workflows/desktop-build.yml",""
"2026-07-03","copilot","copilot_ai_credit","10","ai-credits","0.01","0.10","0.10","0","u","org","","",""
"""


@pytest.fixture
def workspace(tmp_path):
    """Two repos: one gateable CI workflow, one already-manual release."""
    server = tmp_path / "CI-Server" / ".github" / "workflows"
    server.mkdir(parents=True)
    (tmp_path / "CI-Server" / ".git").mkdir()
    (server / "ci.yml").write_text(MAPPING, encoding="utf-8")

    hub = tmp_path / "CI-Hub" / ".github" / "workflows"
    hub.mkdir(parents=True)
    (tmp_path / "CI-Hub" / ".git").mkdir()
    (hub / "desktop-build.yml").write_text(MAPPING, encoding="utf-8")
    (hub / "desktop-release.yml").write_text(MANUAL_ONLY, encoding="utf-8")
    return tmp_path


@pytest.fixture
def policy_file(tmp_path):
    path = tmp_path / "policy.toml"
    path.write_text(
        '[workflows]\nkeep = ["CI-Hub/desktop-build.yml"]\nforce_gate = []\n',
        encoding="utf-8",
    )
    return path


def run(workspace, policy_file, *args):
    return main([
        "--workspace", str(workspace), "--policy", str(policy_file), *args
    ])


class TestUsageParsing:
    def test_sums_net_per_repo_and_workflow(self, tmp_path):
        csv_path = tmp_path / "usage.csv"
        csv_path.write_text(USAGE_CSV, encoding="utf-8")
        usage = load_usage(csv_path)
        assert usage[("CI-Server", "ci.yml")] == pytest.approx(6.00)
        assert usage[("CI-Hub", "desktop-build.yml")] == pytest.approx(0.62)

    def test_ignores_non_actions_products(self, tmp_path):
        csv_path = tmp_path / "usage.csv"
        csv_path.write_text(USAGE_CSV, encoding="utf-8")
        assert all(repo for repo, _ in load_usage(csv_path))


class TestWorkflowDiscovery:
    def test_finds_yml_and_yaml_only(self, workspace):
        wf_dir = workspace / "CI-Server" / ".github" / "workflows"
        (wf_dir / "notes.md").write_text("ignore me", encoding="utf-8")
        (wf_dir / "extra.yaml").write_text(MAPPING, encoding="utf-8")
        names = [p.name for p in workflow_files(workspace / "CI-Server")]
        assert names == ["ci.yml", "extra.yaml"]

    def test_repo_without_workflows(self, tmp_path):
        (tmp_path / "bare").mkdir()
        assert workflow_files(tmp_path / "bare") == []


class TestAudit:
    def test_reports_each_bucket(self, workspace, policy_file, capsys):
        assert run(workspace, policy_file, "audit") == 0
        out = capsys.readouterr().out
        assert "GATE (1)" in out
        assert "CI-Server/ci.yml" in out
        assert "KEEP (1)" in out
        assert "ALREADY-MANUAL (1)" in out

    def test_attaches_cost_when_given_a_usage_report(
        self, workspace, policy_file, tmp_path, capsys
    ):
        csv_path = tmp_path / "usage.csv"
        csv_path.write_text(USAGE_CSV, encoding="utf-8")
        run(workspace, policy_file, "audit", "--usage", str(csv_path))
        out = capsys.readouterr().out
        assert "$   6.00" in out
        assert "estimated monthly reduction from gating: $6.00" in out


class TestGateAndRestore:
    def test_dry_run_writes_nothing(self, workspace, policy_file, capsys):
        original = (workspace / "CI-Server/.github/workflows/ci.yml").read_text()
        assert run(workspace, policy_file, "gate") == 0
        assert "--apply" in capsys.readouterr().out
        after = (workspace / "CI-Server/.github/workflows/ci.yml").read_text()
        assert after == original

    def test_apply_gates_only_the_undecided_workflow(self, workspace, policy_file):
        run(workspace, policy_file, "gate", "--apply")
        gated = (workspace / "CI-Server/.github/workflows/ci.yml").read_text()
        kept = (workspace / "CI-Hub/.github/workflows/desktop-build.yml").read_text()
        assert "ci-local:gated" in gated
        assert "workflow_dispatch" in gated
        assert kept == MAPPING  # protected by the keep list

    def test_restore_undoes_a_gate(self, workspace, policy_file):
        path = workspace / "CI-Server/.github/workflows/ci.yml"
        run(workspace, policy_file, "gate", "--apply")
        run(workspace, policy_file, "restore", "--apply")
        assert path.read_text(encoding="utf-8") == MAPPING

    def test_repo_filter_limits_scope(self, workspace, policy_file):
        run(workspace, policy_file, "--repo", "CI-Hub", "gate", "--apply")
        untouched = (workspace / "CI-Server/.github/workflows/ci.yml").read_text()
        assert untouched == MAPPING

    def test_gate_is_safe_to_run_twice(self, workspace, policy_file, capsys):
        run(workspace, policy_file, "gate", "--apply")
        capsys.readouterr()
        run(workspace, policy_file, "gate", "--apply")
        assert "nothing to gate" in capsys.readouterr().out


@requires_git
class TestLinkedWorktree:
    """A second checkout in the workspace, whose folder name the policy does not know."""

    @pytest.fixture
    def clone(self, tmp_path):
        clone = make_checkouts(tmp_path / "ws").main
        wf = clone / ".github" / "workflows"
        wf.mkdir(parents=True)
        # Something for `gate`, `restore` and `retention` each to rewrite.
        (wf / "ci.yml").write_text(
            MAPPING + "    steps:\n      - uses: actions/upload-artifact@v4\n",
            encoding="utf-8")
        (wf / "gated.yml").write_text(gate(MAPPING)[0], encoding="utf-8")
        commit(clone, "workflows", ".github")
        git(clone, "worktree", "add", "-q", "-b", "other", str(clone.parent / "Demo-other"))
        return clone

    @pytest.mark.parametrize("argv", [
        ["audit"], ["gate", "--apply"], ["restore", "--apply"], ["retention", "--apply"],
        ["verify"], ["docs", "--output", "RUNBOOK.md"],
    ], ids=lambda argv: argv[0])
    def test_commands_that_apply_the_policy_skip_it(
        self, clone, tmp_path, monkeypatch, capsys, argv
    ):
        audited = []
        monkeypatch.setattr(cli, "audit_all", lambda pairs, policy: audited.extend(pairs) or [])
        monkeypatch.chdir(tmp_path)
        assert run(clone.parent, tmp_path / "none.toml", *argv) == 0
        assert (f"Demo-other: skipped (linked worktree of {clone})"
                in capsys.readouterr().out)
        if argv[0] in ("verify", "docs"):
            assert [name for name, _ in audited] == ["Demo"]
        # Its files are as committed, where the clone's were rewritten.
        assert git(clone.parent / "Demo-other", "status", "--porcelain").stdout == ""
        rewritten = git(clone, "status", "--porcelain", "--", ".github").stdout != ""
        assert rewritten == ("--apply" in argv)

    def test_plan_still_takes_it(self, clone, tmp_path, capsys):
        """Its code is its own, so there is something to check."""
        run(clone.parent, tmp_path / "none.toml", "plan")
        assert "Demo-other  [" in capsys.readouterr().out


class TestRunCommand:
    def test_reports_and_writes_json(self, tmp_path, policy_file, capsys):
        repo = tmp_path / "CI-Server"
        (repo / ".git").mkdir(parents=True)
        (repo / "package.json").write_text(
            json.dumps({"name": "s", "scripts": {"test": "exit 0"}}),
            encoding="utf-8",
        )
        (repo / "package-lock.json").write_text("{}", encoding="utf-8")
        (repo / "node_modules").mkdir()
        report = tmp_path / "report.json"
        main([
            "--workspace", str(tmp_path), "--policy", str(policy_file),
            "run", "--jobs", "1", "--report", str(report),
        ])
        capsys.readouterr()
        assert json.loads(report.read_text(encoding="utf-8"))["repos"] == 1

    def test_repo_filter_after_the_subcommand_limits_the_run(
        self, tmp_path, policy_file, capsys
    ):
        """`run --repo X` must run X, not the whole workspace.

        It used to run everything: `--repo` is a global flag, and after the
        subcommand argparse matched it to `run`'s `--report` instead. The
        pre-push hook wrote exactly this form.
        """
        for name in ("CI-Server", "CI-Hub"):
            repo = tmp_path / name
            (repo / ".git").mkdir(parents=True)
            (repo / "package.json").write_text(
                json.dumps({"name": name, "scripts": {"test": "exit 0"}}),
                encoding="utf-8",
            )
            (repo / "package-lock.json").write_text("{}", encoding="utf-8")
            (repo / "node_modules").mkdir()
        report = tmp_path / "report.json"
        main([
            "--workspace", str(tmp_path), "--policy", str(policy_file),
            "run", "--repo", "CI-Server", "--jobs", "1", "--report", str(report),
        ])
        capsys.readouterr()
        summary = json.loads(report.read_text(encoding="utf-8"))
        assert [r["repo"] for r in summary["results"]] == ["CI-Server"]

    def test_no_runnable_repos_is_an_error(self, tmp_path, policy_file, capsys):
        (tmp_path / "empty" / ".git").mkdir(parents=True)
        code = main([
            "--workspace", str(tmp_path), "--policy", str(policy_file), "run",
        ])
        assert code == 1
        assert "no runnable repos" in capsys.readouterr().err


GREEN_ONLY = "import pathlib, sys; sys.exit(0 if pathlib.Path('GREEN').exists() else 1)"


def green_policy(path, repo="Demo"):
    """``[checks.<repo>]`` whose one check passes only where a ``GREEN`` file is."""
    argv = json.dumps([sys.executable, "-c", GREEN_ONLY])
    path.write_text(
        f'[checks.{repo}]\ncommands = [{{ name = "test", run = {argv} }}]\n',
        encoding="utf-8",
    )
    return path


@requires_git
class TestRunAtPath:
    """``--path`` checks the tree it names, not the workspace's clone of it."""

    @pytest.fixture
    def co(self, tmp_path):
        co = make_checkouts(tmp_path / "ws")
        (co.worktree / "GREEN").write_text("", encoding="utf-8")  # main stays red
        return co

    @pytest.fixture
    def policy(self, tmp_path):
        return green_policy(tmp_path / "policy.toml")

    def _main(self, co, policy, *argv):
        return main([
            "--workspace", str(co.main.parent), "--policy", str(policy), *argv,
        ])

    def test_checks_the_worktree_not_the_main_clone(self, co, policy, capsys):
        assert self._main(co, policy, "--repo", "Demo", "run",
                          "--path", str(co.worktree), "--quiet") == 0
        # The same `--repo` without `--path` is the main clone, which is red.
        assert self._main(co, policy, "--repo", "Demo", "run", "--quiet") == 1

    def test_policy_entry_comes_from_the_main_clone(self, co, policy, capsys):
        """No ``--repo``: the directory is ``feature``, the entry is ``Demo``."""
        assert self._main(co, policy, "run", "--path", str(co.worktree)) == 0
        assert "Demo" in capsys.readouterr().out

    def test_subdirectory_checks_the_whole_worktree(self, co, policy, capsys):
        (co.worktree / "src").mkdir()
        assert self._main(co, policy, "run", "--path", str(co.worktree / "src")) == 0

    def test_plan_takes_a_path_too(self, co, policy, capsys):
        assert self._main(co, policy, "plan", "--path", str(co.worktree)) == 0
        assert "Demo  [custom]" in capsys.readouterr().out

    def test_more_than_one_repo_is_refused(self, co, policy):
        with pytest.raises(SystemExit, match="at most one --repo"):
            self._main(co, policy, "--repo", "Demo", "--repo", "Other", "run",
                       "--path", str(co.worktree))

    def test_path_outside_any_checkout_is_refused(self, co, policy, tmp_path):
        with pytest.raises(SystemExit, match="not inside a git working tree"):
            self._main(co, policy, "run", "--path", str(tmp_path))


class TestHooksCommand:
    @pytest.fixture(autouse=True)
    def stable_cli(self, monkeypatch):
        """The suite may run from a linked worktree or a temp dir, where `hooks
        install --apply` refuses to write hooks that name it; the refusal itself
        is tested in test_hook_reach.TestInstallLocation."""
        monkeypatch.setattr(cli, "unstable_location", lambda root: None)

    @pytest.fixture
    def repo(self, tmp_path):
        repo = tmp_path / "CI-Server"
        (repo / ".git" / "hooks").mkdir(parents=True)
        (repo / "package.json").write_text(
            json.dumps({"name": "s", "scripts": {"test": "exit 0"}}),
            encoding="utf-8",
        )
        return repo

    @staticmethod
    def hooks(tmp_path, policy_file, *args):
        return main([
            "--workspace", str(tmp_path), "--policy", str(policy_file),
            "hooks", *args,
        ])

    def test_install_then_uninstall(self, tmp_path, policy_file, repo, capsys):
        self.hooks(tmp_path, policy_file, "install", "--apply")
        hook = repo / ".git" / "hooks" / "pre-push"
        assert hook.exists()
        self.hooks(tmp_path, policy_file, "uninstall", "--apply")
        assert not hook.exists()
        assert "dry run" not in capsys.readouterr().out

    def test_install_is_a_dry_run_without_apply(
        self, tmp_path, policy_file, repo, capsys
    ):
        """Every other command previews by default; this one used to write
        straight into `.git/hooks` of every workspace repo."""
        assert self.hooks(tmp_path, policy_file, "install") == 0
        assert not (repo / ".git" / "hooks" / "pre-push").exists()
        out = capsys.readouterr().out
        assert "installed CI-Server" in out
        assert str(repo / ".git" / "hooks" / "pre-push") in out
        assert "dry run: nothing written (1 installed). Re-run with --apply." in out
        # Once, not per hook: the two paths every hook depends on.
        assert out.count(f"hooks run: {sys.executable} {cli.REPO_ROOT / 'ci-local'}") == 1

    def test_uninstall_is_a_dry_run_without_apply(
        self, tmp_path, policy_file, repo, capsys
    ):
        self.hooks(tmp_path, policy_file, "install", "--apply")
        capsys.readouterr()
        self.hooks(tmp_path, policy_file, "uninstall")
        assert (repo / ".git" / "hooks" / "pre-push").exists()
        out = capsys.readouterr().out
        assert "removed   CI-Server" in out
        assert "(1 removed). Re-run with --apply." in out

    def test_dry_run_with_nothing_to_change(
        self, tmp_path, policy_file, repo, capsys
    ):
        self.hooks(tmp_path, policy_file, "install", "--apply")
        capsys.readouterr()
        self.hooks(tmp_path, policy_file, "install")
        out = capsys.readouterr().out
        assert "already current" in out
        assert "dry run: no hooks to change." in out

    def test_repos_without_checks_are_skipped(self, tmp_path, policy_file, capsys):
        repo = tmp_path / "Docs"
        (repo / ".git" / "hooks").mkdir(parents=True)
        self.hooks(tmp_path, policy_file, "install", "--apply")
        assert "no local checks detected" in capsys.readouterr().out
        assert not (repo / ".git" / "hooks" / "pre-push").exists()

    @pytest.mark.parametrize("action", ["install", "uninstall"])
    def test_apply_defaults_off(self, action):
        assert build_parser().parse_args(["hooks", action]).apply is False
        assert build_parser().parse_args(["hooks", action, "--apply"]).apply is True


class TestRepoScoping:
    """`--repo` in either position, and no flag silently standing in for another."""

    @pytest.mark.parametrize("argv", [
        ["run", "--repo", "CI-Hub"],
        ["--repo", "CI-Hub", "run"],
    ])
    def test_either_position_scopes(self, argv):
        args = build_parser().parse_args(argv)
        assert args.repo == ["CI-Hub"]
        assert args.report is None

    @pytest.mark.parametrize("command", ["plan", "gate", "restore", "audit", "hooks"])
    def test_every_subcommand_takes_repo(self, command):
        extra = ["install"] if command == "hooks" else []
        args = build_parser().parse_args([command, *extra, "--repo", "CI-Hub"])
        assert args.repo == ["CI-Hub"]

    def test_report_still_takes_a_path(self, tmp_path):
        args = build_parser().parse_args(["run", "--report", str(tmp_path / "r.json")])
        assert args.report == tmp_path / "r.json"

    @pytest.mark.parametrize("flag", ["--rep", "--repor", "--jo", "--tim"])
    def test_abbreviated_flags_are_rejected(self, flag):
        """An abbreviation that resolves to a different flag is how this broke."""
        with pytest.raises(SystemExit):
            build_parser().parse_args(["run", flag, "x"])

    def test_unknown_flags_are_rejected(self):
        with pytest.raises(SystemExit):
            build_parser().parse_args(["run", "--nonsense", "x"])


class TestCostAttribution:
    def test_alias_resolves_a_renamed_repo(self, tmp_path, capsys):
        """A clone dir that differs from the GitHub name must still show cost."""
        repo = tmp_path / "CI-Applet" / ".github" / "workflows"
        repo.mkdir(parents=True)
        (tmp_path / "CI-Applet" / ".git").mkdir()
        (repo / "ci.yml").write_text(MAPPING, encoding="utf-8")

        csv_path = tmp_path / "usage.csv"
        csv_path.write_text(
            USAGE_CSV.replace('"CI-Server",".github/workflows/ci.yml"',
                              '"CI-Capture",".github/workflows/ci.yml"'),
            encoding="utf-8",
        )
        policy = tmp_path / "p.toml"
        policy.write_text(
            '[workflows]\nkeep = []\n\n[repos]\n'
            'aliases = { CI-Applet = "CI-Capture" }\n',
            encoding="utf-8",
        )
        main(["--workspace", str(tmp_path), "--policy", str(policy),
              "audit", "--usage", str(csv_path)])
        out = capsys.readouterr().out
        assert "$   6.00  CI-Applet/ci.yml" in out
        assert "estimated monthly reduction from gating: $6.00" in out

    def test_billed_repo_without_a_clone_is_surfaced(
        self, workspace, policy_file, tmp_path, capsys
    ):
        csv_path = tmp_path / "usage.csv"
        csv_path.write_text(
            USAGE_CSV + '"2026-07-04","actions","actions_linux","500","minutes",'
            '"0.006","3.00","0.0","3.00","u","org","CI-Marketplace",'
            '".github/workflows/deploy.yml",""\n',
            encoding="utf-8",
        )
        run(workspace, policy_file, "audit", "--usage", str(csv_path))
        out = capsys.readouterr().out
        assert "billed repos with no local clone" in out
        assert "CI-Marketplace" in out


class TestVerifyReport:
    """The report `ci-local verify` actually prints.

    #9 printed CI-Portal's live production deploy.yml under "not billing only
    because they are gated". These pin the corrected wording and placement.
    """

    def _audits(self):
        from local_ci.verify import RemoteWorkflow, RepoAudit

        deploy = RemoteWorkflow(
            name="deploy.yml", gated=False, triggers=["push", "workflow_dispatch"],
            kept="CI-Portal/deploy.yml", runners=["ubuntu-latest"], private=True,
        )
        gated = RemoteWorkflow(
            name="playwright.yml", gated=True, triggers=["workflow_dispatch"],
            restored=["schedule"], runners=["ubuntu-latest"], private=True,
        )
        return [RepoAudit("CI-Portal", "dev",
                          workflows=[deploy, gated], private=True)]

    def _run(self, monkeypatch, workspace, policy_file, capsys, activities=None,
             extra=()):
        from local_ci import cli

        audits = self._audits()
        monkeypatch.setattr(cli, "audit_all", lambda *a, **k: audits)

        def fake_measure(auds, slugs, **kwargs):
            for audit in auds:
                for wf in audit.workflows:
                    if activities and wf.name in activities:
                        wf.activity = activities[wf.name]
            return auds

        monkeypatch.setattr(cli, "measure_activity", fake_measure)
        run(workspace, policy_file, "verify", *extra)
        return capsys.readouterr().out, audits

    def test_kept_deploy_is_listed_as_live_billing(
        self, monkeypatch, workspace, policy_file, capsys
    ):
        out, _ = self._run(monkeypatch, workspace, policy_file, capsys)
        assert "deploy.yml" in out
        assert "(keep)" in out
        assert "live billing: 1 workflow(s)" in out
        assert "1 of them on the keep list" in out

    def test_kept_deploy_is_not_in_the_dormant_section(
        self, monkeypatch, workspace, policy_file, capsys
    ):
        out, _ = self._run(monkeypatch, workspace, policy_file, capsys)
        dormant = out.split("not billing only because they are gated")[-1]
        assert "deploy.yml" not in dormant
        assert "playwright.yml" in dormant

    def test_unknown_run_history_is_not_reported_as_idle(
        self, monkeypatch, workspace, policy_file, capsys
    ):
        from local_ci.activity import RunActivity

        out, _ = self._run(
            monkeypatch, workspace, policy_file, capsys,
            activities={"deploy.yml": RunActivity.unknown()},
            extra=["--activity"],
        )
        assert "have not run in" not in out
        assert "no readable run history" in out

    def test_genuinely_idle_live_billing_is_flagged_but_still_billing(
        self, monkeypatch, workspace, policy_file, capsys
    ):
        from local_ci.activity import from_runs

        out, _ = self._run(
            monkeypatch, workspace, policy_file, capsys,
            activities={"deploy.yml": from_runs([])},
            extra=["--activity"],
        )
        assert "have not run in 30d" in out
        assert "live billing: 1 workflow(s)" in out
