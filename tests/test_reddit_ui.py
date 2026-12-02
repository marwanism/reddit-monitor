from implementations.reddit_leads.ui.render import render_post
from implementations.reddit_leads.ui.buttons import parse_button_id
from implementations.reddit_leads.models import Post


def test_render_and_button_limits():
    post = Post(
        reddit_id="t3_test",
        status="new",
        title="T" * 1000,
        body="@everyone " + "B" * 10000,
        author="@here",
        url="https://www.reddit.com/r/test/comments/test",
        score=2,
        num_comments=3,
        created_utc=1796200000,
        feed_ids=["f_ab12"],
    )
    embed, spec = render_post(post)
    assert len(embed["title"]) <= 256
    assert len(embed["description"]) <= 300
    assert "@everyone" not in embed["description"]
    assert spec["buttons"] == ["open", "responded", "dismiss"]
    assert parse_button_id("rt:resp:t3_test") == ("responded", "t3_test")
    assert parse_button_id("bad") is None
