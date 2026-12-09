#!/usr/bin/env python3
"""Tests for pending cookbooks synced from unmerged upstream PRs."""

import json
import os
import sys
import unittest
from typing import Dict, List, Optional, Set, Tuple
from unittest.mock import MagicMock, patch

# Add bin to path
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "bin"))

# Use dynamic import to avoid type checking issues
linecook_module = __import__("line-cook")

PR_HEAD = "a" * 40
LAST_SYNC = "b" * 40


def make_bot(
    pending: Optional[Dict[str, int]] = None,
    universe: Optional[Dict] = None,
    dry_run: bool = False,
):
    """
    Build a LineCook with remotes and labels checks stubbed out.

    Args:
        pending: pending_cookbooks for the primary (fb) upstream
        universe: universe_upstreams config
        dry_run: Whether to run in dry-run mode

    Returns:
        LineCook instance
    """
    overrides: Dict = {
        "prefix": "fb",
        "repo_url": "https://github.com/facebook/chef-cookbooks.git",
    }
    if pending is not None:
        overrides["pending_cookbooks"] = pending
    config = {
        "bot_label": "line-cook",
        "split_label": "line-cook-pr-split",
        "bot_command_prefix": "#linecook",
        "upstream_overrides": overrides,
        "universe_upstreams": universe or {},
    }
    with patch.object(linecook_module.LineCook, "_initialize_remotes"):
        with patch.object(linecook_module.LineCook, "_check_labels_exist"):
            return linecook_module.LineCook(config=config, dry_run=dry_run)


def fake_cat_file(existing: Set[str]):
    """
    Build a try_git side effect where "cat-file -e <rev>:<path>" succeeds
    only for the given "<rev>:<path>" strings, and every other command
    succeeds.

    Args:
        existing: Set of "<rev>:cookbooks/<name>" strings that exist

    Returns:
        Side-effect function for a try_git mock
    """

    def _try_git(*args: str) -> Tuple[bool, str, str]:
        if args[:2] == ("cat-file", "-e"):
            return (args[2] in existing, "", "")
        return (True, "", "")

    return _try_git


def git_calls(mock_git: MagicMock) -> List[Tuple]:
    """Return the positional args of every call to a git mock."""
    return [c.args for c in mock_git.call_args_list]


class TestPendingSetup(unittest.TestCase):
    """Test pending_cookbooks setup on upstream configs."""

    def test_primary_and_universe_upstreams(self) -> None:
        """Test both kinds of upstream get pending config and trailers."""
        bot = make_bot(
            pending={"fb_foo": 235},
            universe={
                "pd-cookbooks": {
                    "prefix": "pd",
                    "repo_url": "https://example.com/pd.git",
                    "pending_cookbooks": {"pd_bar": 7},
                }
            },
        )
        self.assertEqual(
            bot.upstreams["fb"]["pending_cookbooks"], {"fb_foo": 235}
        )
        self.assertEqual(
            bot.upstreams["fb"]["pending_trailer_key"], "Upstream-PR"
        )
        self.assertEqual(
            bot.upstreams["pd"]["pending_cookbooks"], {"pd_bar": 7}
        )
        self.assertEqual(
            bot.upstreams["pd"]["pending_trailer_key"], "pd_Upstream-PR"
        )

    def test_defaults_to_empty(self) -> None:
        """Test upstreams without pending_cookbooks get an empty dict."""
        bot = make_bot()
        self.assertEqual(bot.upstreams["fb"]["pending_cookbooks"], {})


