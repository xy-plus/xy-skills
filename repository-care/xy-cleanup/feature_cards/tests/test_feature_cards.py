import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


ROOT = next(
    parent for parent in Path(__file__).resolve().parents if (parent / ".git").exists()
)
REPOSITORY_CARE = ROOT / "repository-care"
XY_CLEANUP_DIRECTORY = REPOSITORY_CARE / "xy-cleanup"
sys.path.insert(0, str(REPOSITORY_CARE / "tests"))
sys.path.insert(0, str(XY_CLEANUP_DIRECTORY / "feature_cards"))
sys.path.insert(0, str(XY_CLEANUP_DIRECTORY / "decision_page"))

from map_fixture import (  # noqa: E402
    make_cleanup_repo,
    read_feature_map,
    write_feature_map,
)
import decision_page  # noqa: E402
import feature_cards  # noqa: E402


COMMAND = XY_CLEANUP_DIRECTORY / "feature_cards" / "feature_cards.py"


def card(feature_id, **changes):
    value = {
        "feature": feature_id,
        "used": [
            {
                "who": f"现在有人用 {feature_id}。",
                "evidence": f"README 实际使用记录提到 {feature_id}。",
            }
        ],
        "unused": [],
        "changed": [],
        "todo": [],
        "map_issues": [],
        "suggestion": [],
        "cross_feature_changes": [],
        "item_changes": [],
        "recommended": "留",
    }
    value.update(changes)
    return value


def unused_card(**changes):
    item = {
        "what": "旧版入口。", "evidence": "README 没有列它。",
        "reverse_search": "检查本仓全部分支、tag、发布产物和说明，没有其他引用。",
        "lines": 3, "risk": "脚本可能仍在调用。",
    }
    item.update(changes)
    return card("alpha", used=[], unused=[item])


