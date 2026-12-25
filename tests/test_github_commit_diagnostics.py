from bct.future_github import error_details


def test_422_records_only_allowlisted_validation_details():
    err = error_details("POST","/git/commits",422,{},b'{"message":"Validation Failed","errors":[{"resource":"Commit","field":"tree","code":"missing"},{"resource":"Commit","field":"private-token-abc","code":"custom","message":"private-token-abc"}]}')
    assert err["validation_message_kind"] == "VALIDATION_FAILED"
    assert err["validation_errors"] == [{"resource":"Commit","field":"tree","code":"missing"},{"resource":"Commit","field":"OTHER","code":"custom"}]
    assert "private-token-abc" not in str(err)
    assert err["category"] == "UNCLASSIFIED"


def test_other_request_error_keeps_original_shape():
    err = error_details("GET","/git/blobs/x",403,{},b'{"message":"Forbidden"}')
    assert "validation_errors" not in err
    assert "validation_message_kind" not in err