class TestHeldAndGraduating(unittest.TestCase):
    """Test which pending cookbooks are held back or graduating."""

    @patch.object(linecook_module, "try_git")
    def test_held_without_pending_makes_no_git_calls(
        self, mock_try_git: MagicMock
    ) -> None:
        """Test no git calls are made when nothing is pending."""
        bot = make_bot()
        self.assertEqual(bot.held_pending_cookbooks(bot.upstreams["fb"]), set())
        mock_try_git.assert_not_called()

    @patch.object(linecook_module, "try_git")
    def test_held_only_cookbooks_not_upstream(
        self, mock_try_git: MagicMock
    ) -> None:
        """Test cookbooks already on the upstream branch aren't held."""
        mock_try_git.side_effect = fake_cat_file(
            {"fb_upstream/main:cookbooks/fb_landed"}
        )
        bot = make_bot(pending={"fb_new": 1, "fb_landed": 2})
        self.assertEqual(
            bot.held_pending_cookbooks(bot.upstreams["fb"]), {"fb_new"}
        )

    @patch.object(linecook_module, "try_git")
    @patch.object(linecook_module, "git")
    def test_list_local_cookbooks_excludes_held(
        self, mock_git: MagicMock, mock_try_git: MagicMock
    ) -> None:
        """Test held pending cookbooks are left out of normal sync."""
        mock_git.return_value = (
            "cookbooks/fb_apache\ncookbooks/fb_new\ncookbooks/fb_landed"
        )
        mock_try_git.side_effect = fake_cat_file(
            {"fb_upstream/main:cookbooks/fb_landed"}
        )
        bot = make_bot(pending={"fb_new": 1, "fb_landed": 2})
        result = bot.list_local_cookbooks(bot.upstreams["fb"])
        self.assertEqual(result, ["fb_apache", "fb_landed"])

    @patch.object(linecook_module, "try_git")
    def test_graduating(self, mock_try_git: MagicMock) -> None:
        """Test graduating means local, upstream, and newer than pointer."""
        mock_try_git.side_effect = fake_cat_file(
            {
                # graduating: local, upstream, not at pointer
                "main:cookbooks/fb_grad",
                "fb_upstream/main:cookbooks/fb_grad",
                # already graduated: present at pointer too
                "main:cookbooks/fb_old",
                "fb_upstream/main:cookbooks/fb_old",
                "ptr:cookbooks/fb_old",
                # not local: ignored
                "fb_upstream/main:cookbooks/fb_remote",
                # still pending
                "main:cookbooks/fb_pending",
            }
        )
        bot = make_bot(
            pending={
                "fb_grad": 1,
                "fb_old": 2,
                "fb_remote": 3,
                "fb_pending": 4,
            }
        )
        result = bot.graduating_pending_cookbooks(bot.upstreams["fb"], "ptr")
        self.assertEqual(result, {"fb_grad"})


class TestUpstreamPrHelpers(unittest.TestCase):
    """Test helpers for describing and fetching upstream PRs."""

    def test_pr_url_github(self) -> None:
        """Test GitHub repo URLs become PR URLs."""
        bot = make_bot()
        self.assertEqual(
            bot._upstream_pr_url(bot.upstreams["fb"], 235),
            "https://github.com/facebook/chef-cookbooks/pull/235",
        )

    def test_pr_url_not_github(self) -> None:
        """Test non-GitHub upstreams have no PR URL."""
        bot = make_bot()
        upstream = {**bot.upstreams["fb"], "repo_url": "https://x.org/r.git"}
        self.assertIsNone(bot._upstream_pr_url(upstream, 235))
        self.assertEqual(
            bot._upstream_pr_desc(upstream, 235), "upstream PR 235"
        )

    @patch.object(linecook_module, "git")
    @patch.object(linecook_module, "try_git")
    def test_fetch_upstream_pr(
        self, mock_try_git: MagicMock, mock_git: MagicMock
    ) -> None:
        """Test fetching a PR head into a remote-tracking ref."""
        mock_try_git.return_value = (True, "", "")
        mock_git.return_value = PR_HEAD
        bot = make_bot()
        self.assertEqual(
            bot.fetch_upstream_pr(235, bot.upstreams["fb"]), PR_HEAD
        )
        mock_try_git.assert_called_once_with(
            "fetch",
            "fb_upstream",
            "+refs/pull/235/head:refs/line-cook/fb_upstream/pr/235",
        )
        mock_git.assert_called_once_with(
            "rev-parse", "refs/line-cook/fb_upstream/pr/235"
        )

    @patch.object(linecook_module, "git")
    @patch.object(linecook_module, "try_git")
    def test_fetch_upstream_pr_failure(
        self, mock_try_git: MagicMock, mock_git: MagicMock
    ) -> None:
        """Test a PR that can't be fetched returns None."""
        mock_try_git.return_value = (False, "", "couldn't find ref")
        bot = make_bot()
        self.assertIsNone(bot.fetch_upstream_pr(235, bot.upstreams["fb"]))
        mock_git.assert_not_called()

    @patch.object(linecook_module, "git")
    def test_last_pending_sync(self, mock_git: MagicMock) -> None:
        """Test reading the last synced PR head from a squashed trailer."""
        mock_git.return_value = (
            "Sync pending fb_foo (#12)\n\n  Upstream-PR: 235@" + LAST_SYNC
        )
        bot = make_bot(pending={"fb_foo": 235})
        self.assertEqual(
            bot.last_pending_sync("fb_foo", bot.upstreams["fb"]), LAST_SYNC
        )
        args = mock_git.call_args.args
        self.assertIn("--grep=^\\s*\\*\\?\\s*Upstream-PR:", args)
        self.assertEqual(args[-2:], ("--", "cookbooks/fb_foo"))

    @patch.object(linecook_module, "git")
    def test_last_pending_sync_ignores_other_upstreams(
        self, mock_git: MagicMock
    ) -> None:
        """Test another upstream's trailer isn't taken for this one's."""
        mock_git.return_value = "pd_Upstream-PR: 235@" + LAST_SYNC
        bot = make_bot(pending={"fb_foo": 235})
        self.assertIsNone(bot.last_pending_sync("fb_foo", bot.upstreams["fb"]))


