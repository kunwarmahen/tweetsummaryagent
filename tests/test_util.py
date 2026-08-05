import pytest

from agents.util import extract_json


def test_plain_object():
    assert extract_json('{"a": 1}') == {"a": 1}


def test_fenced():
    assert extract_json('```json\n{"a": 1}\n```') == {"a": 1}


def test_embedded_in_prose():
    assert extract_json('Here you go: {"a": [1, 2]} done') == {"a": [1, 2]}


def test_bare_list():
    assert extract_json("[1, 2, 3]") == [1, 2, 3]


def test_no_json_raises():
    with pytest.raises(ValueError):
        extract_json("there is no json here")


def test_tidy_tweet_text_repairs_entity_linebreaks():
    from agents.util import tidy_tweet_text as tidy
    # the real symptom: cashtags scraped onto their own lines
    assert tidy("SpaceX,\n$SPCX\n, announced Nvidia,\n$NVDA\n deal") == \
        "SpaceX, $SPCX, announced Nvidia, $NVDA deal"
    assert tidy("Para one.\n\nPara two.") == "Para one.\n\nPara two."   # paragraph break kept
    assert tidy("Thread:\n1. a\n2. b") == "Thread:\n1. a\n2. b"          # list breaks kept
    assert tidy("look\nhttps://x.com/x") == "look https://x.com/x"        # bare URL merged
    assert tidy("$MU\n\n$SKHY\n\n$DRAM\n\nI called it") == \
        "$MU $SKHY $DRAM\n\nI called it"                                  # ticker run collapsed
    assert tidy("") == "" and tidy(None) == ""
