"""Refresh Google API credentials without silently inheriting machine proxy credentials."""
from google.auth.transport.requests import Request
from requests import Session


def before_google_request(credentials, endpoint, headers):
    with Session() as session:
        session.trust_env = False
        credentials.before_request(Request(session=session), "POST", endpoint, headers)