class TestPendingBranchNaming(unittest.TestCase):
    """Test pending PR branches don't collide with sync PR branches."""

    @patch.object(linecook_module, "run")
    def test_sync_pr_lookup_skips_pending_branch(
        self, mock_run: MagicMock
    ) -> None:
        """Test existing_sync_pr doesn't return a pending cookbook's PR."""
        bot = make_bot(pending={"fb_foo": 235})
        mock_run.return_value = json.dumps(
            [
                {
                    "number": 5,
                    "headRefName": bot._pending_branch("fb_foo"),
                    "labels": [],
                }
            ]
        )
        self.assertEqual(
            bot._pending_branch("fb_foo"), "line-cook/pending/fb_foo"
        )
        self.assertIsNone(bot.existing_sync_pr(bot.upstreams["fb"]))


class TestSyncPendingCookbook(unittest.TestCase):
    """Test syncing one pending cookbook from its upstream PR."""

    def _patches(self, bot, existing_pr=None, last=None):
        """Patch the helpers around sync_pending_cookbook."""
        return [
            patch.object(bot, "fetch_upstream_pr", return_value=PR_HEAD),
            patch.object(bot, "last_pending_sync", return_value=last),
            patch.object(bot, "existing_pending_pr", return_value=existing_pr),
            patch.object(bot, "_replace_cookbook_tree", return_value=True),
            patch.object(bot, "create_or_update_issue_for_local_changes"),
        ]

    def _run(
        self,
        bot,
        exists: Set[str],
        same: bool = False,
        local_unchanged: bool = True,
        **kwargs,
    ):
        """
        Run sync_pending_cookbook for fb_foo with git mocked out.

        Returns:
            Tuple of (git mock, run mock, issue mock)
        """

        def _try_git(*args: str) -> Tuple[bool, str, str]:
            if args[:2] == ("cat-file", "-e"):
                return (args[2] in exists, "", "")
            if args[:4] == ("diff", "--quiet", "main", PR_HEAD):
                return (same, "", "")
            if args[:2] == ("diff", "--quiet"):
                return (local_unchanged, "", "")
            return (True, "", "")

        patches = self._patches(bot, **kwargs)
        mocks = [p.start() for p in patches]
        for p in patches:
            self.addCleanup(p.stop)
        with patch.object(
            linecook_module, "try_git", side_effect=_try_git
        ), patch.object(linecook_module, "git") as mock_git, patch.object(
            linecook_module, "run"
        ) as mock_run:
            mock_run.return_value = "https://github.com/o/r/pull/9"
            bot.sync_pending_cookbook("fb_foo", 235, bot.upstreams["fb"])
        return mock_git, mock_run, mocks[4]

    def test_creates_pr(self) -> None:
        """Test a new pending PR is created from the upstream PR head."""
        bot = make_bot(pending={"fb_foo": 235})
        mock_git, mock_run, mock_issue = self._run(
            bot, {f"{PR_HEAD}:cookbooks/fb_foo"}
        )
        calls = git_calls(mock_git)
        self.assertIn(
            ("checkout", "-B", "line-cook/pending/fb_foo", "main"), calls
        )
        commit = next(c for c in calls if c[0] == "commit")
        self.assertIn(f"Upstream-PR: 235@{PR_HEAD}", commit[2])
        self.assertNotIn("Upstream-Commit", commit[2])
        self.assertIn(("checkout", "-f", "main"), calls)
        self.assertIn(
            ("push", "-f", "origin", "line-cook/pending/fb_foo"), calls
        )
        cmd = mock_run.call_args.args[0]
        self.assertEqual(cmd[:3], ["gh", "pr", "create"])
        body = cmd[cmd.index("--body") + 1]
        self.assertIn(f"Upstream-PR: 235@{PR_HEAD}", body)
        self.assertIn(
            "https://github.com/facebook/chef-cookbooks/pull/235", body
        )
        mock_issue.assert_not_called()

    def test_updates_existing_pr(self) -> None:
        """Test an open pending PR is edited instead of duplicated."""
        bot = make_bot(pending={"fb_foo": 235})
        _, mock_run, _ = self._run(
            bot,
            {f"{PR_HEAD}:cookbooks/fb_foo"},
            existing_pr={"number": 9, "headRefName": "x"},
        )
        cmd = mock_run.call_args.args[0]
        self.assertEqual(cmd[:4], ["gh", "pr", "edit", "9"])

    def test_dry_run_does_not_push(self) -> None:
        """Test dry-run builds the branch but doesn't push or open PRs."""
        bot = make_bot(pending={"fb_foo": 235}, dry_run=True)
        mock_git, mock_run, _ = self._run(bot, {f"{PR_HEAD}:cookbooks/fb_foo"})
        self.assertFalse(any(c[0] == "push" for c in git_calls(mock_git)))
        mock_run.assert_not_called()

    def test_up_to_date(self) -> None:
        """Test nothing happens when the cookbook matches the PR head."""
        bot = make_bot(pending={"fb_foo": 235})
        mock_git, mock_run, _ = self._run(
            bot, {f"{PR_HEAD}:cookbooks/fb_foo"}, same=True
        )
        mock_git.assert_not_called()
        mock_run.assert_not_called()

    def test_pr_missing_cookbook(self) -> None:
        """Test a PR that doesn't contain the cookbook is skipped."""
        bot = make_bot(pending={"fb_foo": 235})
        mock_git, mock_run, _ = self._run(bot, set())
        mock_git.assert_not_called()
        mock_run.assert_not_called()

    def test_local_changes_file_issue(self) -> None:
        """Test local edits since the last sync block it and file an issue."""
        bot = make_bot(pending={"fb_foo": 235})
        mock_git, mock_run, mock_issue = self._run(
            bot,
            {f"{PR_HEAD}:cookbooks/fb_foo", f"{LAST_SYNC}:cookbooks/fb_foo"},
            local_unchanged=False,
            last=LAST_SYNC,
        )
        mock_issue.assert_called_once_with(
            ["fb_foo"], commit=PR_HEAD, dry_run=False
        )
        mock_git.assert_not_called()

    def test_no_local_changes_since_last_sync(self) -> None:
        """Test an untouched cookbook is updated to a newer PR head."""
        bot = make_bot(pending={"fb_foo": 235})
        mock_git, _, mock_issue = self._run(
            bot,
            {f"{PR_HEAD}:cookbooks/fb_foo", f"{LAST_SYNC}:cookbooks/fb_foo"},
            local_unchanged=True,
            last=LAST_SYNC,
        )
        mock_issue.assert_not_called()
        self.assertTrue(any(c[0] == "commit" for c in git_calls(mock_git)))


