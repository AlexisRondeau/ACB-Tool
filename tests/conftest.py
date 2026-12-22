import pytest


@pytest.fixture(autouse=True)
def unexpected_errors_fail_the_test(monkeypatch):
    """The app shows an error page instead of failing: here, an unexpected error must still fail the test."""
    from acb.web import report
    monkeypatch.setattr(report, "SHOW_ERRORS", False)
