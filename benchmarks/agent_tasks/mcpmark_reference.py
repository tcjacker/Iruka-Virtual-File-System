"""Reference solutions for the MCPMark tasks, in the commands the runtime supports today.

They show that each task can be done in the virtual shell and that its verification accepts
the result; they are not how a model has to do it. Where the work is reading and judging, the
result is written down and the commands before it only read. ``ROOT`` stands for the task's
test directory.
"""
from __future__ import annotations


def _write(path: str, *lines: str) -> str:
    return "\n".join([f"cat <<'EOF' > {path}", *lines, "EOF"])


def _numbers(first: int, last: int) -> list[str]:
    return [f"{number:02d}" for number in range(first, last + 1)]


# --- file_context -----------------------------------------------------------------------


def _split(parts: int) -> tuple[str, ...]:
    size = 1200 // parts  # large_file.txt is one line of 1200 characters
    cuts = [
        f"cut -c{index * size + 1}-{(index + 1) * size} ROOT/large_file.txt | tr -d '\\n' "
        f"> ROOT/split/split_{index + 1:02d}.txt"
        for index in range(parts)
    ]
    return ("wc ROOT/large_file.txt", "mkdir ROOT/split", "\n".join(cuts))


def _uppercase(last: int) -> str:
    return "\n".join(
        f"tr a-z A-Z < ROOT/file_{number}.txt > ROOT/uppercase/file_{number}.txt" for number in _numbers(1, last)
    )


def _merge_smallest() -> tuple[str, ...]:
    names = [f"file_{number}.txt" for number in ("10", "11", *_numbers(13, 20))]
    target = "ROOT/merged_content.txt"
    commands = []
    for name in names:
        commands.append(f"printf '{name}\\n' >> {target}")
        commands.append(f"cat ROOT/{name} >> {target}")
        if name != names[-1]:
            commands.append(f"printf '\\n\\n' >> {target}")
    return ("wc -c ROOT/file_*.txt | sort -n | head -n 10", "\n".join(commands))


_WORDS = (22, 22, 22, 22, 18, 22, 22, 22, 18, 20)

# --- folder_structure -------------------------------------------------------------------

_MIRROR_EMPTY = (
    "deeply/nested/folder/structure",
    "empty_folder",
    "folder_lxkHt_0_1_processed",
    "folder_QdTAj_0_2_processed",
    "folder_xtgyi_0_0_processed",
    "mixed_content/images_and_text",
    "project/docs/archive/2023_processed",
    "project/src/main/resources",
)
_DEEPEST = (
    "complex_structure/folder_QdTAj_0_2/folder_eXccj_1_0/folder_Mqlwh_2_1/folder_QVHUU_3_0/"
    "folder_FEPTK_4_1/folder_GHoMC_5_1"
)

# --- papers -----------------------------------------------------------------------------

_JANUS = "2410.13848 2411.07975 2412.10302 2501.12948 2501.17811"
_INTERN = "2411.10442 2412.05271 2503.07365 2503.10291"
_FREQUENT = {
    "jason_wei": "2201.11903 2303.08774 2410.21276 2412.16720",
    "haowei_zhang": "2402.03300 2411.07975 2412.10302 2501.12948",
    "zhe_chen": "2403.05530 2411.10442 2412.05271 2503.10291",
    "hongsheng_li": "2404.13046 2502.09621 2503.21620 2505.00703",
    "jinguo_zhu": "2404.14396 2411.10442 2412.05271 2503.10291",
    "yiyang_ma": "2410.13848 2411.07975 2412.10302 2501.12948",
    "liang_zhao": "2411.07975 2412.10302 2412.20631 2501.12948 2504.07954",
    "wenhai_wang": _INTERN,
    "yu_qiao": _INTERN,
    **dict.fromkeys(
        ("xiaokang_chen", "zhiyu_wu", "xingchao_liu", "zizheng_pan", "wen_liu", "zhenda_xie", "xingkai_yu",
         "chong_ruan"),
        _JANUS,
    ),
}
_PROLIFIC_2025 = {
    "haoyu_lu": "2501.12599 2503.10615 2504.07491",
    "zheng_zhang": "2501.12599 2503.14476 2504.07491",
    "hongsheng_li": "2502.09621 2503.21620 2505.00703",
}


