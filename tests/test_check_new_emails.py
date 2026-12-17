"""check_new_emails.py: the cheap mailbox probe behind the weekday morning
watcher. Gmail API only (no browser); exit 0 = there is a Dispatch email we
have not converted yet, 1 = nothing new (3 under --watch), 2 = could not check."""
from unittest.mock import MagicMock, patch

LINK = "https://l.thedispatch.com/z/c/27175/abc/def"


def _handler(data_by_id, url_by_subject):
    h = MagicMock()
    h.search_dispatch_emails.return_value = [{"id": k} for k in data_by_id]
    h.get_message_content.side_effect = lambda mid: {"id": mid}
    h.extract_email_data.side_effect = lambda msg: data_by_id[msg["id"]]
    h.extract_read_online_url.side_effect = lambda d: url_by_subject.get(d["subject"])
    return h


def test_find_unprocessed_returns_only_new_emails_that_have_a_read_online_link():
    from check_new_emails import find_unprocessed
    data = {
        "1": {"subject": "Late Morning Dispatch", "message_id": "1"},
        "2": {"subject": "Already converted", "message_id": "2"},
        "3": {"subject": "Click Here to Log in to The Dispatch", "message_id": "3"},
    }
    handler = _handler(data, {"Late Morning Dispatch": LINK, "Already converted": LINK})
    tracking = MagicMock()
    tracking.is_email_processed.side_effect = lambda d: d["subject"] == "Already converted"

    assert [d["subject"] for d in find_unprocessed(handler, tracking)] == ["Late Morning Dispatch"]


def test_find_unprocessed_is_none_when_the_search_itself_failed():
    from check_new_emails import find_unprocessed
    handler = MagicMock()
    handler.search_dispatch_emails.return_value = None
    assert find_unprocessed(handler, MagicMock()) is None


def _run_main(monkeypatch, found, google_ok=True, watch=False):
    import check_new_emails
    with patch("check_new_emails.AuthManager") as A, patch("check_new_emails.EmailHandler"), \
         patch("check_new_emails.TrackingManager"):
        A.return_value.authenticate_google.return_value = google_ok
        monkeypatch.setattr(check_new_emails, "find_unprocessed", lambda h, t: found)
        return check_new_emails.main(watch=watch)


def test_main_exits_0_when_there_is_new_mail(monkeypatch, capsys):
    assert _run_main(monkeypatch, [{"subject": "Late Morning Dispatch"}]) == 0
    assert "Late Morning Dispatch" in capsys.readouterr().out


def test_main_exits_1_when_nothing_is_new(monkeypatch):
    assert _run_main(monkeypatch, []) == 1


def test_watch_mode_distinguishes_no_mail_from_interpreter_failure(monkeypatch):
    assert _run_main(monkeypatch, [], watch=True) == 3


def test_main_exits_2_when_it_could_not_check(monkeypatch):
    assert _run_main(monkeypatch, None) == 2
    assert _run_main(monkeypatch, [{"subject": "x"}], google_ok=False) == 2


def test_message_read_failure_is_not_quiet():
    from check_new_emails import find_unprocessed
    handler = MagicMock()
    handler.search_dispatch_emails.return_value = [{"id": "1"}]
    handler.get_message_content.return_value = None
    assert find_unprocessed(handler, MagicMock()) is None


def test_probe_never_opens_interactive_login(tmp_path, monkeypatch):
    import check_new_emails
    monkeypatch.setattr("modules.auth.TOKEN_FILE", tmp_path / "absent")
    monkeypatch.setattr("modules.auth.CREDENTIALS_FILE", tmp_path / "credentials.json")
    (tmp_path / "credentials.json").write_text("{}")
    with patch("modules.auth.InstalledAppFlow") as flow:
        assert check_new_emails.main() == 2
        flow.from_client_secrets_file.assert_not_called()


def test_probe_cannot_overwrite_concurrent_tracking_changes(tmp_path):
    from modules.tracking import TrackingManager
    from check_new_emails import find_unprocessed
    path = tmp_path / 'tracking.json'
    data = {'subject': 'New', 'message_id': '1'}
    tracking = TrackingManager(path)
    tracking.processed_emails[tracking.get_email_fingerprint(data)] = {
        "success": True, "pdf_path": str(tmp_path / "missing.pdf")}
    tracking.save_tracking_data()
    probe = TrackingManager(path, read_only=True)
    tracking.processed_emails["other"] = {"success": True}
    tracking.save_tracking_data()
    before = path.read_bytes()
    assert find_unprocessed(_handler({"1": data}, {"New": LINK}), probe) == [data]
    assert path.read_bytes() == before


def test_expired_token_with_failed_refresh_never_starts_login(tmp_path, monkeypatch):
    import check_new_emails
    import modules.auth as auth
    token = tmp_path / "token"
    token.touch()
    creds = MagicMock(scopes=auth.GOOGLE_SCOPES, valid=False, expired=True, refresh_token="expired")
    creds.refresh.side_effect = RuntimeError("refresh rejected")
    monkeypatch.setattr(auth, "TOKEN_FILE", token)
    monkeypatch.setattr(auth, "CREDENTIALS_FILE", token)
    with patch.object(auth.pickle, "load", return_value=creds), patch.object(auth, "InstalledAppFlow") as flow:
        assert check_new_emails.main(watch=True) == 2
        creds.refresh.assert_called_once()
        flow.from_client_secrets_file.assert_not_called()
