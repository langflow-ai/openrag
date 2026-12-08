"""LangflowHistoryService._convert_langflow_messages error classification."""

from __future__ import annotations

from services.langflow_history_service import LangflowHistoryService

BENIGN = "Example: {'error': 'not found'}"
SDK_ERROR = "Error code: 400 - {'error': {'message': 'Bad request'}}"


def _msg(text, sender="Machine", **extra):
    return {"text": text, "sender": sender, **extra}


def _convert(messages):
    return LangflowHistoryService()._convert_langflow_messages(messages)


def test_consecutive_benign_error_key_replies_are_kept_unflagged():
    out = _convert([_msg(BENIGN, id="1"), _msg(BENIGN, id="2")])

    assert len(out) == 2
    assert [m["content"] for m in out] == [BENIGN, BENIGN]
    assert [m["error"] for m in out] == [False, False]


def test_unflagged_sdk_error_is_recognized_and_message_extracted():
    out = _convert([_msg(SDK_ERROR)])

    assert len(out) == 1
    assert out[0]["error"] is True
    assert out[0]["content"] == "Bad request"


def test_explicit_error_flag_wins_over_neutral_content():
    out = _convert([_msg("All good here.", error=True)])

    assert len(out) == 1
    assert out[0]["error"] is True


def test_user_message_with_sdk_text_is_not_classified():
    out = _convert([_msg(SDK_ERROR, sender="User")])

    assert out[0]["role"] == "user"
    assert out[0]["error"] is False
    assert out[0]["content"] == SDK_ERROR


def test_sdk_error_after_short_unterminated_candidates_is_flagged_as_error():
    text = (
        'Error code: 400 - {"message": "unfinished\n'
        "Error code: 400 - {'message': 'unfinished\n"
        "Error code: 500 - {'error': {'message': 'Bad request'}}"
    )
    out = _convert([_msg(text)])

    assert len(out) == 1
    assert out[0]["error"] is True
