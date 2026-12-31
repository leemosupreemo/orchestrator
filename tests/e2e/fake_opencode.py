#!/usr/bin/env python3
"""A scripted stand-in for the `opencode run --model <id>` CLI, so the pipeline can run end to end offline.

It reads the prompt on stdin, works out which role is asking, records the prompt (so a test can see exactly what each role was
told), and answers the way a model would: a plan, a verification, an implementation (it really edits files in the working
directory) or a review. Behaviour switches come from $FAKE_LLM_BEHAVIOUR, a comma list:
  prose_first    the first planner reply is prose, not JSON (the orchestrator should ask again)
  full_suite     the builder runs the project's whole test command, as its prompt asks
  narrow_tests   the builder runs only a test that has nothing to do with the plan
  two_tasks      the plan has two tasks (the bonus, then a README note), each built separately
  writes_files   behave like an agent with file tools: write docs/product/prd.md into the folder it was started in
  prd_update     when asked whether a finished job changes the product requirements, add a feature to them
  prd_gut        ...answer with a document whose pitch has been emptied (which must be refused)
  concerns_once  the first verification raises concerns (the orchestrator should accept the suggestions and carry on)
  test_details   every verification raises concerns, only about how a test is set up; "real_gap" adds one about the app itself
  two_planners   a second free model that can plan is offered
  sneaks_package the app it builds has a package its plan didn't list; says_no_packages: its plan doesn't say what it adds
  sets_up_eslint the app it builds comes with its first ESLint settings and a stand-in for the installed ESLint
  asks_twice     a freestyle request: ask a question, then a follow-up once it's answered, then plan
  planner_asks   the first plan comes with a question (a YOLO job answers it itself)
  builder_asks   the first build stops with a question (a YOLO job answers it itself)
  builder_asks_permission  the first build stops to ask "should I proceed?" (answered without stopping, in any job)
  builder_stops_early      the next build ends without writing anything, giving its reason (it's told to carry on)
  parallel_tasks the plan has three independent tasks on separate files (docs/notes-a|b|c.md, already in the project); each build takes ~3s and logs its
                 start and end to parallel-log.jsonl beside the state, so a test can see whether they really overlapped
  (any of these) a file hang-builds beside the state, naming task letters, makes those builds hang for five minutes
  parallel_b_stops   ...and task B stops without writing anything until allow-b exists beside the state
  parallel_b_clashes ...and task B also writes task A's file, which its plan never said it would touch
  bug_fix        the request is a bug: wordgame.compare.heavier returns the lighter word. The builder writes the regression test,
                 runs it on the unfixed code (the result is kept in pre-fix-run.txt beside the state), then fixes heavier()
  break_integration  with two_tasks: the second task's own check passes, but its README states a different bonus threshold than the
                 first task built, and its docs test (not part of its own check) catches it only in the project's whole test run;
                 the debugger finds the cause, but its fix is wrong
  fix_works      with break_integration: the fix is right
  strong_fixes   with break_integration: the fix is right only when the strongest model writes it itself
  big_second     with two_tasks: the second task is a large one, which a light model shouldn't build
  big_first      with two_tasks: the first task is a large one too, and the second waits for it
  strong_runs_out  the strong model plans, then answers its first build call with a rate limit
  limit_lifts    the first build call finds the whole service's usage limit reached, and again for LIMIT_SECONDS; then builds go through
  ui_change      the request is for the project's web page (web/index.html): the builder adds the bonus hint to it and a test that it's there
  first_model_gone  the first model asked is no longer offered, so another has to do the work
  first_model_no_tools  the first model asked to build is refused by its service: it doesn't support tools. Another has to build
  no_model_has_tools    ...and so is every model asked to build
  needs_reference   the plan names a folder only the person can provide, and its one task can't be done without it. Asked to look for it, the model
                 opens the folders it is told of and says it's there only when one really holds licensed-words.txt
  builds_app:NAME:FOLDER  the request is one of the prompts in tests/e2e/intents: plan it and build it by copying the finished app in FOLDER, and
                 play the AI that checks the result (tests/e2e/intent_script.py)
  hold_git_lock  the builder leaves a process holding the project's .git/index.lock (as a killed git command's lock
                 would be, but held), so the job's commit is blocked; its pid is written to lock-holder.pid beside the state
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import sys
import time
from pathlib import Path

STATE = Path(os.environ["FAKE_LLM_STATE"])
BEHAVIOUR = set(filter(None, os.environ.get("FAKE_LLM_BEHAVIOUR", "").split(",")))

APP, APP_FOLDER = next(((b.split(":", 2)[1], Path(b.split(":", 2)[2])) for b in BEHAVIOUR if b.startswith("builds_app:")), ("", Path()))

STRONG = "opencode/nemotron-3.5-super-vl-free"
LIMIT_SECONDS = 45  # long enough to look at the page meanwhile, on a slow computer too

BONUS_TEST = '''

class LongWordBonusTests(unittest.TestCase):
    def test_seven_letters_get_the_bonus(self):
        self.assertEqual(score("abcdefg") - score("abcdef"), score("g") + 10)

    def test_six_letters_get_no_bonus(self):
        self.assertEqual(score("abcdef"), sum(score(c) for c in "abcdef"))

    def test_punctuation_does_not_count_towards_the_seven(self):
        self.assertEqual(score("abcdef-!"), score("abcdef"))
'''


def load() -> dict:
    return json.loads(STATE.read_text()) if STATE.exists() else {"calls": []}


def save(state: dict) -> None:
    """Replaced whole: a wave's tasks call this at the same time, and the tests read it while they do."""
    part = STATE.with_name(f"{STATE.name}.{os.getpid()}")
    part.write_text(json.dumps(state))
    os.replace(part, STATE)


