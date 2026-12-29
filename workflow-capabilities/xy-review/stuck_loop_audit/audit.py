import pathlib
import sys

REVIEW_DIRECTORY = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REVIEW_DIRECTORY / "review_report_check"))
from check import REPORT_ROUND_RE, diagnosis_file_problems

def audit(directory):
    last_round_by_directory = {}
    for report_path in pathlib.Path(directory).rglob("report-round*.md"):
        matched = REPORT_ROUND_RE.fullmatch(report_path.name)
        if not report_path.is_file() or matched is None:
            continue
        last_round_by_directory[report_path.parent] = max(
            last_round_by_directory.get(report_path.parent, 0), int(matched.group(1))
        )

    problems = []
    for directory_path, last_number in sorted(last_round_by_directory.items()):
        if last_number < 3:
            continue
        if not (directory_path / "diagnosis.json").is_file():
            problems.append(
                f"{directory_path}：report-round{last_number}.md 已达到非正式循环上限 3，缺少 diagnosis.json"
            )
        elif diagnosis_problems := diagnosis_file_problems(directory_path / "diagnosis.json"):
            problems.append(
                f"{directory_path}：判因报告无效：" + "；".join(diagnosis_problems)
            )
    return problems


def main(argv):
    if len(argv) != 2 or not pathlib.Path(argv[1]).is_dir():
        print("用法：audit.py <目录路径>")
        return 2
    problems = audit(argv[1])
    if problems:
        print("\n".join(problems))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