STALE = "Remove stale pending_cookbooks entry for"
CLOSED = "Upstream PR closed for pending cookbook"


class TestProcessPendingCookbooks(unittest.TestCase):
    """Test dispatching each pending cookbook to the right handling."""

    def _run(
        self,
        bot,
        exists: Set[str],
        open_issues: Optional[List[Dict]] = None,
        sync_side_effect=None,
        pr_state: Optional[str] = "OPEN",
    ):
        """
        Run process_pending_cookbooks for the fb upstream, with gh
        answering issue searches from open_issues and PR views with
        pr_state (None makes the PR view fail).

        Returns:
            Tuple of (sync mock, close-PR mock, run mock, comment mock)
        """
        issues = open_issues or []

        def _run(cmd: List[str]) -> str:
            if cmd[:3] == ["gh", "issue", "list"]:
                search = cmd[cmd.index("--search") + 1]
                return json.dumps(
                    [
                        i
                        for i in issues
                        if i["title"].startswith(search.split(" in:")[0])
                    ]
                )
            if cmd[:3] == ["gh", "pr", "view"]:
                if pr_state is None:
                    raise RuntimeError("gh: not found")
                return json.dumps({"state": pr_state})
            return ""

        with patch.object(
            linecook_module, "try_git", side_effect=fake_cat_file(exists)
        ), patch.object(
            linecook_module, "run", side_effect=_run
        ) as mock_run, patch.object(
            bot, "sync_pending_cookbook", side_effect=sync_side_effect
        ) as mock_sync, patch.object(
            bot, "_close_pending_pr"
        ) as mock_close, patch.object(
            bot, "add_comment"
        ) as mock_comment:
            bot.process_pending_cookbooks(bot.upstreams["fb"])
        return mock_sync, mock_close, mock_run, mock_comment

    def _cmds(self, mock_run: MagicMock, *prefix: str) -> List[List[str]]:
        """Return the gh commands run that start with prefix."""
        return [
            c.args[0]
            for c in mock_run.call_args_list
            if c.args[0][: len(prefix)] == list(prefix)
        ]

    def test_not_local_ignored(self) -> None:
        """Test pending cookbooks that aren't local are ignored."""
        bot = make_bot(pending={"fb_foo": 235})
        mock_sync, mock_close, mock_run, _ = self._run(
            bot, {"fb_upstream/main:cookbooks/fb_foo"}
        )
        mock_sync.assert_not_called()
        mock_close.assert_not_called()
        # Only the two issue listings
        self.assertEqual(mock_run.call_count, 2)

    def test_pending_is_synced(self) -> None:
        """Test local pending cookbooks with an open PR are synced."""
        bot = make_bot(pending={"fb_foo": 235})
        mock_sync, mock_close, mock_run, _ = self._run(
            bot, {"main:cookbooks/fb_foo"}
        )
        mock_sync.assert_called_once_with("fb_foo", 235, bot.upstreams["fb"])
        mock_close.assert_not_called()
        self.assertEqual(
            self._cmds(mock_run, "gh", "pr", "view"),
            [
                [
                    "gh",
                    "pr",
                    "view",
                    "235",
                    "--repo",
                    "facebook/chef-cookbooks",
                    "--json",
                    "state",
                ]
            ],
        )

    def test_unknown_pr_state_still_synced(self) -> None:
        """Test a failed PR state lookup doesn't stop syncing."""
        bot = make_bot(pending={"fb_foo": 235})
        mock_sync, _, _, _ = self._run(
            bot, {"main:cookbooks/fb_foo"}, pr_state=None
        )
        mock_sync.assert_called_once()

    def test_closed_pr_files_issue(self) -> None:
        """Test a PR closed without merging files an issue, no sync."""
        bot = make_bot(pending={"fb_foo": 235})
        mock_sync, _, mock_run, _ = self._run(
            bot, {"main:cookbooks/fb_foo"}, pr_state="CLOSED"
        )
        mock_sync.assert_not_called()
        creates = self._cmds(mock_run, "gh", "issue", "create")
        self.assertEqual(len(creates), 1)
        self.assertIn(f"{CLOSED} fb_foo", creates[0])
        body = creates[0][creates[0].index("--body") + 1]
        self.assertIn(
            "https://github.com/facebook/chef-cookbooks/pull/235", body
        )

    def test_closed_pr_issue_not_duplicated(self) -> None:
        """Test an open closed-PR issue is neither refiled nor closed."""
        bot = make_bot(pending={"fb_foo": 235})
        _, _, mock_run, mock_comment = self._run(
            bot,
            {"main:cookbooks/fb_foo"},
            open_issues=[{"number": 5, "title": f"{CLOSED} fb_foo"}],
            pr_state="CLOSED",
        )
        self.assertEqual(self._cmds(mock_run, "gh", "issue", "create"), [])
        self.assertEqual(self._cmds(mock_run, "gh", "issue", "close"), [])
        mock_comment.assert_not_called()

    def test_closed_pr_issue_closes_when_reopened(self) -> None:
        """Test the closed-PR issue closes once the PR is open again."""
        bot = make_bot(pending={"fb_foo": 235})
        mock_sync, _, mock_run, _ = self._run(
            bot,
            {"main:cookbooks/fb_foo"},
            open_issues=[{"number": 5, "title": f"{CLOSED} fb_foo"}],
            pr_state="OPEN",
        )
        mock_sync.assert_called_once()
        self.assertEqual(
            self._cmds(mock_run, "gh", "issue", "close"),
            [["gh", "issue", "close", "5"]],
        )

    def test_closed_pr_issue_kept_when_state_unknown(self) -> None:
        """Test the closed-PR issue stays open if the state is unknown."""
        bot = make_bot(pending={"fb_foo": 235})
        _, _, mock_run, _ = self._run(
            bot,
            {"main:cookbooks/fb_foo"},
            open_issues=[{"number": 5, "title": f"{CLOSED} fb_foo"}],
            pr_state=None,
        )
        self.assertEqual(self._cmds(mock_run, "gh", "issue", "close"), [])

    def test_graduated_files_issue_and_closes_pr(self) -> None:
        """Test a landed cookbook closes its PR and asks for cleanup."""
        bot = make_bot(pending={"fb_foo": 235})
        mock_sync, mock_close, mock_run, _ = self._run(
            bot,
            {"main:cookbooks/fb_foo", "fb_upstream/main:cookbooks/fb_foo"},
        )
        mock_sync.assert_not_called()
        mock_close.assert_called_once_with("fb_foo", bot.upstreams["fb"])
        creates = self._cmds(mock_run, "gh", "issue", "create")
        self.assertEqual(len(creates), 1)
        self.assertIn(f"{STALE} fb_foo", creates[0])
        # Landed cookbooks don't need the PR state
        self.assertEqual(self._cmds(mock_run, "gh", "pr", "view"), [])

    def test_graduated_issue_not_duplicated(self) -> None:
        """Test an already-open stale issue isn't filed again."""
        bot = make_bot(pending={"fb_foo": 235})
        _, _, mock_run, _ = self._run(
            bot,
            {"main:cookbooks/fb_foo", "fb_upstream/main:cookbooks/fb_foo"},
            open_issues=[{"number": 3, "title": f"{STALE} fb_foo"}],
        )
        self.assertEqual(self._cmds(mock_run, "gh", "issue", "create"), [])

    def test_closes_issues_once_entry_removed(self) -> None:
        """Test issues close for removed entries of this upstream only."""
        bot = make_bot(pending={})
        _, _, mock_run, mock_comment = self._run(
            bot,
            set(),
            open_issues=[
                {"number": 3, "title": f"{STALE} fb_foo"},
                {"number": 4, "title": f"{STALE} pd_bar"},
                {"number": 5, "title": f"{CLOSED} fb_baz"},
                {"number": 6, "title": f"{CLOSED} pd_qux"},
            ],
        )
        self.assertEqual(
            [c.args[0] for c in mock_comment.call_args_list], [3, 5]
        )
        self.assertEqual(
            self._cmds(mock_run, "gh", "issue", "close"),
            [["gh", "issue", "close", "3"], ["gh", "issue", "close", "5"]],
        )

    def test_error_does_not_stop_others(self) -> None:
        """Test one failing pending cookbook doesn't block the rest."""
        bot = make_bot(pending={"fb_bad": 1, "fb_good": 2})
        mock_sync, _, _, _ = self._run(
            bot,
            {"main:cookbooks/fb_bad", "main:cookbooks/fb_good"},
            sync_side_effect=[RuntimeError("boom"), None],
        )
        self.assertEqual(mock_sync.call_count, 2)