class FeatureCardsTest(unittest.TestCase):
    def test_reask_on_cross_feature_change_precedes_suggestion_approval(self):
        skill = (XY_CLEANUP_DIRECTORY / "SKILL.md").read_text(encoding="utf-8")

        self.assertIn(
            "被连带改动的功能选了「留，下次还问我」时，即使该改动已列在「照建议」卡片里，也先不做改它的部分，停下问用户，并把回答原样交终审；这条优先于随「照建议」获批。",
            skill,
        )

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)
        self.primary = make_cleanup_repo(self)
        subprocess.run(
            ["git", "-C", str(self.primary), "config", "user.name", "Test"], check=True
        )
        subprocess.run(
            [
                "git",
                "-C",
                str(self.primary),
                "config",
                "user.email",
                "test@example.com",
            ],
            check=True,
        )
        self._commit_repository_at(self.primary, "初始提交")
        self.repository = self.directory / "linked-repository"
        subprocess.run(
            [
                "git",
                "-C",
                str(self.primary),
                "worktree",
                "add",
                "--detach",
                str(self.repository),
                "HEAD",
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        self.output = self.directory / "decisions.json"

    def test_decision_page_omits_reason_status_and_items(self):
        document = self._features()
        pending = [document]
        while pending:
            feature_document = pending.pop()
            feature_document["items"] = [
                {"id": item["id"], "text": item["text"]}
                for item in feature_document["items"]
            ]
            pending.extend(feature_document["children"])
        document["children"][0]["items"] = [
            {"id": "core", "text": "用户能取得 alpha 的结果。"}
        ]
        self._save_features(document)
        self._commit_repository("去掉图上审批状态")

        result = self.run_cards([card("alpha")], scope=("alpha",), review="全部")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        decision = self.first_decision_item()
        rendered = "\n".join(decision["lines"] + decision["details"]["lines"])
        self.assertIn("为什么\t让功能容易使用。", rendered)
        self.assertNotIn("起草", rendered)
        self.assertNotIn("等你拍板", rendered)
        self.assertNotIn("用户能取得 alpha 的结果。", rendered)

    def write_cards(self, cards):
        paths = []
        for index, value in enumerate(cards):
            path = self.directory / f"card-{index}.json"
            path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
            paths.append(path)
        return paths

    def build_card_command(self, scope=("全部",), review="全部"):
        return [
            sys.executable,
            "-B",
            str(COMMAND),
            "--repo",
            str(self.repository),
            "--scope",
            *scope,
            "--review",
            review,
        ]

    def run_cards(self, cards, scope=("全部",), review="全部", add_args=()):
        arguments = self.build_card_command(scope, review)
        paths = self.write_cards(cards)
        return self.run_card_paths(paths, arguments, add_args)

    def run_card_paths(self, paths, arguments, add_args=()):
        arguments.extend(("--cards", *(str(path) for path in paths)))
        arguments.extend(("--output", str(self.output), *add_args))
        return subprocess.run(arguments, capture_output=True, text=True, check=False)

    def default_cards(self):
        return [card("root"), card("alpha"), card("beta")]

    def first_decision_item(self):
        decisions = json.loads(self.output.read_text(encoding="utf-8"))
        return decisions["groups"][0]["items"][0]

    def test_cards_use_the_shared_json_shape_checker(self):
        with patch.object(
            feature_cards,
            "check_value",
            wraps=feature_cards.check_value,
        ) as shared_check:
            problems = feature_cards._card_errors(card("alpha"), "卡片")

        self.assertEqual(problems, [])
        self.assertTrue(shared_check.called)

    def test_rejects_missing_or_empty_reverse_search(self):
        self._set_used_by_repositories([])
        for missing in (True, False):
            with self.subTest(missing=missing):
                value = unused_card()
                if missing:
                    value["unused"][0].pop("reverse_search")
                else:
                    value["unused"][0]["reverse_search"] = ""

                result = self.run_cards([value], scope=("alpha",), review="全部")

                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                expected = "缺少字段" if missing else "不能为空"
                self.assertIn(expected, result.stdout + result.stderr)

    def test_missing_registered_repository_blocks_only_unused_decisions(self):
        self._set_used_by_repositories(["../missing-reverse-source"])

        result = self.run_cards([unused_card()], scope=("alpha",), review="全部")

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        output = result.stdout + result.stderr
        self.assertIn("反查不完整，不能判没人用", output)
        self.assertIn("missing-reverse-source", output)

        result = self.run_cards([card("alpha")], scope=("alpha",), review="全部")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_registered_repository_paths_resolve_from_primary_checkout(self):
        reverse_source = self.directory / "reverse-source"
        self._make_git_repository(reverse_source)
        self._set_used_by_repositories([os.path.relpath(reverse_source, self.primary)])
        deep_checkout = self.directory / "isolated" / "nested" / "worktree"
        deep_checkout.parent.mkdir(parents=True)
        worktree_args = [
            "git", "-C", str(self.repository), "worktree", "add", "--detach",
            str(deep_checkout), "HEAD",
        ]
        subprocess.run(worktree_args, check=True, capture_output=True, text=True)
        self.repository = deep_checkout
        self.assertEqual(feature_cards.primary_checkout_path(self.repository), self.primary)

        result = self.run_cards(
            [unused_card(reverse_search="检查登记仓，没有产品代码引用。")],
            scope=("alpha",),
            review="全部",
        )

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_missing_used_by_repositories_blocks_unused_decisions(self):
        result = self.run_cards([unused_card()], scope=("alpha",), review="全部")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(
            "根功能还没登记 used_by_repositories，反查范围没定，不能判没人用；"
            "先按清扫第 2 步问用户，按回答写进去（不查别的仓写 []）。",
            result.stderr,
        )

    def test_empty_used_by_repositories_allows_unused_decisions(self):
        self._set_used_by_repositories([])
        result = self.run_cards([unused_card()], scope=("alpha",), review="全部")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        decisions = json.loads(self.output.read_text(encoding="utf-8"))
        self.assertIs(decision_page.validate_decisions(decisions), decisions)

    def test_three_level_feature_title_lists_each_ancestor_from_root(self):
        self._add_alpha_child_feature(self.repository)
        self._commit_repository("添加 Alpha 子功能")

        result = self.run_cards(
            [card("root"), card("alpha"), card("alpha-child"), card("beta")]
        )

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        items = json.loads(self.output.read_text(encoding="utf-8"))["groups"][0][
            "items"
        ]
        child = next(item for item in items if item["id"] == "alpha-child")
        self.assertEqual(child["title"], "Root › Alpha › Alpha 子功能")
        root = next(item for item in items if item["id"] == "root")
        self.assertEqual(root["title"], "Root")

    def test_scoped_feature_title_still_starts_at_the_map_root(self):
        self._add_alpha_child_feature(self.repository)
        self._commit_repository("添加 Alpha 子功能")

        result = self.run_cards(
            [card("alpha-child")], scope=("alpha-child",), review="全部"
        )

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        item = json.loads(self.output.read_text(encoding="utf-8"))["groups"][0][
            "items"
        ][0]
        self.assertEqual(item["title"], "Root › Alpha › Alpha 子功能")

    def test_front_lines_put_what_usage_and_actions_in_order(self):
        value = card(
            "alpha",
            used=[
                {"who": "值班人员用 alpha 看状态。", "evidence": "查值班配置。"},
                {"who": "维护者用 alpha 改配置。", "evidence": "查维护脚本。"},
            ],
            unused=[
                {
                    "what": "旧版导出按钮。",
                    "evidence": "README 未提到。",
                "reverse_search": "检查本仓各分支、tag 和发布产物，没有其他引用。",
                    "lines": 1,
                    "risk": "旧调用方可能还在用。",
                }
            ],
            suggestion=["删除旧 alpha 入口。"],
            map_issues=["把 alpha 的功能说明改成人话。"],
            recommended="照建议",
        )
        self._set_used_by_repositories([])

        result = self.run_cards([value], scope=("alpha",), review="全部")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        item = json.loads(self.output.read_text(encoding="utf-8"))["groups"][0][
            "items"
        ][0]
        self.assertEqual(
            item["lines"],
            [
                "要什么\t提供 alpha 功能。",
                "谁在用\t值班人员用 alpha 看状态；维护者用 alpha 改配置。没人用：旧版导出按钮。",
                "照建议会做\t删除旧 alpha 入口；改图上文字 1 处，见细节。",
            ],
        )
        self.assertEqual(
            [line for line in item["lines"] if line.startswith("谁在用\t")],
            ["谁在用\t值班人员用 alpha 看状态；维护者用 alpha 改配置。没人用：旧版导出按钮。"],
        )
        self.assertFalse(any(line.startswith("没人用") for line in item["lines"]))

    def test_multiple_used_who_are_joined_with_mixed_periods(self):
        value = card(
            "alpha",
            used=[
                {"who": "值班人员看 alpha 状态。", "evidence": "查值班配置。"},
                {"who": "维护者改 alpha 配置", "evidence": "查维护脚本。"},
            ],
        )

        result = self.run_cards([value], scope=("alpha",), review="全部")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(
            self.first_decision_item()["lines"][1],
            "谁在用\t值班人员看 alpha 状态；维护者改 alpha 配置。",
        )

    def test_multiple_unused_descriptions_are_joined_once(self):
        value = card(
            "alpha",
            used=[],
            unused=[
                {
                    "what": "旧版导出按钮。",
                    "evidence": "README 未提到。",
                    "reverse_search": "检查本仓各分支、tag 和说明，没有其他引用。",
                    "lines": 1,
                    "risk": "旧调用方可能还在用。",
                },
                {
                    "what": "调试命令",
                    "evidence": "仓内没有调用。",
                    "reverse_search": "检查本仓全部分支、tag、发布产物和说明，没有其他引用。",
                    "lines": 2,
                    "risk": "维护者可能手工使用。",
                },
            ],
        )
        self._set_used_by_repositories([])

        result = self.run_cards([value], scope=("alpha",), review="全部")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(
            self.first_decision_item()["lines"],
            [
                "要什么\t提供 alpha 功能。",
                "谁在用\t没人用：旧版导出按钮；调试命令。",
            ],
        )

    def test_multiple_suggestions_are_joined_with_mixed_periods(self):
        value = card(
            "alpha",
            suggestion=["删除旧 alpha 入口。", "保留新版入口"],
            recommended="照建议",
        )

        result = self.run_cards([value], scope=("alpha",), review="全部")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(
            self.first_decision_item()["lines"][-1],
            "照建议会做\t删除旧 alpha 入口；保留新版入口。",
        )

    def test_only_map_issues_produce_one_summarized_action_line(self):
        value = card(
            "alpha",
            map_issues=["改 alpha 的功能说明。", "补上 alpha 的条目。"],
            recommended="照建议",
        )

        result = self.run_cards([value], scope=("alpha",), review="全部")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        action_lines = [
            line
            for line in self.first_decision_item()["lines"]
            if line.startswith("照建议会做\t")
        ]
        self.assertEqual(action_lines, ["照建议会做\t改图上文字 2 处，见细节。"])

    def test_approved_changed_what_shows_its_previous_wording(self):
        self._commit_repository("初始提交")
        self._record_and_commit("全部", "认可全图")
        document = self._features()
        document["children"][0]["what"] = "现在的 alpha 功能说明。"
        self._save_features(document)
        self._commit_repository("改写 alpha 说明")

        result = self.run_cards([card("alpha")], scope=("alpha",), review="变过的")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        item = self.first_decision_item()
        self.assertEqual(
            item["lines"][:2],
            ["要什么\t现在的 alpha 功能说明。", "原来\t提供 alpha 功能。"],
        )

    def test_cards_read_approved_wording_across_single_file_to_split_migration(self):
        self._commit_repository("初始提交")
        document = self._features()
        shutil.rmtree(self.repository / "repo-map" / "features")
        legacy_path = self.repository / "repo-map" / "features.json"
        legacy_path.write_text(
            json.dumps(document, ensure_ascii=False) + "\n", encoding="utf-8"
        )
        self._commit_repository("旧单文件认可快照")
        legacy_commit = subprocess.run(
            ["git", "-C", str(self.repository), "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        approved_path = self.repository / "repo-map" / "approved.json"
        approved_path.write_text(
            json.dumps(
                {
                    feature_id: legacy_commit
                    for feature_id in ("root", "alpha", "beta")
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        self._commit_repository("记录旧快照认可提交")
        self._save_features(document)
        document["children"][0]["what"] = "新布局下的 alpha 功能说明。"
        self._save_features(document)
        self._commit_repository("迁移并更新 alpha 说明")

        result = self.run_cards([card("alpha")], scope=("alpha",), review="变过的")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(
            self.first_decision_item()["lines"][:2],
            [
                "要什么\t新布局下的 alpha 功能说明。",
                "原来\t提供 alpha 功能。",
            ],
        )

    def test_registered_items_are_not_repeated_on_the_decision_page(self):
        document = self._features()
        alpha = document["children"][0]
        alpha["items"].append(
            {"id": "extra", "text": "提供 alpha 附加能力。"}
        )
        self._save_features(document)
        self._commit_repository("初始提交")
        self._record_and_commit("全部", "认可全图")
        document = self._features()
        alpha = document["children"][0]
        alpha["items"][0]["text"] = "提供新版 alpha 功能。"
        self._save_features(document)
        self._commit_repository("更新 alpha 草稿")

        value = card(
            "alpha",
            suggestion=["删除旧 alpha 入口。"],
            recommended="照建议",
        )
        result = self.run_cards([value], scope=("alpha",), review="变过的")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        item = self.first_decision_item()
        self.assertEqual(
            item["lines"],
            [
                "要什么\t提供 alpha 功能。",
                "谁在用\t现在有人用 alpha。",
                "照建议会做\t删除旧 alpha 入口。",
            ],
        )
        self.assertEqual(item["details"]["title"], "细节：理由、依据 1 条")
        self.assertFalse(any("提供新版 alpha 功能" in line for line in item["details"]["lines"]))
        self.assertFalse(any("提供 alpha 附加能力" in line for line in item["details"]["lines"]))

    def test_changed_reason_and_changes_have_no_reason_status(self):
        self._commit_repository("初始提交")
        self._record_and_commit("全部", "认可全图")
        document = self._features()
        document["children"][0]["why"] = "alpha 让用户更快完成工作。"
        self._save_features(document)
        self._commit_repository("改写 alpha 理由")

        result = self.run_cards(
            [card("alpha", changed=["改了 alpha 的实现。"])],
            scope=("alpha",),
            review="变过的",
        )

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        details = self.first_decision_item()["details"]
        self.assertEqual(
            details,
            {
                "title": "细节：理由、变了什么 1 条、依据 1 条",
                "lines": [
                    "为什么\talpha 让用户更快完成工作。",
                    "原来\t让功能容易使用。",
                    "变了什么\t改了 alpha 的实现。",
                    "在用的依据\tREADME 实际使用记录提到 alpha。",
                ],
            },
        )

    def test_unapproved_items_are_not_listed_in_the_details(self):
        document = self._features()
        alpha = document["children"][0]
        alpha["why"] = "让 alpha 易于使用。"
        alpha["items"] = [
            {"id": "core", "text": "提供 alpha 核心能力。"},
            {"id": "extra", "text": "提供 alpha 附加能力。"},
        ]
        self._save_features(document)
        self._commit_repository("起草 alpha 条目")

        result = self.run_cards(
            [card("alpha")], scope=("alpha",), review="全部"
        )

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        item = json.loads(self.output.read_text(encoding="utf-8"))["groups"][0][
            "items"
        ][0]
        self.assertEqual(
            item["details"],
            {
                "title": "细节：理由、依据 1 条",
                "lines": [
                    "为什么\t让 alpha 易于使用。",
                    "在用的依据\tREADME 实际使用记录提到 alpha。",
                ],
            },
        )

    def test_front_contains_what_and_usage_without_repeating_items(self):
        document = self._features()
        document["children"][0]["items"] = [
            {"id": "core", "text": "alpha 的核心能力。"}
        ]
        self._save_features(document)
        self._commit_repository("起草 alpha 条目")

        result = self.run_cards([card("alpha")], scope=("alpha",), review="全部")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        item = self.first_decision_item()
        self.assertEqual(
            item["lines"][:2],
            ["要什么\t提供 alpha 功能。", "谁在用\t现在有人用 alpha。"],
        )
        self.assertNotIn("alpha 的核心能力。", "\n".join(item["lines"]))

    def test_details_summarize_and_list_card_evidence(self):
        document = self._features()
        alpha = document["children"][0]
        alpha["why"] = "让 alpha 有用。"
        alpha["items"] = [
            {"id": "core", "text": "提供 alpha 核心能力。"}
        ]
        self._save_features(document)
        self._commit_repository("起草 alpha 内容")
        value = card(
            "alpha",
            used=[{"who": "值班人员看状态。", "evidence": "查值班配置。"}],
            unused=[
                {
                    "what": "旧版导出按钮。",
                    "evidence": "查 README 和部署配置。",
                    "reverse_search": "检查本仓全部分支、tag、发布产物和说明，没有其他引用。",
                    "lines": 12,
                    "risk": "旧用户可能还在用。",
                }
            ],
            todo=["大问题还没解决。"],
            map_issues=["功能说明需要改。"],
        )
        self._set_used_by_repositories([])

        result = self.run_cards([value], scope=("alpha",), review="全部")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        details = self.first_decision_item()["details"]
        self.assertEqual(
            details,
            {
                "title": "细节：理由、依据 3 条、可减 12 行、风险 1 条、图上要改 1 处、TODO 大问题 1 条",
                "lines": [
                    "为什么\t让 alpha 有用。",
                    "在用的依据\t查值班配置。",
                    "没人用的依据\t查 README 和部署配置。",
                    "反查的依据\t检查本仓全部分支、tag、发布产物和说明，没有其他引用。",
                    "可减\t12 行",
                    "风险\t旧用户可能还在用。",
                    "图上要改\t功能说明需要改。",
                    "TODO 大问题\t大问题还没解决。",
                ],
            },
        )

    def test_recommendation_groups_put_changes_before_keeps(self):
        cards = self.default_cards()
        cards[1]["suggestion"] = ["删除 alpha 旧入口。"]
        cards[1]["recommended"] = "照建议"
        cards[2]["recommended"] = "不要这个功能"

        result = self.run_cards(cards)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        groups = json.loads(self.output.read_text(encoding="utf-8"))["groups"]
        self.assertEqual(
            [
                (group["title"], [item["id"] for item in group["items"]])
                for group in groups
            ],
            [
                ("建议改或删（2 个）", ["alpha", "beta"]),
                ("建议留着不动（1 个）", ["root"]),
            ],
        )

    def test_recommendation_page_omits_an_empty_group(self):
        result = self.run_cards(self.default_cards())

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        groups = json.loads(self.output.read_text(encoding="utf-8"))["groups"]
        self.assertEqual([group["title"] for group in groups], ["建议留着不动（3 个）"])

    def test_page_top_counts_plan_reasons_in_first_seen_order(self):
        self._commit_repository("初始提交")
        self._record_and_commit("alpha", "认可 alpha")
        document = self._features()
        document["children"][0]["what"] = "改过的 alpha 说明。"
        self._save_features(document)
        self._commit_repository("改 alpha 说明")

        result = self.run_cards(self.default_cards(), review="变过的")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        intro = json.loads(self.output.read_text(encoding="utf-8"))["intro"]
        self.assertEqual(
            intro[0], "本页 3 个功能：没有认可记录 2 个、认可后改过 1 个。"
        )

    def test_mixed_recommendations_explain_group_order(self):
        cards = self.default_cards()
        cards[1]["suggestion"] = ["删除 alpha 旧入口。"]
        cards[1]["recommended"] = "照建议"

        result = self.run_cards(cards)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        intro = json.loads(self.output.read_text(encoding="utf-8"))["intro"]
        self.assertTrue(intro[0].endswith("建议改或删的排在前面。"))

    def test_plan_with_no_changed_features_is_rejected(self):
        self._commit_repository("初始提交")
        self._record_and_commit("全部", "首次认可")

        result = self.run_cards([card("alpha")], review="变过的")

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("范围内没有变过的功能", result.stdout + result.stderr)
        self.assertFalse(self.output.exists())

    def test_parent_cannot_recommend_removing_its_children(self):
        cards = self.default_cards()
        cards[0]["recommended"] = "不要这个功能"

        result = self.run_cards(cards)

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("root", result.stdout + result.stderr)
        self.assertFalse(self.output.exists())

    def test_leaf_can_recommend_removal(self):
        cards = self.default_cards()
        cards[2]["recommended"] = "不要这个功能"

        result = self.run_cards(cards)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        decisions = json.loads(self.output.read_text(encoding="utf-8"))
        self.assertEqual(
            decisions["groups"][0]["items"][0]["recommended"],
            "不要这个功能",
        )

    def test_rejects_missing_extra_duplicate_and_unknown_cards(self):
        cases = (
            (self.default_cards()[:-1], ("全部",), "缺少卡片"),
            (
                [card("root"), card("alpha"), card("beta"), card("beta")],
                ("全部",),
                "重复卡片",
            ),
            ([card("alpha"), card("beta")], ("alpha",), "多出的卡片"),
            ([card("alpha"), card("missing")], ("alpha",), "未知功能"),
        )
        for cards, scope, label in cases:
            with self.subTest(label=label):
                self.output.unlink(missing_ok=True)
                result = self.run_cards(cards, scope=scope)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertFalse(self.output.exists())

    def test_used_entries_require_nonempty_who_and_evidence(self):
        cards = self.default_cards()
        cards[1]["used"][0]["evidence"] = "  "

        result = self.run_cards(cards)

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("卡片[1].used[0].evidence", result.stdout + result.stderr)

    def test_used_is_limited_to_three_entries(self):
        cards = self.default_cards()
        cards[1]["used"] = [
            {"who": f"使用者 {index}。", "evidence": f"依据 {index}。"}
            for index in range(4)
        ]

        result = self.run_cards(cards)

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("卡片[1].used 最多 3 条", result.stdout + result.stderr)

    def test_unapproved_feature_must_not_list_changes_since_approval(self):
        cards = [card("alpha", changed=["alpha 有改动。"])]

        result = self.run_cards(cards, scope=("alpha",), review="全部")

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(
            "alpha 没有认可记录，changed 必须为 []",
            result.stdout + result.stderr,
        )

    def test_map_issue_alone_is_enough_for_follow_recommendation(self):
        cards = [
            card(
                "alpha",
                map_issues=["把 alpha 的功能说明改成人话。"],
                recommended="照建议",
            )
        ]

        result = self.run_cards(cards, scope=("alpha",), review="全部")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        item = json.loads(self.output.read_text(encoding="utf-8"))["groups"][0][
            "items"
        ][0]
        self.assertIn("照建议", item["options"])

    def test_missing_or_duplicate_key_card_json_exits_two(self):
        arguments = self.build_card_command()
        paths = self.write_cards(self.default_cards())
        paths[0].write_text('{"feature":"root","feature":"root"}', encoding="utf-8")

        result = self.run_card_paths(paths, arguments.copy())

        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertFalse(self.output.exists())

        result = self.run_card_paths(
            [self.directory / "absent.json"], arguments.copy()
        )
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)

    def test_missing_required_arguments_exit_two(self):
        result = subprocess.run(
            ["python3", "-B", str(COMMAND)],
            capture_output=True,
            text=True,
            check=False,
        )

        self.assertEqual(result.returncode, 2)

    def _commit_repository(self, message):
        self._commit_repository_at(self.repository, message)

    def _features(self, repository=None):
        return read_feature_map(repository or self.repository)

    def _save_features(self, document, repository=None):
        write_feature_map(repository or self.repository, document)

    def _set_used_by_repositories(self, repositories):
        document = self._features()
        document["used_by_repositories"] = repositories
        self._save_features(document)
        self._commit_repository("登记反查仓")

    @staticmethod
    def _make_git_repository(path):
        path.mkdir(parents=True)
        subprocess.run(["git", "-C", str(path), "init", "-q"], check=True)

    @staticmethod
    def _add_alpha_child_feature(repository):
        document = read_feature_map(repository)
        alpha = document["children"][0]
        alpha["children"] = [
            {
                "id": "alpha-child",
                "title": "Alpha 子功能",
                "what": "提供 Alpha 子功能。",
                "why": "让 Alpha 子功能容易使用。",
                "directory": "alpha/child",
                "items": [
                    {
                        "id": "core",
                        "text": "用户可以使用 Alpha 子功能。",
                    }
                ],
                "children": [],
            }
        ]
        write_feature_map(repository, document)
        child_file = repository / "alpha" / "child" / "main.py"
        child_file.parent.mkdir(parents=True)
        child_file.write_text("value = 3\n", encoding="utf-8")

    @staticmethod
    def _commit_repository_at(repository, message):
        status = subprocess.run(
            [
                "git",
                "-C",
                str(repository),
                "status",
                "--porcelain",
                "--untracked-files=all",
            ],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        if not status:
            return
        subprocess.run(["git", "-C", str(repository), "add", "-A"], check=True)
        subprocess.run(
            ["git", "-C", str(repository), "commit", "-m", message],
            check=True,
            capture_output=True,
            text=True,
        )

    def _record_and_commit(self, features, message):
        feature_ids = (
            ("root", "alpha", "beta")
            if features == "全部"
            else tuple(features.split())
            if isinstance(features, str)
            else tuple(features)
        )
        head = subprocess.run(
            ["git", "-C", str(self.repository), "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        title = f"清扫决定：{self.primary.name} 计划提交 {head}"
        decisions = self.directory / "record-decisions.json"
        answers = self.directory / "record-answers.json"
        decision_items = [
            {
                "id": feature_id,
                "title": feature_id,
                "lines": ["认可。"],
                "options": ["照建议", "留"],
                "recommended": "照建议",
                "compare": None,
                "details": None,
            }
            for feature_id in feature_ids
        ]
        decision_document = {
            "title": title,
            "intro": ["逐项决定。"],
            "groups": [{"title": "功能", "notes": [], "items": decision_items}],
            "footnotes": [],
        }
        decisions.write_text(
            json.dumps(decision_document, ensure_ascii=False),
            encoding="utf-8",
        )
        answers.write_text(
            json.dumps(
                {
                    "title": title,
                    "answers": {
                        feature_id: {"option": "照建议", "note": ""}
                        for feature_id in feature_ids
                    },
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        subprocess.run(
            [
                "python3",
                "-B",
                str(XY_CLEANUP_DIRECTORY / "changed_features_only" / "approvals.py"),
                "record",
                "--repo",
                str(self.repository),
                "--decisions",
                str(decisions),
                "--answers",
                str(answers),
                "--mainline",
                head,
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        self._commit_repository(message)
        return subprocess.run(
            ["git", "-C", str(self.repository), "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