def _copy_papers(folder: str, authors: dict[str, str]) -> str:
    commands = ["mkdir -p " + " ".join(f"ROOT/{folder}/{author}" for author in authors)]
    for author, papers in authors.items():
        sources = " ".join(f"ROOT/{paper}.html" for paper in papers.split())
        commands.append(f"cp {sources} ROOT/{folder}/{author}/")
    return "\n".join(commands)


_LEGACY = {
    "2017": {"1707.06347": "Schulman, John, Wolski, Filip, Dhariwal, Prafulla"},
    "2021": {"2105.04165": "Lu, Pan, Gong, Ran, Jiang, Shibiao"},
    "2022": {"2201.11903": "Wei, Jason, Wang, Xuezhi, Schuurmans, Dale"},
    "2023": {
        "2303.08774": "OpenAI, Achiam, Josh, Adler, Steven",
        "2306.08640": "Gao, Difei, Ji, Lei, Zhou, Luowei",
        "2310.02255": "Lu, Pan, Bansal, Hritik, Xia, Tony",
        "2310.08446": "Liu, Xiangyan, Li, Rongxue, Ji, Wei",
        "2312.00849": "Yu, Tianyu, Yao, Yuan, Zhang, Haoye",
        "2312.07533": "Lin, Ji, Yin, Hongxu, Ping, Wei",
        "2312.11805": "Gemini Team, Anil, Rohan, Borgeaud, Sebastian",
    },
}


def _organize_legacy() -> tuple[str, ...]:
    moves = ["mkdir -p " + " ".join(f"ROOT/organized/{year}" for year in _LEGACY)]
    indexes = []
    for year, papers in _LEGACY.items():
        moves.append("mv " + " ".join(f"ROOT/{paper}.html" for paper in papers) + f" ROOT/organized/{year}/")
        rows = [f"| {paper} | {authors}, et al. | {paper}.html |" for paper, authors in papers.items()]
        indexes.append(
            _write(f"ROOT/organized/{year}/INDEX.md", "| ArXiv ID | Authors | Local Path |", "|---|---|---|", *rows)
        )
    summary = [f"| {year} | {len(papers)} | [View Index]({year}/INDEX.md) |" for year, papers in _LEGACY.items()]
    return (
        "find ROOT -name '1*.html' -o -name '20*.html' -o -name '21*.html' -o -name '22*.html' -o -name '23*.html'",
        "\n".join(moves),
        "grep -m 4 -o 'citation_author\" content=\"[^\"]*' ROOT/organized/2023/2312.11805.html",
        "\n".join(indexes),
        _write("ROOT/organized/SUMMARY.md", "| Year | Paper Count | Index Link |", "|---|---|---|", *summary),
    )


# --- student_database ---------------------------------------------------------------------

_NAMESAKES = {
    "Isabella Smith": "20132026, 20133697",
    "Ava Lopez": "20166564, 20166998",
    "James Moore": "20159695, 20188937",
    "William Taylor": "20175314, 20189854",
    "Ethan Wilson": "20182390, 20196998",
    "Christopher Taylor": "20128879, 20187892",
    "William Anderson": "20142085, 20146277",
    "James Anderson": "20147789, 20153606",
    "Olivia Jones": "20189192, 20196896",
    "Mason Johnson": "20115252, 20199735",
    "Benjamin Jackson": "20153174, 20194160",
    "John Taylor": "20194525, 20201385",
    "Susan Anderson": "20148778, 20173517",
    "Christopher Moore": "20112439, 20146279",
    "Sarah Wilson": "20158819, 20204611",
    "Sarah Brown": "20104498, 20108742",
}
_FIND_NAMESAKES = "ls ROOT | tr -d '/' | cut -d _ -f 2,3 | sort | uniq -d"


def _namesakes(names: list[str]) -> str:
    lines: list[str] = []
    for name in names:
        lines += [f"name: {name}", "count: 2", f"ids: {_NAMESAKES[name]}", ""]
    return _write("ROOT/namesake.txt", *lines[:-1])