class TestGithubRepo(unittest.TestCase):
    """Test parsing GitHub owner/name from upstream URLs."""

    def test_url_forms(self) -> None:
        """Test HTTPS, www, SSH, and non-GitHub URLs."""
        bot = make_bot()
        cases = {
            "https://github.com/facebook/chef-cookbooks.git": (
                "facebook/chef-cookbooks"
            ),
            "https://www.github.com/facebook/chef-cookbooks": (
                "facebook/chef-cookbooks"
            ),
            "https://github.com/o/r/": "o/r",
            "git@github.com:o/r.git": "o/r",
            "https://gitlab.com/o/r.git": None,
        }
        for url, expected in cases.items():
            upstream = {**bot.upstreams["fb"], "repo_url": url}
            self.assertEqual(bot._github_repo(upstream), expected, url)

    @patch.object(linecook_module, "run")
    def test_pr_state_not_github(self, mock_run: MagicMock) -> None:
        """Test non-GitHub upstreams don't call the API."""
        bot = make_bot()
        upstream = {**bot.upstreams["fb"], "repo_url": "https://x.org/r.git"}
        self.assertIsNone(bot.upstream_pr_state(235, upstream))
        mock_run.assert_not_called()


class TestGraduationDuringSync(unittest.TestCase):
    """Test graduating cookbooks inside the normal sync."""

    @patch.object(linecook_module.LineCook, "cherry_pick_with_trailer")
    @patch.object(linecook_module.LineCook, "_replace_cookbook_tree")
    @patch.object(linecook_module.LineCook, "list_local_cookbooks")
    @patch.object(linecook_module, "git")
    def test_graduates_at_first_touching_commit(
        self,
        mock_git: MagicMock,
        mock_list: MagicMock,
        mock_replace: MagicMock,
        mock_cherry_pick: MagicMock,
    ) -> None:
        """Test the snapshot happens once, carrying the normal trailer."""
        files = {
            "c1": "cookbooks/fb_apache/a.rb",
            "c2": "cookbooks/fb_foo/metadata.rb\ncookbooks/fb_apache/b.rb",
            "c3": "cookbooks/fb_foo/recipes/default.rb",
        }

        def _git(*args: str) -> str:
            if args[0] == "show":
                return files[args[-1]]
            return ""

        mock_git.side_effect = _git
        mock_list.return_value = ["fb_apache", "fb_foo"]
        mock_replace.return_value = True
        # c2's cherry-pick finds fb_foo already applied but applies fb_apache
        mock_cherry_pick.return_value = True

        bot = make_bot(pending={"fb_foo": 235})
        applied, conflict, _, graduated = bot._process_commits_for_sync(
            ["c1", "c2", "c3"], bot.upstreams["fb"], {"fb_foo"}
        )

        mock_replace.assert_called_once_with("fb_foo", "c2")
        commits = [c for c in git_calls(mock_git) if c[0] == "commit"]
        self.assertEqual(len(commits), 1)
        self.assertIn("Upstream-Commit: c2", commits[0][2])
        self.assertIn("Graduate fb_foo", commits[0][2])
        self.assertEqual(applied, ["c1", "c2", "c3"])
        self.assertFalse(conflict)
        self.assertEqual(graduated, ["fb_foo"])
        self.assertEqual(mock_cherry_pick.call_count, 3)

    @patch.object(linecook_module.LineCook, "detect_local_changes")
    @patch.object(linecook_module.LineCook, "create_conflict_issue")
    @patch.object(linecook_module.LineCook, "cherry_pick_with_trailer")
    @patch.object(linecook_module.LineCook, "_replace_cookbook_tree")
    @patch.object(linecook_module.LineCook, "list_local_cookbooks")
    @patch.object(linecook_module, "git")
    def test_conflict_undoes_graduation(
        self,
        mock_git: MagicMock,
        mock_list: MagicMock,
        mock_replace: MagicMock,
        mock_cherry_pick: MagicMock,
        mock_conflict_issue: MagicMock,
        mock_local_changes: MagicMock,
    ) -> None:
        """
        Test a conflict on the graduating commit undoes the graduation,
        so its trailer can't move the pointer past unapplied changes.
        """
        files = {
            "c1": "cookbooks/fb_apache/a.rb",
            "c2": "cookbooks/fb_foo/metadata.rb\ncookbooks/fb_apache/b.rb",
            "c3": "cookbooks/fb_foo/recipes/default.rb",
        }

        def _git(*args: str) -> str:
            if args[0] == "show":
                return files[args[-1]]
            if args == ("rev-parse", "HEAD"):
                return "head-after-c1"
            return ""

        mock_git.side_effect = _git
        mock_list.return_value = ["fb_apache", "fb_foo"]
        mock_replace.return_value = True
        mock_local_changes.return_value = True
        # c1 applies; c2's fb_apache changes conflict
        mock_cherry_pick.side_effect = [True, RuntimeError("Conflict")]

        bot = make_bot(pending={"fb_foo": 235})
        applied, conflict, _, graduated = bot._process_commits_for_sync(
            ["c1", "c2", "c3"], bot.upstreams["fb"], {"fb_foo"}
        )

        self.assertTrue(conflict)
        self.assertEqual(applied, ["c1"])
        self.assertEqual(graduated, [])
        calls = git_calls(mock_git)
        # Graduation was committed, then reset away
        grad = calls.index(next(c for c in calls if c[0] == "commit"))
        self.assertIn(("reset", "--hard", "head-after-c1"), calls[grad:])
        mock_conflict_issue.assert_called_once()
        self.assertEqual(mock_conflict_issue.call_args.kwargs["commit"], "c2")
        # Stops at the conflict: c3 is never tried
        self.assertEqual(mock_cherry_pick.call_count, 2)

    @patch.object(linecook_module.LineCook, "_process_commits_for_sync")
    @patch.object(linecook_module.LineCook, "graduating_pending_cookbooks")
    @patch.object(linecook_module.LineCook, "process_pending_cookbooks")
    @patch.object(linecook_module.LineCook, "close_resolved_conflict_issues")
    @patch.object(linecook_module.LineCook, "upstream_commits_since")
    @patch.object(linecook_module.LineCook, "get_current_pointer")
    @patch.object(linecook_module, "git")
    def test_sync_upstream_wires_pending(
        self,
        mock_git: MagicMock,
        mock_pointer: MagicMock,
        mock_commits: MagicMock,
        mock_close: MagicMock,
        mock_process: MagicMock,
        mock_graduating: MagicMock,
        mock_process_commits: MagicMock,
    ) -> None:
        """Test _sync_upstream handles pending cookbooks and graduation."""
        mock_pointer.return_value = "ptr"
        mock_commits.return_value = ["c1"]
        mock_graduating.return_value = {"fb_foo"}
        mock_process_commits.return_value = (
            ["c1"],
            False,
            "branch",
            ["fb_foo"],
        )

        bot = make_bot(pending={"fb_foo": 235}, dry_run=True)
        with patch.object(bot, "_push_and_create_sync_pr") as mock_push:
            bot._sync_upstream(bot.upstreams["fb"])

        mock_process.assert_called_once_with(bot.upstreams["fb"])
        mock_graduating.assert_called_once_with(bot.upstreams["fb"], "ptr")
        mock_process_commits.assert_called_once_with(
            ["c1"], bot.upstreams["fb"], {"fb_foo"}
        )
        # The graduated cookbooks reach the sync PR
        self.assertEqual(mock_push.call_args.args[-1], ["fb_foo"])


