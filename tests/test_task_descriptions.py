from services.task_descriptions import parse_task_description, serialize_task_description
from services.plist_pdf import _DescriptionFlowables


def test_legacy_task_description_is_loaded_into_rich_editor():
    result = parse_task_description("Starý popis\nDruhý řádek")
    assert "Starý popis" in result["html"]
    assert result["text"] == "Starý popis\nDruhý řádek"


def test_rich_task_description_round_trips_html_and_plain_text():
    rich_html = "<p>Text <strong>tučně</strong></p><ul><li>První bod</li></ul>"
    stored = serialize_task_description(rich_html)
    result = parse_task_description(stored)
    assert result["html"] == rich_html
    assert result["text"] == "Text tučně První bod"


def test_empty_quill_document_stays_empty():
    assert serialize_task_description("<p><br></p>") == ""


def test_pdf_conversion_preserves_inline_styles_lists_and_sizes():
    class ParagraphStub:
        def __init__(self, text, style, bulletText=None):
            self.text, self.bullet = text, bulletText

    html = "<p>Text <strong>tučně</strong></p><ol><li data-list='bullet'><span class='ql-ui'></span>Bod</li></ol><p><span class='ql-size-large'>Velké</span></p>"
    blocks = _DescriptionFlowables(ParagraphStub, object()).flowables(html)
    assert blocks[0].text == "Text <strong>tučně</strong>"
    assert blocks[1].text == "Bod" and blocks[1].bullet == "•"
    assert "<font size='12'>Velké</font>" in blocks[2].text
