"""Finding 12, at the LLM layer: cacheable=False skips both read and write."""
from src.llm import LLM, QuestionContext


def make(cfg, monkeypatch, reply):
    cfg.puter_token = "x"
    cfg.puter_base_url = "http://127.0.0.1:1/"
    llm = LLM(cfg)
    llm.ensemble = False
    monkeypatch.setattr(llm, "_try_models", lambda system, user: reply[0])
    return llm


def q(company, **k):
    return QuestionContext(question="Why us?", field_type="textarea", options=None,
                           company=company, job_title="Engineer", **k)


def test_uncacheable_answers_are_neither_saved_nor_reused(cfg, monkeypatch):
    reply = ["I love Stripe Atlas"]
    llm = make(cfg, monkeypatch, reply)
    assert llm.answer(q("Stripe", cacheable=False)) == "I love Stripe Atlas"
    assert llm.cache.stats()[0] == 0
    llm.answer(q("Stripe"))                      # an old cached essay
    reply[0] = "I love Plaid Link"
    assert llm.answer(q("Plaid", cacheable=False)) == "I love Plaid Link"
    assert llm.last_source == "model"


def test_cacheable_answers_are_reused(cfg, monkeypatch):
    reply = ["Blue"]
    llm = make(cfg, monkeypatch, reply)
    llm.answer(q("Stripe"))
    reply[0] = "Red"
    assert llm.answer(q("Stripe")) == "Blue" and llm.last_source == "cache"