class TestGraduationWarning(unittest.TestCase):
    """Test the sync PR warns about graduated cookbooks."""

    @patch.object(linecook_module, "git")
    def test_warning_names_graduated_cookbooks(
        self, mock_git: MagicMock
    ) -> None:
        """Test the PR body warns that graduated cookbooks are replaced."""
        mock_git.return_value = "Add fb_foo"
        bot = make_bot(pending={"fb_foo": 235})
        _, body = bot.pr_title_and_description_from_commits(
            ["c" * 40], "Upstream-Commit", ["fb_foo", "fb_bar"]
        )
        self.assertIn("[!WARNING]", body)
        self.assertIn("graduates `fb_foo`, `fb_bar`", body)
        self.assertIn("local changes", body)
        # The trailers still follow
        self.assertIn("Upstream-Commit: " + "c" * 40, body)

    @patch.object(linecook_module, "git")
    def test_no_warning_without_graduation(self, mock_git: MagicMock) -> None:
        """Test ordinary sync PRs have no graduation warning."""
        mock_git.return_value = "Fix fb_apache"
        bot = make_bot()
        empty: List[Optional[List[str]]] = [None, []]
        for graduated in empty:
            _, body = bot.pr_title_and_description_from_commits(
                ["c" * 40], "Upstream-Commit", graduated
            )
            self.assertNotIn("[!WARNING]", body)

    @patch.object(linecook_module, "git")
    @patch.object(linecook_module, "run")
    def test_create_and_update_pass_warning(
        self, mock_run: MagicMock, mock_git: MagicMock
    ) -> None:
        """Test both creating and updating the sync PR carry the warning."""
        mock_git.return_value = "Add fb_foo"
        mock_run.return_value = "https://github.com/o/r/pull/7"
        bot = make_bot(pending={"fb_foo": 235})
        bot.create_pr("b", ["c" * 40], "Upstream-Commit", ["fb_foo"])
        bot.update_pr_body(7, ["c" * 40], "Upstream-Commit", ["fb_foo"])
        for c in mock_run.call_args_list:
            cmd = c.args[0]
            self.assertIn("[!WARNING]", cmd[cmd.index("--body") + 1])


if __name__ == "__main__":
    unittest.main()
