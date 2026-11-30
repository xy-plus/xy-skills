import json
import shutil

from test_feature_check import FeatureCheckBase
from repo_map_lib.validate_feature_list.features import load_features


class SplitFeatureLayoutTest(FeatureCheckBase):
    def feature_document(self, feature_id, directory, children=(), root=False):
        document = {
            "id": feature_id,
            "title": feature_id,
            "what": f"提供 {feature_id}。",
            "why": {"text": "说明理由。", "status": "确认"},
            "directory": directory,
            "items": [],
            "children": list(children),
        }
        if root:
            document.update(
                {
                    "subrepositories": [],
                    "external_dependencies": [],
                    "existing_cycle_imports": [],
                }
            )
        return document

    def write_feature_file(self, filename, document):
        self.write(
            f"repo-map/features/{filename}",
            json.dumps(document, ensure_ascii=False),
        )

    def layout_errors(self):
        _features, _order, errors = load_features(self.repo, ["README.md"])
        return "\n".join(errors)

    def test_rejects_a_missing_features_directory(self):
        shutil.rmtree(self.repo / "repo-map" / "features")

        errors = self.layout_errors()

        self.assertIn("repo-map/features/ 目录", errors)

    def test_rejects_an_empty_features_directory(self):
        shutil.rmtree(self.repo / "repo-map" / "features")
        (self.repo / "repo-map" / "features").mkdir()

        errors = self.layout_errors()

        self.assertIn("repo-map/features/ 目录", errors)

    def test_rejects_non_json_entries_in_features_directory(self):
        self.write_feature_file(
            "root.json",
            self.feature_document("root", "", root=True),
        )
        self.write("repo-map/features/notes.txt", "not a feature\n")

        errors = self.layout_errors()

        self.assertIn("notes.txt", errors)

    def test_rejects_a_feature_filename_that_differs_from_its_id(self):
        self.write_feature_file(
            "other.json",
            self.feature_document("root", "", root=True),
        )

        errors = self.layout_errors()

        self.assertIn("other.json", errors)

    def test_rejects_a_child_without_a_feature_file(self):
        self.write_feature_file(
            "root.json",
            self.feature_document("root", "", ["missing"], root=True),
        )

        errors = self.layout_errors()

        self.assertIn("root.json", errors)
        self.assertIn("missing", errors)

    def test_rejects_an_orphan_feature_file(self):
        self.write_feature_file(
            "root.json",
            self.feature_document("root", "", root=True),
        )
        self.write_feature_file(
            "orphan.json",
            self.feature_document("orphan", "orphan"),
        )

        errors = self.layout_errors()

        self.assertIn("orphan.json", errors)

    def test_rejects_multiple_root_features(self):
        self.write_feature_file(
            "root.json",
            self.feature_document("root", "", root=True),
        )
        self.write_feature_file(
            "second.json",
            self.feature_document("second", "", root=True),
        )

        errors = self.layout_errors()

        self.assertIn("second.json", errors)

    def test_rejects_a_cycle_between_feature_files(self):
        self.write_feature_file(
            "root.json",
            self.feature_document("root", "", ["alpha"], root=True),
        )
        self.write_feature_file(
            "alpha.json",
            self.feature_document("alpha", "alpha", ["beta"]),
        )
        self.write_feature_file(
            "beta.json",
            self.feature_document("beta", "beta", ["alpha"]),
        )

        errors = self.layout_errors()

        self.assertIn("alpha.json", errors)
        self.assertIn("环", errors)

    def test_rejects_a_legacy_single_file_in_the_working_tree(self):
        self.write_feature_file(
            "root.json",
            self.feature_document("root", "", root=True),
        )
        self.write("repo-map/features.json", "{}\n")

        result = self.check()
        output = result.stdout + result.stderr

        self.assertEqual(result.returncode, 1, output)
        self.assertIn("repo-map/features.json", output)