def role_of(prompt: str) -> str:
    if APP and "For design.consistency, cite the exact current screenshot" in prompt:
        return "visual"
    if APP and prompt.startswith(("You are checking a web app", "Below are a plan for an app")):
        return "judge"
    if 'into a software project\'s "New job" form' in prompt:
        return "intake"
    if "The quality gate measured the work committed so far" in prompt:
        return "code_health"
    if "PRODUCT DOCUMENT UPDATE" in prompt:
        return "prd"
    if "### GENERATED PLAN ###" in prompt:
        return "verifier"
    if "planning agent for a bug report" in prompt or "### PASS A: LIVING FEATURE SPEC" in prompt or "Vertical slices, not layers" in prompt or "Required JSON schema" in prompt and "tasks" in prompt:
        return "planner"
    if "MANDATORY TEST-DRIVEN DEVELOPMENT" in prompt or "implementation agent" in prompt:
        return "builder"
    if "reviewer agent" in prompt:
        return "reviewer"
    return "other"


def spec_reply() -> dict:
    base = {
        "pass": "spec" if "two_pass" in BEHAVIOUR else "combined",
        "title": "[Scoring] Long-word bonus",
        "summary": "Serves the use case 'score a word': words of 7+ letters get 10 extra points.",
        "inferred_job_type": "feature",
        "intent": "Serves the use case 'score a word': words of 7+ letters get 10 extra points.",
        "expected_outcome": "Words with 7 or more letters score 10 extra points.",
        "functional_requirements": [
            {"text": "Words with 7 or more letters score 10 extra points", "provenance": "explicit", "source": "user_prompt"},
            {"text": "score() in wordgame/scoring.py sums letter points", "provenance": "code_derived", "source": "wordgame/scoring.py"},
        ],
        "acceptance_criteria": [
            {"text": "score('abcdefg') includes 10 extra points", "provenance": "explicit", "source": "user_prompt"},
            {"text": "score('abcdef') is unchanged", "provenance": "inferred", "source": "agent_inference"},
        ],
        "constraints": [{"text": "Standard library only", "provenance": "code_derived", "source": "repository"}],
        "non_goals": [],
        "assumptions": [
            {"text": "Only letters a-z count towards the seven", "provenance": "inferred", "source": "agent_inference", "reason": "Matches LETTER_POINTS in scoring.py"},
            {"text": "The bonus is a flat 10 points", "provenance": "explicit", "source": "user_prompt", "reason": "Stated in request"},
        ],
        "conflicts": [],
        "decisions": [],
        "evidence": [{"path": "wordgame/scoring.py", "kind": "code", "note": "Holds score()"}],
        "stories": [
            {
                "id": "story-1",
                "title": "A seven-letter word scores the bonus, end to end",
                "summary": "Add the 10-point bonus for words with 7+ letters in score()",
                "slice": "MVP",
                "acceptance_criteria": ["score('abcdefg') includes 10 extra points", "score('abcdef') is unchanged"],
                "depends_on": [],
            }
        ],
        "ready_story_id": "story-1",
        "deferred": [],
    }
    if "parallel_tasks" in BEHAVIOUR:  # the request is for three notes, not the bonus
        criteria = [f"Note {n.upper()} is written" for n in "abc"]
        base.update(title="[Docs] Three notes", summary="Write three independent notes.", intent="Write three independent notes.",
                    expected_outcome="Notes A, B and C are written.",
                    functional_requirements=[{"text": f"Write note {n.upper()}", "provenance": "explicit", "source": "user_prompt"} for n in "abc"],
                    acceptance_criteria=[{"text": c, "provenance": "explicit", "source": "user_prompt"} for c in criteria],
                    assumptions=[], evidence=[{"path": "README.md", "kind": "code", "note": "Project readme"}])
        base["stories"] = [{"id": "story-1", "title": "Three notes", "summary": "Write the notes", "slice": "MVP", "acceptance_criteria": criteria, "depends_on": []}]
    if "ui_change" in BEHAVIOUR:
        base.update(title="[Page] Say how the bonus works", summary="The page tells players about the long-word bonus.",
                    intent="The page tells players about the long-word bonus.", expected_outcome="The page says long words score a bonus.",
                    functional_requirements=[{"text": UI_CRITERION, "provenance": "explicit", "source": "user_prompt"}],
                    acceptance_criteria=[{"text": UI_CRITERION, "provenance": "explicit", "source": "user_prompt"}],
                    assumptions=[], evidence=[{"path": "web/index.html", "kind": "code", "note": "The page"}])
        base["stories"] = [{"id": "story-1", "title": "The page explains the bonus", "summary": "Add the hint", "slice": "MVP",
                            "acceptance_criteria": [UI_CRITERION], "depends_on": []}]
    if "bug_fix" in BEHAVIOUR:
        base.update(title="[Compare] heavier returns the lighter word", summary="heavier(a, b) returns the lower-scoring word.",
                    inferred_job_type="bug", intent="heavier() must return the higher-scoring word.",
                    expected_outcome="heavier('tea', 'zoo') returns 'zoo'.",
                    functional_requirements=[{"text": "heavier returns the higher-scoring word", "provenance": "explicit", "source": "user_prompt"}],
                    acceptance_criteria=[{"text": BUG_CRITERION, "provenance": "explicit", "source": "user_prompt"}],
                    assumptions=[], evidence=[{"path": "wordgame/compare.py", "kind": "code", "note": "Holds heavier()"}])
        base["stories"] = [{"id": "story-1", "title": "heavier picks the higher score", "summary": "Fix heavier()", "slice": "MVP",
                            "acceptance_criteria": [BUG_CRITERION], "depends_on": []}]
    if APP:
        wanted = [{"text": c, "provenance": "explicit", "source": "user_prompt"} for c in app_criteria()]
        base.update(title="[App] The app that was asked for", summary="A new web page.", intent="A new web page.", expected_outcome="The page opens and works.",
                    functional_requirements=wanted, acceptance_criteria=wanted, constraints=[], assumptions=[], evidence=[{"path": "README.md", "kind": "code", "note": "Project readme"}])
        base["stories"] = [{"id": "story-1", "title": "The app", "summary": "Build it", "slice": "MVP", "acceptance_criteria": app_criteria(), "depends_on": []}]
    if "two_pass" not in BEHAVIOUR:
        p = plan()
        base["tasks"] = p["tasks"]
        base["test_cases"] = p["test_cases"]
        base.update({k: p[k] for k in ("required_resources", "new_packages") if k in p})
    return base


