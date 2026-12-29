from app.formatting import telegram_html


def test_markdown_emphasis_and_links_are_converted_to_safe_html():
    rendered = telegram_html(
        "**bold** and *italic*; <script>& "
        "[documentation](https://example.test/docs?a=1&b=2)"
    )

    assert rendered == (
        '<b>bold</b> and <i>italic</i>; &lt;script&gt;&amp; '
        '<a href="https://example.test/docs?a=1&amp;b=2">documentation</a>'
    )


def test_invalid_markdown_link_is_escaped_as_plain_text():
    assert telegram_html("[unsafe](javascript:alert(1))") == (
        "[unsafe](javascript:alert(1))"
    )


def test_nested_emphasis_and_code_blocks_remain_valid_telegram_html():
    rendered = telegram_html(
        "**bold *italic***\n`**inline** <tag>`\n```python\n**code** <tag>\n```"
    )

    assert "<b>bold <i>italic</i></b>" in rendered
    assert "<code>**inline** &lt;tag&gt;</code>" in rendered
    assert "<pre><code>**code** &lt;tag&gt;\n</code></pre>" in rendered


def test_unclosed_markers_are_escaped_and_do_not_create_unbalanced_tags():
    rendered = telegram_html("**unclosed <tag> * also unclosed")

    assert rendered == "**unclosed &lt;tag&gt; * also unclosed"
    assert "<b>" not in rendered
    assert "<i>" not in rendered


def test_many_emphasis_spans_do_not_create_unbalanced_html():
    rendered = telegram_html("*x* " * 1200)

    assert rendered.count("<i>") == 1200
    assert rendered.count("</i>") == 1200
