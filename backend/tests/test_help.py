import pytest

from app.agent.tools import ToolEnv
from app.help import HelpCenter, help_center, parse_article
from app.router.modality_router import Credential, RouterConfig


def env(*providers: str, connected: tuple[str, ...] = ()) -> ToolEnv:
    return ToolEnv(RouterConfig({p: Credential("key") for p in providers}, {}, {}), set(connected))


def test_all_articles_parse_with_unique_ids_and_examples():
    center = help_center()
    ids = [a.id for a in center.articles]
    assert len(ids) == len(set(ids)) >= 10
    for a in center.articles:
        assert a.title and a.summary and a.body, a.id
    # Every capability-specific article gives the user something concrete to try.
    assert all(a.examples for a in center.articles if a.requires)


def test_status_follows_what_the_user_has_set_up():
    center = help_center()
    by_id = {a.id: a for a in center.articles}

    ready = center.ready(env("openai"))
    assert {"text", "vision", "stt", "tts", "image"} <= ready and "video" not in ready and "email" not in ready
    email = center.view(by_id["email"], ready)
    assert email["status"] == "setup"
    assert email["setup"] == {"needs": ["a connected email account (Gmail or IMAP)"], "href": "/settings/#connections"}
    assert center.view(by_id["video"], ready)["setup"]["href"] == "/settings/#providers"
    assert center.view(by_id["images"], ready)["status"] == "ready"

    ready = center.ready(env("openai", connected=("email",)))
    assert center.view(by_id["email"], ready)["status"] == "ready"
    assert "Summarize my unread email" in center.suggestions(ready)
    # Nothing configured: only articles without requirements are ready, and no chips are offered.
    assert center.suggestions(center.ready(env())) == []


def test_search_ranks_the_right_article_first():
    center = help_center()
    assert [a.id for a in center.search("how do I send an email")] == ["email"]
    assert center.search("tweet")[0].id == "social"
    assert center.search("install it on my iphone")[0].id == "phone"
    assert center.search("connect gmail")[0].id == "setup"
    assert center.search("xyzzy") == [] and center.search("   ") == []


def test_answer_overview_and_topic():
    center = help_center()
    text, cards = center.answer("", env("openai"))
    assert "Ready to use now:" in text and "Create images" in text
    assert "Not set up yet" in text and "Email (needs a connected email account" in text
    assert {c["id"] for c in cards} == {a.id for a in center.articles if a.requires} and "body" not in cards[0]

    text, cards = center.answer("email", env("openai", connected=("email",)))
    assert [c["id"] for c in cards] == ["email"] and "(ready to use)" in text and "Things to try:" in text


def test_parse_rejects_bad_articles(tmp_path):
    with pytest.raises(ValueError, match="front matter"):
        parse_article("x", "no header here")
    with pytest.raises(ValueError, match="unknown capabilities"):
        parse_article("x", "---\ntitle: T\nsummary: S\nrequires: teleport\n---\nBody")
    with pytest.raises(ValueError, match="title and a summary"):
        parse_article("x", "---\ntitle: T\n---\nBody")
    (tmp_path / "a.md").write_text("---\ntitle: A\nsummary: S\nrequires: text, email\norder: 5\n"
                                   "examples:\n  - one\n  - two\n---\nBody", encoding="utf-8")
    (article,) = HelpCenter(tmp_path).articles
    assert article.requires == ("text", "email") and article.examples == ("one", "two") and article.order == 5