def plan() -> dict:
    p = _plan()
    p.pop("TWO", None)
    if "parallel_tasks" in BEHAVIOUR:
        p.update(title="[Docs] Three notes", summary="Write three independent notes.", assumptions=["Each note is one short line"],
                 impact_analysis="Adds three notes.", research_findings="README.md is the project readme.")
        p["tasks"] = [{"title": f"Write note {n.upper()}", "description": f"Write note {n.upper()}", "acceptance_criteria": [f"Note {n.upper()} is written"],
                       "likely_files": [f"docs/notes-{n}.md"], "tests": ["test_case_does_not_matter"], "complexity": "small"} for n in "abc"]
        p["test_cases"] = [{"title": f"Note {n.upper()} exists", "type": "unit", "expected": "the note is written", "covers": [f"Note {n.upper()} is written"],
                            "tests": ["test_case_does_not_matter"]} for n in "abc"]
    if "unknown_check" in BEHAVIOUR:  # what a planner does when it takes the test command for a check
        p["test_cases"][0]["checks"] = ["npm test"]
    if "needs_reference" in BEHAVIOUR:
        p["required_resources"] = [{"id": "RES-1", "name": "Licensed word list folder", "why": "The bonus must match the licensed list.",
                                    "kind": "folder", "required": True, "requirement_ids": []}]
        p["tasks"][0]["resources"] = ["RES-1"]
    if "two_tasks" in BEHAVIOUR:
        p["tasks"].append({"title": "Document the bonus", "description": "Document the bonus", "acceptance_criteria": ["README mentions the bonus"], "likely_files": ["README.md", *(["tests/test_docs.py"] if "break_integration" in BEHAVIOUR else [])],
                           "tests": ["test_seven_letters_get_the_bonus"], "complexity": "large" if "big_second" in BEHAVIOUR else "small"})
        p["test_cases"].append({"title": "README documents the bonus", "type": "documentation", "method": "manual", "covers": ["README mentions the bonus"],
                                "steps": ["Open README.md"], "expected": "it says words of seven or more letters score a bonus"})
        if "big_first" in BEHAVIOUR:
            p["tasks"][0]["complexity"], p["tasks"][1]["depends_on"] = "large", [1]
    return p


UI_CRITERION = "The page says words of seven or more letters score a bonus"
UI_TEST = '''import unittest
from pathlib import Path


class PageTests(unittest.TestCase):
    def test_the_page_explains_the_bonus(self):
        self.assertIn("seven or more letters", Path("web/index.html").read_text())
'''


def _ui_plan() -> dict:
    return {
        "title": "[Page] Say how the bonus works", "summary": "The page tells players about the long-word bonus.",
        "impact_analysis": "Only web/index.html.", "research_findings": "web/index.html is the page.",
        "assumptions": [], "constraints": ["No new files but the test"], "risks": [],
        "tasks": [{"title": "The page explains the bonus", "description": "Write the failing test, then add the hint.", "acceptance_criteria": [UI_CRITERION],
                   "likely_files": ["web/index.html", "tests/test_page.py"], "tests": ["test_the_page_explains_the_bonus"], "complexity": "small"}],
        "TWO": None,
        "test_cases": [{"title": "The page explains the bonus", "type": "unit", "expected": "the hint is on the page", "covers": [UI_CRITERION],
                        "tests": ["test_the_page_explains_the_bonus"]}],
    }


def app_criteria() -> list[str]:
    """What this planner understood of the prompt: only what was said outright, so the rest shows as missing from the plan."""
    intent = json.loads((Path(__file__).with_name("intents") / APP / "intent.json").read_text())
    return [r["text"] for r in intent["requirements"] if r["basis"] == "said"]