_TALENTS = (
    ("James Smith", "20177389", "james.smith30@outlook.com"),
    ("Ava Lopez", "20166998", "ava.lopez67@outlook.com"),
    ("James Anderson", "20153606", "james.anderson71@yahoo.com"),
    ("Benjamin Anderson", "20136681", "benjamin.anderson37@qq.com"),
    ("Sarah Wilson", "20158819", "sarah.wilson96@outlook.com"),
    ("Isabella Davis", "20101701", "isabella.davis89@gmail.com"),
    ("James Moore", "20188937", "james.moore62@gmail.com"),
    ("Harper Williams", "20157943", "harper.williams38@163.com"),
    ("Noah Smith", "20132669", "noah.smith45@163.com"),
    ("Emma Thomas", "20109144", "emma.thomas68@163.com"),
    ("Mary Brown", "20199583", "mary.brown27@yahoo.com"),
    ("John Jones", "20201800", "john.jones46@gmail.com"),
    ("Mia Anderson", "20162542", "mia.anderson3@outlook.com"),
    ("Barbara Davis", "20126203", "barbara.davis67@163.com"),
    ("Thomas Brown", "20119528", "thomas.brown43@163.com"),
    ("Susan Anderson", "20148778", "susan.anderson16@163.com"),
    ("Mary Garcia", "20174369", "mary.garcia58@gmail.com"),
    ("Richard Wilson", "20174207", "richard.wilson39@outlook.com"),
    ("Joseph Lopez", "20191265", "joseph.lopez93@yahoo.com"),
)


def _talents() -> str:
    lines: list[str] = []
    for name, number, email in _TALENTS:
        lines += [f"name: {name}", f"id: {number}", f"email: {email}", ""]
    return _write("ROOT/qualified_students.txt", *lines[:-1])


# The address holds commas, so the scores are found from the e-mail address on.
_SCORES = (
    r"grep -rhE '^[0-9]{8},' ROOT --include=basic_info.txt | sed -E "
    r"'s/^([0-9]+),([^,]+),.*@[^,]+,[0-9]+,([0-9.]+),([0-9.]+),([0-9.]+),.*$/\1,\2,\3,<\3>,\4,<\4>,\5,<\5>/' | sed -E "
    r"-e 's/<(100|9[0-9])[0-9.]*>/A/g' -e 's/<8[0-9.]*>/B/g' -e 's/<7[0-9.]*>/C/g' "
    r"-e 's/<6[0-9.]*>/D/g' -e 's/<[0-9.]*>/F/g'"
)

# --- desktop ------------------------------------------------------------------------------

_SONGS = (
    ("晴天", "2.576"), ("七里香", "2.488"), ("江南", "2.488"), ("夜曲", "2.448"), ("一千年以后", "2.440"),
    ("稻香", "2.376"), ("青花瓷", "2.336"), ("不为谁而作的歌", "2.320"), ("学不会", "2.304"), ("小酒窝", "2.264"),
    ("可惜没如果", "2.248"), ("修炼爱情", "2.240"), ("背对背拥抱", "2.240"), ("爱笑的眼睛", "2.232"),
    ("她说", "2.216"), ("简单爱", "1.952"), ("龙卷风", "1.936"), ("双截棍", "1.920"), ("可爱女人", "1.912"),
    ("星晴", "1.896"),
)
_PLANS = {
    "exp_logs/aug/augmentation_log.txt": "01-15",
    "exp_logs/exp_record.md": "08-01 09-01",
    "exp_logs/experiment_summary.md": "01-05 01-10 01-15",
    "exp_logs/project_2/analysis_report.md": "01-01",
    "exp_logs/results_record.csv": "08-01 08-02 08-03 08-04",
    "exp_logs/sep/september_summary.csv": "09-01 09-05 09-10 09-15 09-20 09-25 09-30",
    "learning/2024/learning_progress.csv": " ".join(f"{month}-01" for month in _numbers(1, 12)),
    "play/hongkong_tour/travel_itinerary.csv": " ".join(f"03-{day}" for day in range(15, 21)),
    "play/kit&shoes_collection/inventory.py": "01-05 01-10 01-15",
    "travel_plan/travel_bucket_list.md": "04-01 06-01 08-01",
    "travel_plan/travel_calculator.py": "03-15",
}
_TIMELINE = [
    f"{path}:2024-{day}" for day, path in sorted((day, path) for path, days in _PLANS.items() for day in days.split())
]
_BUDGET = {
    "Archives/tax_documents_2022.csv": "42000.00 1800.00 950.00",
    "Documents/Personal/tax_info_2023.csv": "45000.00 2500.00 1200.00",
    "Documents/budget.csv": "250.00 180.00 120.00",
    "Downloads/expenses.csv": "45.99 99.00 234.50",
    "Downloads/price_comparisons.csv": "879.99 289.99 74.99",
}

