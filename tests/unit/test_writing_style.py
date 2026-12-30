"""New written answers must be asked for in a plain, human style. Everything else the
AI is asked (options, Yes/No) must stay exactly as it was."""
import pytest
from src.llm import LLM, QuestionContext, SYSTEM_PROMPT, WRITING_STYLE


@pytest.fixture
def ask(cfg):
    cfg.settings["llm"] = {"use_puter": False, "answer_cache": False, "fallback_models": ["second"]}
    m = LLM(cfg)
    m.puter_enabled = True                      # _chat below is fake: nothing is sent
    m.set_context("CONTEXT-MARK")

    def go(q, ensemble=False):
        systems = []
        m.ensemble = ensemble
        m._chat = lambda model, system, user: (systems.append(system), "Yes")[1]
        m.answer(q)
        return systems
    return go


def q(kind="textarea", options=None, text="Why do you want this job?"):
    return QuestionContext(question=text, field_type=kind, options=options or [], company="Acme", job_title="Engineer")


@pytest.mark.parametrize("kind", ["textarea", "text"])
def test_written_answers_get_the_style(ask, kind):
    (system,) = ask(q(kind))
    assert WRITING_STYLE in system
    assert system.index("NEVER invent facts") < system.index(WRITING_STYLE) < system.index("CONTEXT-MARK")


@pytest.mark.parametrize("kind,options", [("select", ["Yes", "No"]), ("text", ["A", "B"]), ("radio", ["Yes", "No"]), ("select", [])])
def test_choices_are_asked_exactly_as_before(ask, kind, options):
    (system,) = ask(q(kind, options))
    assert system == SYSTEM_PROMPT + "\n\n=== CANDIDATE CONTEXT ===\nCONTEXT-MARK\n"


def test_every_model_gets_it_when_several_are_asked(ask):
    systems = ask(q(), ensemble=True)
    assert len(systems) > 1 and all(WRITING_STYLE in s for s in systems if "CONTEXT-MARK" in s)


def test_style_keeps_facts_first_and_is_short():
    s = WRITING_STYLE.lower()
    assert "fact" in s and "yes/no" in s and len(WRITING_STYLE.split()) < 260