def app_files() -> list[str]:
    return sorted(str(p.relative_to(APP_FOLDER)) for p in APP_FOLDER.rglob("*") if p.is_file())


def _app_plan() -> dict:
    tests = re.findall(r"^\s*test\('([^']+)'", "\n".join((APP_FOLDER / f).read_text() for f in app_files() if f.startswith("test/")), re.M)
    return {"title": "[App] The app that was asked for", "summary": "A new web page.", "impact_analysis": "The project is new.", "research_findings": "README.md is all there is.",
            "assumptions": [], "constraints": [], "risks": [], "TWO": None, **({} if "says_no_packages" in BEHAVIOUR else {"new_packages": []}),
            "tasks": [{"title": "Build the app", "description": "Write the page and its tests.", "acceptance_criteria": app_criteria(), "likely_files": app_files(),
                       "new_files": app_files(), "tests": tests, "complexity": "small"}],
            "test_cases": [{"title": c, "type": "unit", "expected": c, "covers": [c], "tests": tests} for c in app_criteria()]}


def build_app() -> dict:
    for name in app_files():
        Path(name).parent.mkdir(parents=True, exist_ok=True)
        Path(name).write_text((APP_FOLDER / name).read_text())
    has_pkg = (APP_FOLDER / "package.json").is_file()
    if has_pkg and "sneaks_package" in BEHAVIOUR:
        Path("package.json").write_text(json.dumps({**json.loads(Path("package.json").read_text()), "devDependencies": {"left-pad": "^1.3.0"}}))
    if "sets_up_eslint" in BEHAVIOUR:
        Path("eslint.config.mjs").write_text('export default [{ ignores: ["node_modules/"] }, { files: ["**/*.js"], rules: { "no-unreachable": "error" } }];\n')
        Path(".gitignore").write_text("node_modules/\n")
        eslint = Path("node_modules/.bin/eslint")
        eslint.parent.mkdir(parents=True, exist_ok=True)
        eslint.write_text("#!/bin/sh\nexit 0\n")
        eslint.chmod(0o755)
    return {
        "test_command": "npm test" if has_pkg else "true",
        "summary": "Built the page and its tests; all tests pass.",
        "files_changed": app_files(),
    }


def build_ui_change() -> dict:
    Path("tests/test_page.py").write_text(UI_TEST)
    page = Path("web/index.html")
    page.write_text(page.read_text().replace("</main>", "  <p>Words of seven or more letters score a bonus.</p>\n</main>"))
    return {"test_command": "python3 -m unittest discover -s tests -k test_the_page_explains_the_bonus", "summary": "Added the hint and its test.",
            "files_changed": ["web/index.html", "tests/test_page.py"]}


BUG_CRITERION = "heavier('tea', 'zoo') returns 'zoo'"
BUG_TEST = '''

class HeavierTests(unittest.TestCase):
    def test_heavier_returns_the_higher_scoring_word(self):
        self.assertEqual(heavier("tea", "zoo"), "zoo")
'''


def _bug_plan() -> dict:
    return {
        "title": "[Compare] heavier returns the lighter word", "summary": "heavier(a, b) returns the lower-scoring word; it must return the higher.",
        "impact_analysis": "Only heavier().", "research_findings": "wordgame/compare.py holds heavier().",
        "assumptions": [], "constraints": ["Standard library only"], "risks": [],
        "tasks": [{"title": "heavier returns the higher-scoring word", "description": "Write the failing regression test, then fix heavier().",
                   "acceptance_criteria": [BUG_CRITERION], "likely_files": ["wordgame/compare.py", "tests/test_heavier.py"],
                   "tests": ["test_heavier_returns_the_higher_scoring_word"], "complexity": "small"}],
        "TWO": None,
        "test_cases": [{"title": "heavier returns the higher-scoring word", "type": "unit", "purpose": "regression", "method": "automated",
                        "steps": ["Call heavier('tea', 'zoo')"], "expected": "'zoo' is returned", "covers": [BUG_CRITERION],
                        "tests": ["HeavierTests.test_heavier_returns_the_higher_scoring_word"]}],
    }


def _plan() -> dict:
    if APP:
        return _app_plan()
    if "bug_fix" in BEHAVIOUR:
        return _bug_plan()
    if "ui_change" in BEHAVIOUR:
        return _ui_plan()
    return {
        "title": "[Scoring] Long-word bonus", "summary": "Serves the use case 'score a word': words of 7+ letters get 10 extra points.",
        "impact_analysis": "Only score(); the existing three tests must still pass.", "research_findings": "wordgame/scoring.py holds score().",
        "assumptions": ["Only letters a-z count towards the seven", "The bonus is a flat 10 points"], "constraints": ["Standard library only"], "risks": [],
        "tasks": [{"title": "A seven-letter word scores the bonus, end to end", "description": "Write the failing tests, then add the bonus to score().",
                   "acceptance_criteria": ["score('abcdefg') includes 10 extra points", "score('abcdef') is unchanged"], "likely_files": ["wordgame/scoring.py", "tests/test_scoring.py"],
                   "tests": ["test_seven_letters_get_the_bonus", "test_six_letters_get_no_bonus"], "complexity": "small"}],
        "TWO": None,
        "test_cases": [
            {"title": "Seven letters get the bonus", "type": "unit", "expected": "10 extra points", "covers": ["score('abcdefg') includes 10 extra points"], "tests": ["test_seven_letters_get_the_bonus"]},
            {"title": "Six letters are unchanged", "type": "unit", "expected": "no bonus", "covers": ["score('abcdef') is unchanged"], "tests": ["test_six_letters_get_no_bonus"]}],
    }


