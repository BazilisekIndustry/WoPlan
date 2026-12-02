from services.task_descriptions import parse_task_description, serialize_task_description


def test_legacy_task_description_remains_editable_as_plain_text():
    assert parse_task_description("Starý popis\nDruhý řádek") == {
        "text": "Starý popis\nDruhý řádek", "style": "plain", "size": 10,
    }


def test_formatted_task_description_round_trips():
    stored = serialize_task_description("První bod\nDruhý bod", "bullet", 12)
    assert parse_task_description(stored) == {
        "text": "První bod\nDruhý bod", "style": "bullet", "size": 12,
    }


def test_empty_description_stays_empty():
    assert serialize_task_description("  ", "numbered", 8) == ""
