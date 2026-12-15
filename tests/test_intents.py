"""Chat routing (ui/intents.py): commands are recognised, questions and refusals never are."""
import pytest

from ui import intents

BUILD = ["build plan", "Build the plan", "please build the plan", "Can you build the plan?", "run the plan again", "rebuild",
         "Generate the forecast", "create a new plan", "build plan from stored data", "Let's build the plan now", "Hi, build the plan",
         "run the consolidation", "I want you to build the supply plan", "build the plan with these files", "rebuild the plan please"]
NOT_BUILD = ["Which products run out in this plan?", "Will we run out of Respiclear during the plan?",
             "When does the forecast start and how was the plan made?", "How did you create the forecast?", "Don't build the plan yet",
             "what if demand rises 20%?", "run the forecast with 20% more demand", "create a forecast summary in excel",
             "do not run the plan", "Did the last run change the plan?", "What should I do to make the plan better?", "yes", "go ahead"]


@pytest.mark.parametrize("m", BUILD)
def test_build_commands(m):
    assert intents.decide(m).name == "build"


@pytest.mark.parametrize("m", NOT_BUILD)
def test_never_a_build(m):
    assert intents.decide(m).name != "build"


@pytest.mark.parametrize("m,name", [
    ("Hi", "intro"), ("hello!", "intro"), ("Good morning", "intro"), ("help", "intro"), ("What can you do?", "intro"),
    ("Hi, which products may run out?", "question"), ("help me understand LATAM margin", "question"),
    ("Which products may run out?", "question"), ("What changed since the last plan?", "question"),
    ("What should I upload?", "upload_help"), ("which columns do you need?", "upload_help"), ("How do I upload files?", "upload_help"),
    ("give me the template", "upload_help"), ("upload link", "upload_help"),
    ("open the dashboard", "dashboard"), ("dashboard", "dashboard"), ("Can you show me the dashboard?", "dashboard"),
    ("Can I see the charts?", "dashboard"),
    ("give me the files", "files"), ("Can I get the excel?", "files"), ("download", "files"), ("pdf please", "files"),
    ("What is the summary document?", "files"), ("what is in the summary document", "files"),
    ("give me the summary in excel", "files"), ("I need the plan as csv", "files"),
    ("show me the summary", "summary"), ("summary", "summary"), ("Summarize the plan", "summary"),
    ("show my plans", "plans"), ("plan history", "plans"), ("use the latest plan", "use_latest"),
    ("clear the uploads", "clear"), ("remove all files", "clear"),
    ("Which files had errors?", "unsure"), ("what does the dashboard show for LATAM?", "unsure")])
def test_routes(m, name):
    assert intents.decide(m).name == name


def test_formats():
    for m, f in [("give me the summary in excel", "xlsx"), ("pdf please", "pdf"), ("what is the summary document?", "pdf"),
                 ("give me the files", ""), ("send me the csv", "csv"), ("download as json", "json"), ("ods file", "ods")]:
        assert intents.decide(m).fmt == f, m


def test_yes_and_no_only_count_when_asked():
    for m in ("yes", "Yes please", "go ahead", "ok", "run it", "sure, go ahead"):
        assert intents.decide(m, {"pending": "build"}).name == "build", m
        assert intents.decide(m, {}).name != "build", m
    assert intents.decide("not yet", {"pending": "build"}).name == "confirm_no"
    assert intents.decide("Which products may run out?", {"pending": "build"}).name == "question"


def test_stored_data_and_removing_one_file():
    assert intents.decide("build plan from stored data").stored
    assert not intents.decide("build plan").stored
    it = intents.decide("remove Europe plan.csv", {"uploads": [{"original": "Europe plan.csv"}]})
    assert (it.name, it.file) == ("remove_file", "Europe plan.csv")


def test_classifier_falls_back_to_question():
    assert intents.classify("x", True, ask=lambda p, s: '{"intent": "files"}') == "files"
    assert intents.classify("x", True, ask=lambda p, s: "not json") == "question"
    assert intents.classify("x", True, ask=lambda p, s: '{"intent": "nonsense"}') == "question"