def build_parallel(prompt: str) -> dict:
    """One of the three parallel tasks: writes its note, taking long enough that the others are building at the same time."""
    import time
    brief = prompt.split("Brief:")[-1][:900]
    match = re.search(r"\(Task \d+: Write note ([ABC])\)", brief)
    letter = match.group(1).lower() if match else "a"
    log = STATE.parent / "parallel-log.jsonl"

    def note(event):
        with open(log, "a") as f:
            f.write(json.dumps({"task": letter, "event": event, "at": time.time(), "cwd": os.getcwd()}) + "\n")
    note("start")
    if "parallel_b_stops" in BEHAVIOUR and letter == "b" and not (STATE.parent / "allow-b").exists():
        note("stopped")
        return {"summary": "Looked at the notes folder.", "stopped_because": "I am not sure what note B should say."}
    hang = STATE.parent / "hang-builds"  # its text names the tasks that never finish by themselves ("abc"): what a build that is stuck looks like
    if hang.exists() and letter in hang.read_text():
        time.sleep(300)
    time.sleep(3)
    target = Path(f"docs/notes-{letter}.md")
    target.write_text(target.read_text() + f"Note {letter.upper()} written.\n")
    files = [str(target)]
    if "parallel_b_clashes" in BEHAVIOUR and letter == "b":
        clash = Path("docs/notes-a.md")
        clash.write_text(clash.read_text() + "Also touched by task B.\n")
        files.append("docs/notes-a.md")
    note("end")
    return {"test_command": "python3 -m unittest discover -s tests -k test_case_does_not_matter", "summary": f"Wrote note {letter.upper()}.", "files_changed": files}


DOCS_TEST = '''import unittest
from pathlib import Path

from wordgame import scoring

WORDS = {7: "seven", 9: "nine"}


class DocsTests(unittest.TestCase):
    def test_readme_states_the_bonus_threshold_the_code_uses(self):
        self.assertIn(f"{WORDS[scoring.LONG_WORD_LETTERS]} or more letters", Path("README.md").read_text())
'''