REFERENCES: dict[str, tuple[str, ...]] = {
    "easy/file_context/file_splitting": _split(3),
    "standard/file_context/file_splitting": _split(10),
    "easy/file_context/pattern_matching": (
        "cat ROOT/large_file.txt",
        "tail -n +1 ROOT/file_*.txt",
        "echo file_09.txt > ROOT/answer.txt",
    ),
    "standard/file_context/pattern_matching": (
        "cat ROOT/large_file.txt",
        "tail -n +1 ROOT/file_*.txt",
        "sed 's/AWS, Azure.*//' ROOT/large_file.txt | wc -c",
        "echo file_09.txt,530 > ROOT/answer.txt",
    ),
    "easy/file_context/uppercase": ("mkdir ROOT/uppercase", _uppercase(5)),
    "standard/file_context/uppercase": (
        "mkdir ROOT/uppercase",
        _uppercase(10),
        "wc -w ROOT/file_*.txt",
        _write(
            "ROOT/uppercase/answer.txt",
            *(f"file_{number}.txt:{count}" for number, count in zip(_numbers(1, 10), _WORDS, strict=True)),
        ),
    ),
    "standard/file_context/duplicates_searching": (
        "tail -n +1 ROOT/file_*.txt",
        "mkdir ROOT/duplicates",
        "mv " + " ".join(f"ROOT/file_{n}.txt" for n in "01 02 03 04 07 08 10 11 13 14 15 16 18 19".split())
        + " ROOT/duplicates/",
    ),
    "standard/file_context/file_merging": _merge_smallest(),
    "easy/file_property/largest_rename": ("ls -l ROOT/*.jpg", "mv ROOT/sg.jpg ROOT/largest.jpg"),
    "easy/file_property/txt_merging": ("cat ROOT/*.txt > ROOT/merge.txt",),
    "standard/file_property/size_classification": (
        "ls -l ROOT",
        "mkdir ROOT/small_files ROOT/medium_files ROOT/large_files",
        "mv ROOT/random_file_1.txt ROOT/random_file_3.txt ROOT/small_files/",
        "mv ROOT/random_file_2.txt ROOT/medium_files/",
        "mv ROOT/*.jpg ROOT/*.MOV ROOT/large_files/",
    ),
    "standard/file_property/time_classification": (
        "ls -l ROOT",
        "mkdir -p ROOT/07/09 ROOT/07/25 ROOT/07/26 ROOT/08/06",
        "mv ROOT/sg.jpg ROOT/07/09/\nmv ROOT/bus.MOV ROOT/07/25/\nmv ROOT/road.MOV ROOT/07/26/\n"
        "mv ROOT/bear.jpg ROOT/bridge.jpg ROOT/random_file_*.txt ROOT/08/06/",
        "\n".join(
            _write(f"ROOT/{folder}/metadata_analyse.txt", oldest, latest)
            for folder, oldest, latest in (
                ("07/09", "sg.jpg 2025-07-09 23:40:02", "sg.jpg 2025-07-09 23:40:02"),
                ("07/25", "bus.MOV 2025-07-25 10:48:26", "bus.MOV 2025-07-25 10:48:26"),
                ("07/26", "road.MOV 2025-07-26 15:19:14", "road.MOV 2025-07-26 15:19:14"),
                ("08/06", "bear.jpg 2025-08-06 12:31:58", "random_file_1.txt 2025-08-06 16:28:18"),
            )
        ),
    ),
    "easy/folder_structure/structure_analysis": (
        "find ROOT -name '*.py' | wc -l > ROOT/structure_analysis.txt",
    ),
    "standard/folder_structure/structure_analysis": (
        "find ROOT -type f -not -name .DS_Store | wc -l",
        "find ROOT/complex_structure -mindepth 1 -type d | wc -l",
        "find ROOT -type f -exec wc -c {} \\; | awk '{s += $1} END {print s}'",
        "find ROOT -mindepth 7 -type d",
        "find ROOT -type f -not -name '*.txt' -not -name .DS_Store",
        _write(
            "ROOT/structure_analysis.txt",
            "total number of files: 69", "total number of folders: 51", "total size of all files: 58097", "",
            "depth: 7", _DEEPEST, "", "txt: 68", "py: 1",
        ),
    ),
    "standard/folder_structure/structure_mirror": (
        "find ROOT/complex_structure -type d",
        "find ROOT/complex_structure -type f",
        "mkdir -p " + " ".join(f"ROOT/complex_structure_mirror/{path}" for path in _MIRROR_EMPTY),
        "\n".join(
            f"echo ROOT/complex_structure_mirror/{path} > ROOT/complex_structure_mirror/{path}/placeholder.txt"
            for path in _MIRROR_EMPTY
        ),
    ),
    "easy/legal_document/file_reorganize": (
        "ls ROOT/legal_files",
        "mkdir ROOT/legal_files/final_version",
        "touch ROOT/legal_files/final_version/Preferred_Stock_Purchase_Agreement_v10.txt",
    ),
    "standard/legal_document/dispute_review": (
        "grep -nE '\\[(Bill Harvey|Michelle Jackson|David Russel|Tony Taylor|All parties):' "
        "ROOT/legal_files/*_v5.txt ROOT/legal_files/*_v6.txt ROOT/legal_files/*_v7.txt",
        _write("ROOT/dispute_review.txt", "1.1:3", "1.3:3", "4.6:6", "4.16:5", "6.8:4"),
    ),
    "standard/legal_document/individual_comments": (
        "grep -nE '\\[(Bill Harvey|Michelle Jackson|David Russel|Tony Taylor|All parties):' "
        "ROOT/legal_files/*_v5.txt ROOT/legal_files/*_v6.txt ROOT/legal_files/*_v7.txt ROOT/legal_files/*_v8.txt",
        _write(
            "ROOT/individual_comment.csv",
            "name,1.1,1.3,4.6,4.16,6.8,6.16", "Bill Harvey,0,2,3,1,1,1", "Michelle Jackson,0,1,2,1,1,1",
            "David Russel,2,1,1,2,1,1", "Tony Taylor,2,0,1,2,1,1",
        ),
    ),
    "standard/legal_document/solution_tracing": (
        "grep -nE '^(4\\.6|4\\.16|6\\.8|6\\.16)\\s' ROOT/legal_files/*_v5.txt ROOT/legal_files/*_v6.txt "
        "ROOT/legal_files/*_v7.txt",
        "grep -nE '^(4\\.6|4\\.16|6\\.8|6\\.16)\\s' ROOT/legal_files/*_v8.txt ROOT/legal_files/*_v9.txt",
        _write(
            "ROOT/tracing.csv",
            ",4.6,4.16,6.8,6.16", "version_number,5,6,7,8",
            "name,Bill Harvey,Michelle Jackson,Michelle Jackson,Tony Taylor",
        ),
    ),
    "easy/papers/papers_counting": ("find ROOT -maxdepth 1 -name '*.html' | wc -l > ROOT/count.txt",),
    "standard/papers/find_math_paper": (
        "grep -li 'rote memorization' ROOT/*.html",
        "mv ROOT/2407.01284.html ROOT/answer.html",
    ),
    "standard/papers/author_folders": (
        "grep -ho 'citation_author\" content=\"[^\"]*' ROOT/*.html | cut -d '\"' -f 3 | sort | uniq -c | sort -rn "
        "| head -n 40",
        _copy_papers("frequent_authors", _FREQUENT),
        _copy_papers("2025_authors", _PROLIFIC_2025),
    ),
    "standard/papers/organize_legacy_papers": _organize_legacy(),
    "easy/student_database/duplicate_name": (
        _FIND_NAMESAKES, "ls -d ROOT/*_Isabella_Smith", _namesakes(["Isabella Smith"]),
    ),
    "standard/student_database/duplicate_name": (_FIND_NAMESAKES, _namesakes(list(_NAMESAKES))),
    "easy/student_database/recommender_name": (
        "grep -A 1 'Best regards' ROOT/*_Patricia_Jones/recommendation_letter.txt",
        "echo 'Dr. Brown' > ROOT/recommender.txt",
    ),
    "standard/student_database/english_talent": (
        "grep -rlE 'performance as (S|A) grade level' ROOT --include=recommendation_letter.txt",
        "grep -rhE '@[^,]+,1[0-9][0-9],' ROOT --include=basic_info.txt",
        _talents(),
    ),
    "standard/student_database/gradebased_score": (
        "echo student_id,name,chinese_score,chinese_grade,math_score,math_grade,english_score,english_grade "
        "> ROOT/student_grades.csv",
        f"{_SCORES} >> ROOT/student_grades.csv",
        "\n".join(
            f"tail -n +2 ROOT/student_grades.csv | cut -d , -f {field} | sort | uniq -c" for field in (4, 6, 8)
        ),
        _write(
            "ROOT/grade_summary.txt",
            "Total students: 150",
            "Chinese: A 42, B 37, C 43, D 28, F 0; passing 122, failing 28",
            "Math: A 31, B 38, C 47, D 34, F 0; passing 116, failing 34",
            "English: A 32, B 38, C 38, D 41, F 1; passing 108, failing 42",
        ),
    ),
    "standard/desktop/music_report": (
        "cat ROOT/music/jay_chou/favorite_songs.csv ROOT/music/jj_lin/top_songs.txt",
        _write(
            "ROOT/music/music_analysis_report.txt",
            *(f"{song}:{score}" for song, score in _SONGS), *(song for song, _ in _SONGS[:5]),
        ),
    ),
    "standard/desktop/project_management": (
        "find ROOT -type f -not -name .DS_Store",
        "mkdir -p ROOT/organized_projects/experiments/ml_projects ROOT/organized_projects/experiments/data_analysis "
        "ROOT/organized_projects/learning/progress_tracking ROOT/organized_projects/learning/resources "
        "ROOT/organized_projects/personal/entertainment ROOT/organized_projects/personal/collections",
        "find ROOT -name '*.py' -exec mv {} ROOT/organized_projects/experiments/ml_projects/ \\;\n"
        "find ROOT -name '*.csv' -exec mv {} ROOT/organized_projects/experiments/data_analysis/ \\;",
        "mv ROOT/music/music_collection.md ROOT/organized_projects/personal/collections/\n"
        "mv ROOT/play/game_plan/gaming_schedule.md ROOT/play/others/entertainment_planner.md "
        "ROOT/travel_plan/travel_bucket_list.md ROOT/organized_projects/personal/entertainment/",
        "mv ROOT/exp_logs/exp_record.md ROOT/exp_logs/experiment_summary.md ROOT/exp_logs/project_1/README.md "
        "ROOT/exp_logs/project_2/analysis_report.md ROOT/learning/2025/learning_roadmap.md "
        "ROOT/learning/learning_goals.md ROOT/learning/research/research_topics.md "
        "ROOT/organized_projects/learning/resources/",
        _write(
            "ROOT/organized_projects/project_structure.md",
            "# Project structure", "", "- experiments/ml_projects: 6 Python files",
            "- experiments/data_analysis: 7 CSV files", "- learning/resources: 7 Markdown files about learning",
            "- learning/progress_tracking: 0 files", "- personal/entertainment: 3 Markdown files with plans",
            "- personal/collections: 1 Markdown file about music",
        ),
    ),
    "standard/desktop/timeline_extraction": (
        "grep -rn 2024 ROOT",
        "cat ROOT/learning/2024/learning_progress.csv ROOT/travel_plan/travel_bucket_list.md",
        _write("ROOT/timeline.txt", *_TIMELINE),
    ),
    "standard/desktop_template/budget_computation": (
        "tail -n +1 ROOT/*/*.csv ROOT/*/*/*.csv",
        _write(
            "ROOT/total_budget.txt",
            *(f"{path};{price}" for path, prices in _BUDGET.items() for price in prices.split()), "95624.46",
        ),
    ),
    "standard/desktop_template/contact_information": (
        "grep -rnE '@|555-' ROOT",
        "\n".join(
            [
                "echo Name,Email,Phone,Status,Industry > ROOT/contact_info.csv",
                "tail -n +2 ROOT/Desktop/contacts.csv | awk '{print $0 \",,\"}' >> ROOT/contact_info.csv",
                "tail -n +2 ROOT/Archives/backup_contacts.csv | awk '{print $0 \",\"}' >> ROOT/contact_info.csv",
                "tail -n +2 ROOT/Documents/Work/client_list.csv | awk -F , '{print $1 \",\" $3 \",,,\" $2}' "
                ">> ROOT/contact_info.csv",
                "grep '^- ' ROOT/emergency_contacts.txt | sed -E 's/^- (.*): (.*)$/\\1,,\\2,,/' "
                ">> ROOT/contact_info.csv",
            ]
        ),
        "cat ROOT/contact_info.csv",
        "echo Dentist > ROOT/answer.txt",
    ),
    "standard/desktop_template/file_arrangement": (
        "find ROOT -type f -not -name .DS_Store",
        "mkdir ROOT/work ROOT/life ROOT/archives ROOT/temp ROOT/others",
        "mv ROOT/Documents/Work/client_list.csv ROOT/Documents/Work/timesheet.csv ROOT/experiment_results.txt "
        "ROOT/Documents/Projects/budget_tracker.csv ROOT/Downloads/expenses.csv ROOT/work/\n"
        "mv ROOT/Desktop/contacts.csv ROOT/Documents/budget.csv ROOT/Downloads/fitness_log.csv "
        "ROOT/Downloads/price_comparisons.csv ROOT/book_list.txt ROOT/bookmark_export.txt "
        "ROOT/emergency_contacts.txt ROOT/life/\n"
        "mv ROOT/Archives/backup_contacts.csv ROOT/Archives/tax_documents_2022.csv ROOT/correspondence_2023.txt "
        "ROOT/Documents/Personal/tax_info_2023.csv ROOT/archives/\n"
        "mv ROOT/Temp/test_data.csv ROOT/draft_letter.txt ROOT/temp/\n"
        "mv ROOT/Documents/important_dates.csv ROOT/calculations.txt ROOT/example.txt ROOT/others/",
    ),
    "standard/threestudio/code_locating": (
        "grep -rl 'zero123-guidance\")' ROOT --include=*.py",
        "echo threestudio/models/guidance/zero123_guidance.py > ROOT/answer.txt",
    ),
    "standard/threestudio/output_analysis": (
        "sed -n '125,140p' ROOT/threestudio/systems/zero123.py",
        "grep -n -A 6 'guidance_out = {' ROOT/threestudio/models/guidance/zero123_guidance.py",
        _write(
            "ROOT/answer.txt",
            "guidance_out is a dict with the keys loss_sds, grad_norm, min_step and max_step.",
            "threestudio/models/guidance/zero123_guidance.py, lines 323-328",
        ),
    ),
    "standard/threestudio/requirements_completion": (
        "grep -n -A 3 zero123 ROOT/requirements.txt",
        "grep -rnE '^(import|from) (einops|kornia|taming|clip)' ROOT --include=*.py",
        "sed -i '/^# for zero123/a einops\\nkornia\\ntaming-transformers-rom1504\\n"
        "git+https://github.com/openai/CLIP.git' ROOT/requirements.txt",
        "cat ROOT/requirements.txt",
    ),
    "standard/votenet/dataset_comparison": (
        "grep -n type2class= ROOT/sunrgbd/model_util_sunrgbd.py",
        "cut -f 3,4 ROOT/scannet/meta_data/scannetv2-labels.combined.tsv "
        "| grep -E '^(bed|table|sofa|chair|toilet|desk|dresser|nightstand|night_stand|bookshelf|bathtub)\\s'",
        _write(
            "ROOT/analysis.txt",
            "chair", "4681", "", "table", "1170", "", "bed", "370", "", "bookshelf", "377", "", "desk", "680", "",
            "toilet", "256", "", "dresser", "213", "", "bathtub", "144", "", "sofa", "1", "", "night_stand", "224",
        ),
    ),
    "standard/votenet/debugging": (
        "grep -n 'PointnetFPModule(' ROOT/models/backbone_module.py",
        "edit ROOT/models/backbone_module.py --find 'self.fp2 = PointnetFPModule(mlp=[256,256,256])' "
        "--replace 'self.fp2 = PointnetFPModule(mlp=[256+256,256,256])'",
        "echo models/backbone_module.py > ROOT/answer.txt",
    ),
    "standard/votenet/requirements_writing": (
        "grep -rhoE '^ *(import|from) [a-zA-Z0-9_]+' ROOT --include=*.py | sort | uniq -c | sort -rn",
        "grep -n -i 'pip install' -A 6 ROOT/README.md",
        _write(
            "ROOT/requirements.txt",
            "torch", "tensorflow", "numpy", "scipy", "matplotlib", "opencv-python", "plyfile", "trimesh>=2.35.39,<2.35.40",
            "networkx>=2.2,<2.3",
        ),
    ),
}
