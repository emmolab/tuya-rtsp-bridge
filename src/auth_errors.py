"""Safe error messages for the mobile authorization flow."""

class AuthError(RuntimeError):
    def __init__(self, code):
        self.code = code
        super().__init__({
            "session_expired": "Mobile authorization expired. Scan again.",
            "verification_expired": "Authorization expired. Create a new QR code.",
            "rejected": "Tuya did not accept mobile authorization.",
        }.get(code, "Mobile authorization failed."))


def safe_error(exc):
    if isinstance(exc, AuthError):
        return str(exc)
    return "Mobile authorization failed. Check the network and try again."