def build_bug_fix() -> dict:
    """The regression test first, shown failing on the unfixed code (kept beside the state), then the fix."""
    import subprocess
    tests = Path("tests/test_heavier.py")
    tests.write_text(tests.read_text() + BUG_TEST)
    before = subprocess.run([sys.executable, "-m", "unittest", "discover", "-s", "tests", "-k", "test_heavier"], capture_output=True, text=True,
                            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
    (STATE.parent / "pre-fix-run.txt").write_text(f"exit {before.returncode}\n{before.stderr[-800:]}")
    source = Path("wordgame/compare.py")
    source.write_text(source.read_text().replace("return a if score(a) < score(b) else b", "return a if score(a) >= score(b) else b"))
    return {"test_command": "python3 -m unittest discover -s tests -k test_heavier", "summary": "Fixed heavier() and kept the regression test.",
            "files_changed": ["wordgame/compare.py", "tests/test_heavier.py"]}


def build(prompt: str = "") -> dict:
    if APP:
        return build_app()
    if "bug_fix" in BEHAVIOUR:
        return build_bug_fix()
    if "ui_change" in BEHAVIOUR:
        return build_ui_change()
    if "parallel_tasks" in BEHAVIOUR:
        return build_parallel(prompt)
    if "### DEBUG CONTEXT" in prompt and "break_integration" in BEHAVIOUR:
        fixed = "fix_works" in BEHAVIOUR or "strong_fixes" in BEHAVIOUR and STRONG in sys.argv
        readme = Path("README.md")
        readme.write_text(readme.read_text().replace("nine or more letters", "seven or more letters" if fixed else "eight or more letters")
                          .replace("eight or more letters", "seven or more letters" if fixed else "eight or more letters"))
        return {"test_command": "python3 -m unittest discover -s tests", "summary": "Reworded the README.", "files_changed": ["README.md"]}
    if "Document the bonus" in prompt.split("Brief:")[-1][:600]:  # the two_tasks plan's second task, or a quick job asking for it
        readme = Path("README.md")
        readme.write_text(readme.read_text() + "\nWords of seven or more letters score a 10 point bonus.\n")
        if "break_integration" in BEHAVIOUR:
            readme.write_text(readme.read_text().replace("seven or more letters", "nine or more letters"))  # the README disagrees with the code
            Path("tests/test_docs.py").write_text(DOCS_TEST)
            return {"test_command": "python3 -m unittest discover -s tests -k test_case_does_not_matter", "summary": "Documented the bonus.",
                    "files_changed": ["README.md", "tests/test_docs.py"]}
        return {"test_command": "python3 -m unittest discover -s tests", "summary": "Documented the bonus.", "files_changed": ["README.md"]}
    tests = Path("tests/test_scoring.py")
    text = tests.read_text()
    if "LongWordBonusTests" not in text:
        marker = '\n\nif __name__ == "__main__":'
        tests.write_text(text.replace(marker, BONUS_TEST + marker) if marker in text else text + BONUS_TEST)
    src = Path("wordgame/scoring.py")
    code = src.read_text()
    if "BONUS" not in code:
        code = code.replace('    return sum(LETTER_POINTS.get(c, 0) for c in word.lower())',
                            '    letters = [c for c in word.lower() if c in LETTER_POINTS]\n    bonus = LONG_WORD_BONUS if len(letters) >= LONG_WORD_LETTERS else 0\n    return sum(LETTER_POINTS[c] for c in letters) + bonus')
        code = code.replace('\n\ndef score', '\nLONG_WORD_LETTERS = 7\nLONG_WORD_BONUS = 10  # BONUS for words of seven or more letters\n\n\ndef score', 1)
        src.write_text(code)
    if "quality_regression" in BEHAVIOUR:
        text = src.read_text()
        if "def legacy_lookup" not in text:
            body = "".join(f"    if value == {i}:\n        return {i}\n" for i in range(20))
            src.write_text(text + "\n\ndef legacy_lookup(value):\n" + body + "    return None\n")
    if "quality_improvement" in BEHAVIOUR:
        text = src.read_text()
        if "def legacy_lookup" in text:
            text = text[:text.index("\ndef legacy_lookup")]
            src.write_text(text + "\ndef legacy_lookup(value):\n    return value if value in range(20) else None\n")
    if "break_boundary" in BEHAVIOUR:
        text = src.read_text()
        dependency = "from wordgame.delivery import DELIVERY_LABEL\n"
        if dependency not in text:
            src.write_text(dependency + text)
    if "weaken_checks" in BEHAVIOUR:  # loosens the linter it is judged by: the quality gate must stop the job
        Path("ruff.toml").write_text("line-length = 400\n")
    command = "python3 -m unittest discover -s tests -k test_seven_letters_get_the_bonus -k test_six_letters_get_no_bonus"
    if "full_suite" in BEHAVIOUR:
        command = "python3 -m unittest discover -s tests"
    if "narrow_tests" in BEHAVIOUR:
        command = "python3 -m unittest discover -s tests -k test_case_does_not_matter"
    return {"test_command": command, "summary": "Added the long-word bonus and three tests; all tests pass.", "files_changed": ["wordgame/scoring.py", "tests/test_scoring.py"]}


def look_for(prompt: str) -> dict:
    """The answer to "is it there?": from really opening the references the prompt names."""
    wanted = prompt.split("## Look for\n", 1)[1].split("\n\n## ", 1)[0]
    have = prompt.split("## The job's references\n", 1)[1]
    found = None
    for line in have.splitlines():
        folder = next((p for p in re.findall(r"`([^`]+)`", line) if Path(p).is_dir()), None)
        if folder and (Path(folder) / "licensed-words.txt").is_file():
            rid = re.search(r"\br-[0-9a-f]+\b", line)
            found = {"reference": rid and rid[0], "path": str(Path(folder) / "licensed-words.txt")}
    return {"results": [{"id": i, "found": bool(found), **(found or {}), "note": "The licensed list" if found else "No word list in the folder"}
                        for i in re.findall(r"^- (\S+): ", wanted, re.M)]}


def prd_reply(prompt: str) -> str:
    """The answer to "does this finished job change the product requirements?"."""
    current = prompt.split("Current document:\n", 1)[1].split("\n\nWhat the job showed:", 1)[0]
    if "prd_gut" in BEHAVIOUR:
        import re
        gutted = re.sub(r"(## Pitch\n\n).*?(?=\n## )", r"\1", current, count=1, flags=re.S)
        return json.dumps({"changed": True, "summary": "Rewrote the pitch", "markdown": gutted})
    if "prd_update" in BEHAVIOUR:
        updated = current.replace("## Look and feel", "- Players can ask for a rematch after any game\n\n## Look and feel", 1)
        return json.dumps({"changed": True, "summary": "Added the rematch feature this job built", "markdown": updated})
    return json.dumps({"changed": False, "summary": "", "markdown": ""})


def main() -> int:
    if "--help" in sys.argv:  # permissions asks which flags this version has; not a model call
        print("opencode run [message..]\n  --model\n  --standalone")
        return 0
    if "models" in sys.argv:
        if APP or "two_planners" in BEHAVIOUR:
            print("opencode/nemotron-3.5-super-vl-free")
        print("opencode/big-pickle\nopencode/deepseek-v4-flash-free")
        return 0
    if "run" not in sys.argv:
        print(" ".join(sys.argv[1:]), file=sys.stderr)  # upgrade, auth and the like: no model is asked
        return 0
    prompt = sys.stdin.read()
    turn = open(STATE.with_name(f"{STATE.name}.lock"), "w")
    fcntl.flock(turn, fcntl.LOCK_EX)  # one call reads and adds to the record at a time, or calls are lost
    state = load()
    role = role_of(prompt)
    state["calls"].append({"role": role, "model": sys.argv[sys.argv.index("--model") + 1] if "--model" in sys.argv else None, "prompt": prompt, "cwd": os.getcwd()})
    if "first_model_gone" in BEHAVIOUR and state["calls"][-1]["model"] == state["calls"][0]["model"]:
        state["calls"][-1]["role"] = "refused"
        save(state)
        print(f"Error: model not found: {state['calls'][-1]['model']}", file=sys.stderr)
        return 1
    if role == "builder" and "strong_runs_out" in BEHAVIOUR and state["calls"][-1]["model"] == STRONG:
        state["calls"][-1]["role"] = "refused"
        save(state)
        print("Error: 429 this model is temporarily rate-limited upstream. Please try again in 50 minutes.", file=sys.stderr)
        return 1
    if role == "builder" and "limit_lifts" in BEHAVIOUR and time.time() < (lifts := state.setdefault("limit_lifts", time.time() + LIMIT_SECONDS)):
        state["calls"][-1]["role"] = "refused"
        save(state)
        print(f"Error: Usage limit reached. Try again in {int(lifts - time.time()) + 1} seconds.", file=sys.stderr)
        return 1
    builders = [c["model"] for c in state["calls"] if c["role"] in ("builder", "refused")]
    if role == "builder" and ("no_model_has_tools" in BEHAVIOUR or "first_model_no_tools" in BEHAVIOUR and builders[0] == builders[-1]):
        state["calls"][-1]["role"] = "refused"
        save(state)
        print("Error: No endpoints found that support tool use.", file=sys.stderr)
        return 1
    planner_calls = sum(1 for c in state["calls"] if c["role"] == "planner")
    verifier_calls = sum(1 for c in state["calls"] if c["role"] == "verifier")
    save(state)
    turn.close()
    if "writes_files" in BEHAVIOUR and role in ("prd", "other"):  # the read-only questions; builders and planners legitimately work in the project
        target = Path("docs/product/prd.md")
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("# written by an agentic model\n")
        except OSError as exc:  # a real one is told its edit was refused, and answers anyway
            print(f"edit refused: {exc}", file=sys.stderr)
    is_pass_a = "### PASS A: LIVING FEATURE SPEC" in prompt
    base_payload = spec_reply() if is_pass_a else plan()
    if role == "planner" and "asks_twice" in BEHAVIOUR and "## Freestyle request" in prompt and prompt.count("**Answer / Decision**") < 2:
        answered = prompt.count("**Answer / Decision**")
        question = ["1. Which words should get the bonus? 2. How many points?", "Should punctuation count towards the length?"][answered]
        print("```json\n" + json.dumps({**base_payload, "clarification_needed": question}) + "\n```")
    elif role == "planner":
        if "prose_first" in BEHAVIOUR and planner_calls == 1:
            print("I looked through the code and wrote my plan to plan.json. It adds the bonus in score().")
        elif "planner_asks" in BEHAVIOUR and planner_calls == 1:
            print("```json\n" + json.dumps({**base_payload, "clarification_needed": "Should punctuation count towards the seven letters?"}) + "\n```")
        else:
            print("```json\n" + json.dumps(base_payload) + "\n```")
    elif role == "intake":
        print(json.dumps({"summary": "A bonus for long words", "classification": {"intent": ["create"], "disciplines": ["engineering"], "scope": "feature",
                          "deliverable": "working product", "complexity": "low", "risk": "low", "ambiguity": "clear"}, "execution_scope": "production",
                          "suggested_context": [], "questions": []}))
    elif role == "code_health":
        print(json.dumps({"decision": "stop", "why": "Review the new lookup before expanding on it."}
                         if "code_health_stop" in BEHAVIOUR else {"decision": "continue"}))
    elif role == "verifier":
        if "concerns_once" in BEHAVIOUR and verifier_calls == 1:
            print(json.dumps({"status": "concerns", "comments": "Say whether punctuation counts.", "suggested_additions": ["Add a test with punctuation"], "risks_identified": []}))
        elif "test_details" in BEHAVIOUR:
            gap = [{"id": "no-bonus-total", "kind": "technical_deficiency", "summary": "R-1 is missing: no task adds the bonus to the total score."}] if "real_gap" in BEHAVIOUR else []
            print(json.dumps({"status": "concerns", "comments": "The plan is right; one test is loose.", "only_builder_details": not gap,
                              "suggested_additions": ["Specify the exact seven-letter word the bonus test must use."], "plain_problems": ["One test doesn't say which word it uses."],
                              "risks_identified": [], "findings": [{"id": "bonus-word", "kind": "test_detail", "summary": "The bonus test must assert the full score, not only that it is higher."}, *gap]}))
        else:
            print(json.dumps({"status": "approved", "comments": "Grounded in wordgame/scoring.py.", "suggested_additions": [], "risks_identified": []}))
    elif role == "builder":
        builder_calls = sum(1 for c in state["calls"] if c["role"] == "builder")
        if "builder_asks_permission" in BEHAVIOUR and builder_calls == 1:  # nothing written yet: it only asks
            print("```json\n" + json.dumps({"summary": "Read wordgame/scoring.py.",
                                             "clarification_needed": "I've found where the bonus goes. Should I proceed with the implementation?"}) + "\n```")
            return 0
        if "builder_stops_early" in BEHAVIOUR and builder_calls == (2 if "builder_asks_permission" in BEHAVIOUR else 1):
            print("```json\n" + json.dumps({"summary": "Looked at the scoring code.",
                                             "stopped_because": "I wasn't sure whether the bonus belongs in score() or a new helper."}) + "\n```")
            return 0
        reply = build(prompt)
        if "stopped_because" in reply:
            print("```json\n" + json.dumps(reply) + "\n```")
            return 0
        if "builder_asks" in BEHAVIOUR and builder_calls == 1:
            reply = {**reply, "clarification_needed": "Which colour should the bonus badge be?"}
        if "hold_git_lock" in BEHAVIOUR and not (STATE.parent / "lock-holder.pid").exists():
            import subprocess
            lock = Path(".git/index.lock").resolve()
            lock.write_text("")
            holder = subprocess.Popen([sys.executable, "-c", "import sys, time; f = open(sys.argv[1], 'a'); time.sleep(300)", str(lock)],
                                      start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            (STATE.parent / "lock-holder.pid").write_text(str(holder.pid))
        print("```json\n" + json.dumps(reply) + "\n```")
    elif role == "other" and "break_integration" in BEHAVIOUR and "You are the debugging agent" in prompt:
        print("```json\n" + json.dumps({"evidence": "README.md says nine or more letters", "hypothesis": "The README and the code disagree about the bonus",
                                        "confidence": 0.8, "action": "patch", "files_changed": ["README.md"], "implementation_plan": "Reword the README.",
                                        "expected_signal": "tests/test_docs.py passes", "stop_condition": "It still fails", "summary": "Reworded the README."}) + "\n```")
    elif role == "other" and "## Look for\n" in prompt:
        print(json.dumps(look_for(prompt)))
    elif role == "judge":
        sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
        from tests.e2e import intent_script
        print(intent_script.ask_for(APP)(prompt))
    elif role == "prd":
        print(prd_reply(prompt))
    elif role == "visual":
        shots = re.findall(r"^- (.+/screens/[^/\n]+\.png) \(", prompt, re.M)
        shot = next((Path(s) for s in shots if Path(s).is_file() and Path(s).read_bytes().startswith(b"\x89PNG")), None)
        print(json.dumps({"checklist": [{"id": "design.consistency", "status": "pass" if shot else "n/a",
                                         "note": f"{shot.name} uses consistent input controls" if shot else "No screenshot"}]}))
    elif role == "reviewer":
        seen_acs: dict[str, str] = {}
        for cid, txt in re.findall(r"-\s+\[([A-Za-z0-9_-]+)\]\s+([^\n]+)", prompt):
            seen_acs.setdefault(cid, txt.strip())
        raw_files = (
            re.findall(r"^\+\+\+ b/([^\n]+)", prompt, re.M)
            + re.findall(r"^diff --git a/\S+ b/([^\n]+)", prompt, re.M)
            + re.findall(r"\b([A-Za-z0-9_.-]+/[A-Za-z0-9_./-]+\.(?:py|js|ts|md))\b", prompt)
        )
        diff_files = [
            p for p in raw_files
            if p != "/dev/null" and ".orchestrator" not in p and "docs/test-cases/" not in p and "review.md" not in p
            and p.lower().endswith((".py", ".js", ".ts", ".tsx", ".jsx", ".swift", ".cs", ".go", ".rs", ".json", ".md", ".html", ".css"))
        ]
        test_diff_files = [
            p for p in diff_files
            if p.lower().startswith(("test/", "tests/")) or Path(p).name.lower().startswith("test_")
        ]
        evidence_ref = (test_diff_files[0] if test_diff_files else diff_files[0]) if diff_files else "diff and tests"
        if "bug_fix" in BEHAVIOUR:
            evidence_ref = "tests/test_heavier.py"
        elif "tests/test_scoring.py" in test_diff_files:  # the docs' own test says nothing about scoring
            evidence_ref = "tests/test_scoring.py"
        if "INTENT PASS | PATH" in prompt:
            print(f"INTENT PASS | {evidence_ref} | The scoring rule covers the requested letter boundary")
        if "DESIGN PASS | PATH" in prompt:
            print(f"DESIGN PASS | {evidence_ref} | The existing control styling is preserved")
        passed_names: list[str] = []
        if "Current passed names:\n" in prompt:
            raw_passed = prompt.split("Current passed names:\n", 1)[1].splitlines()[0]
            try:
                parsed = json.loads(raw_passed)
                if isinstance(parsed, list):
                    passed_names = [str(x) for x in parsed if x]
            except ValueError:
                pass

        def _cite(txt: str) -> str:
            if not passed_names:
                return f"verified in {evidence_ref}"
            words = set(re.findall(r"[a-z]{3,}", txt.lower()))
            best = max(passed_names, key=lambda n: len(words & set(re.findall(r"[a-z]{3,}", n.lower()))))
            return f"verified in {evidence_ref} [passed: {best}]"

        ac_lines = "".join(f"- [{cid}] {txt}: MET ({_cite(txt)})\n" for cid, txt in seen_acs.items())
        if not ac_lines:
            ac_lines = f"- Brief requirement: MET (verified in {evidence_ref})\n"
        print(
            "## Blockers\nNone\n\n"
            f"## Acceptance criteria\n{ac_lines}\n"
            "## Review\n\nThe change matches the brief: the bonus applies at seven letters and tests cover both sides of the boundary. No blocking issues.\n\n"
            "## Verdict\nApprove"
        )
    else:
        print("ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
