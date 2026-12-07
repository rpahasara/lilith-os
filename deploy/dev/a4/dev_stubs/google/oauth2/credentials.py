"""DEV acceptance stub of google.oauth2.credentials (synthetic data only; never installed outside the DEV run)."""


class Credentials:
    def __init__(self, token=None, scopes=None, **kwargs):
        self.token, self.scopes, self.expired, self.refresh_token = token, scopes, False, None

    @classmethod
    def from_authorized_user_file(cls, path):
        raise RuntimeError("A4 DEV stub: the token file must never be opened by the career identity")
